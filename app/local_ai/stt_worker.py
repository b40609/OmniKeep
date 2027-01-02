"""Isolated low-priority CPU-only STT worker subprocess (B11) with pluggable ASR engine interface.

Design invariants (B11):
- Runs as a separate ephemeral child process (`python -m app.local_ai.stt_worker`) communicating strictly
  over stdin/stdout JSON lines (opens ZERO network ports).
- Sets `CUDA_VISIBLE_DEVICES=""` before importing any ML library on CPU tier so a stray CUDA context
  (300–500 MB VRAM) is NEVER allocated inside the FastAPI host process.
- Sets Windows `BELOW_NORMAL_PRIORITY_CLASS` (or POSIX `nice(10)`).
- Auto-exits after `IDLE_EXIT_S = 120` seconds to return 100% of RAM to the OS.
- Yields cooperatively between 30-second audio chunks whenever `fg_active` (Ask Brain) is detected.
- Pluggable backend registry (2026-12-07 L1 research verified):
  - `sherpa_qwen3` (optional primary CPU backend): `sherpa-onnx` v2.0.3+ (`provider="cpu"`, 0 VRAM, no PyTorch)
    running `Qwen3-ASR-0.6B-int8` in <=20–30s chunks with cooperative FG yield & optional hotwords.
  - `faster_whisper` (zero-new-dependency fallback): CTranslate2 CPU `int8` with `vad_filter=True`
    and `condition_on_previous_text=False`.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.local_ai.config import is_testing
from app.local_ai.slot_gate import CrossProcessSlotGate

logger = logging.getLogger("omnikeep.local_ai.stt_worker")

IDLE_EXIT_S = 120.0
YIELD_SLEEP_S = 0.2
YIELD_MAX_S = 30.0
WINDOWS_BELOW_NORMAL = 0x00004000
SHERPA_QWEN3_CHUNK_S = 20.0  # L1 research: align with Qwen3-ASR ONNX max_total_len & fast FG yield
DEFAULT_CPU_WHISPER_MODEL = "large-v3-turbo"  # 2026-12-07 bench: 3.7x RT, 2.0 GB RSS, far cleaner than small
_HOTWORD_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "your", "into", "about",
    "have", "will", "what", "when", "where", "how", "why", "all", "are", "you",
    "not", "but", "can", "use", "using", "new", "best", "full", "video", "youtube",
    "http", "https", "www", "com", "watch", "shorts", "live", "official",
})


def default_sherpa_qwen3_model_dir() -> Path:
    """ASCII-safe local model directory for sherpa-onnx Qwen3-ASR-0.6B-int8 (Windows DLL/path safety)."""
    override = (os.environ.get("OMNIKEEP_STT_QWEN3_DIR") or "").strip()
    if override:
        return Path(override)
    local_app = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app:
        return Path(local_app) / "OmniKeep" / "models" / "stt" / "sherpa-onnx-qwen3-asr-0.6B-int8"
    return Path.home() / ".omnikeep" / "models" / "stt" / "sherpa-onnx-qwen3-asr-0.6B-int8"


def default_silero_vad_path(model_dir: Optional[Path] = None) -> Path:
    """Path to `silero_vad.onnx` alongside the Qwen3-ASR directory (<=20s natural-pause segmentation)."""
    override = (os.environ.get("OMNIKEEP_STT_VAD_PATH") or "").strip()
    if override:
        return Path(override)
    root = model_dir or default_sherpa_qwen3_model_dir()
    candidate = root.parent / "silero_vad.onnx"
    if candidate.is_file():
        return candidate
    return root / "silero_vad.onnx"


def extract_stt_hotwords(title: str = "", tags: Any = None, description: str = "", *, limit: int = 20) -> str:
    """Extract compact domain/ASCII technical terms from video metadata to guide Qwen3-ASR hotwords.

    2026-12-07 live Taiwanese Mandarin benchmark: adding video-level hotwords dropped Qwen3-ASR-0.6B-int8
    Mandarin+English technical tail MER from 9.2% to 5.2%.
    """
    seen: Dict[str, str] = {}

    def _add(term: str) -> None:
        clean = term.strip(" .,;:!?()[]{}<>\"'`/#")
        if len(clean) < 2 or len(clean) > 32:
            return
        low = clean.lower()
        if low in _HOTWORD_STOPWORDS or low.isdigit():
            return
        if low not in seen:
            seen[low] = clean

    # 1. Explicit video tags (highest signal)
    if isinstance(tags, (list, tuple)):
        for raw_tag in tags[:25]:
            s = str(raw_tag or "").strip()
            if s and len(s) <= 28:
                _add(s)
    # 2. Technical ASCII tokens / compound names from title (and first 300 chars of description)
    blob = f"{title or ''} {(description or '')[:300]}"
    # Match multi-word TitleCase/tech phrases like "Claude Code", "CLAUDE.md", "GPT-5", "llama.cpp"
    for m in re.finditer(r"\b(?:[A-Za-z][A-Za-z0-9_.+-]{1,24})(?:\s+[A-Z][A-Za-z0-9_.+-]{1,18})?", blob):
        _add(m.group(0))
        if len(seen) >= limit:
            break
    return ", ".join(list(seen.values())[:limit])


def _decode_audio_ffmpeg_f32(audio_path: str, *, max_duration_sec: Optional[int] = None) -> Any:
    """Decode any audio/video file to 16kHz mono float32 numpy array via ffmpeg (avoids PyAV 19 issues)."""
    import numpy as np

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file,pipe"]
    if max_duration_sec and int(max_duration_sec) > 0:
        cmd.extend(["-t", str(int(max_duration_sec))])
    cmd.extend(["-i", audio_path, "-f", "f32le", "-ac", "1", "-ar", "16000", "pipe:1"])
    proc = subprocess.run(cmd, capture_output=True, timeout=600, check=False)
    if proc.returncode != 0 or not proc.stdout:
        stderr_text = proc.stderr.decode("utf-8", "replace")
        if "does not contain any stream" in stderr_text or "matches no streams" in stderr_text:
            return np.zeros(0, dtype=np.float32)
        raise RuntimeError(f"ffmpeg decode failed: {stderr_text[:160]}")
    return np.frombuffer(proc.stdout, dtype=np.float32)


def _segment_with_silero_vad(
    sherpa_onnx: Any,
    samples: Any,
    sample_rate: int,
    vad_path: Path,
) -> List[Tuple[float, float, Any]]:
    """Split waveform into natural speech segments (<=20s) using Silero VAD for clean Qwen3-ASR decoding."""
    import numpy as np

    vad_cfg = sherpa_onnx.VadModelConfig()
    vad_cfg.silero_vad.model = str(vad_path)
    vad_cfg.silero_vad.threshold = 0.5
    vad_cfg.silero_vad.min_silence_duration = 0.4
    vad_cfg.silero_vad.min_speech_duration = 0.25
    vad_cfg.silero_vad.max_speech_duration = SHERPA_QWEN3_CHUNK_S
    vad_cfg.silero_vad.window_size = 512
    vad_cfg.sample_rate = sample_rate
    vad_cfg.num_threads = 1
    vad_cfg.provider = "cpu"
    vad = sherpa_onnx.VoiceActivityDetector(vad_cfg, buffer_size_in_seconds=60)

    win = int(vad_cfg.silero_vad.window_size)
    segments: List[Tuple[float, float, Any]] = []
    idx = 0
    total = len(samples)
    while idx < total:
        frame = samples[idx : idx + win]
        if len(frame) < win:
            frame = np.pad(frame, (0, win - len(frame)))
        vad.accept_waveform(frame)
        idx += win
        while not vad.empty():
            seg = vad.front
            s0 = float(seg.start) / float(sample_rate)
            arr = np.asarray(seg.samples, dtype=np.float32)
            segments.append((s0, s0 + len(arr) / float(sample_rate), arr))
            vad.pop()
    vad.flush()
    while not vad.empty():
        seg = vad.front
        s0 = float(seg.start) / float(sample_rate)
        arr = np.asarray(seg.samples, dtype=np.float32)
        segments.append((s0, s0 + len(arr) / float(sample_rate), arr))
        vad.pop()
    return segments


def is_sherpa_qwen3_ready(model_dir: Optional[Path] = None) -> bool:
    """True when `sherpa_onnx` is installed and the Qwen3-ASR-0.6B-int8 ONNX directory is present."""
    if importlib.util.find_spec("sherpa_onnx") is None:
        return False
    root = model_dir or default_sherpa_qwen3_model_dir()
    return root.is_dir() and any(root.glob("*.onnx"))


def select_cpu_stt_backend(requested: str = "auto", *, model_dir: Optional[Path] = None) -> str:
    """Resolve `"auto"` to `sherpa_qwen3` when installed+downloaded, otherwise `faster_whisper`."""
    req = (requested or "auto").strip().lower()
    if req in ("sherpa_qwen3", "faster_whisper"):
        return req
    return "sherpa_qwen3" if is_sherpa_qwen3_ready(model_dir) else "faster_whisper"


def _yield_if_fg_active(yield_check: Optional[Callable[[], bool]]) -> None:
    if yield_check is None:
        return
    waited = 0.0
    while yield_check() and waited < YIELD_MAX_S:
        time.sleep(YIELD_SLEEP_S)
        waited += YIELD_SLEEP_S


def _transcribe_sherpa_qwen3(
    audio_path: str,
    *,
    model_dir: Optional[Path] = None,
    cpu_threads: int = 4,
    hotwords: str = "",
    max_duration_sec: Optional[int] = None,
    yield_check: Optional[Callable[[], bool]] = None,
) -> List[Tuple[float, float, str]]:
    """Run `sherpa-onnx` Qwen3-ASR-0.6B-int8 strictly on CPU with Silero VAD (<=20s) & cooperative FG yield."""
    import sherpa_onnx  # type: ignore[import-not-found]

    root = model_dir or default_sherpa_qwen3_model_dir()
    if not root.is_dir():
        raise FileNotFoundError(f"Qwen3-ASR ONNX model directory not found: {root}")

    samples = _decode_audio_ffmpeg_f32(audio_path, max_duration_sec=max_duration_sec)
    if len(samples) < 1600:
        return []

    def _find_one(pattern: str) -> str:
        matches = sorted(root.glob(pattern))
        return str(matches[0]) if matches else ""

    # 2026-12-07 bench: 4T=4.15x RT vs 8T=4.48x RT (+8% only); cap at 6 threads to preserve P-core headroom
    eff_threads = max(1, min(6, int(cpu_threads)))
    recognizer = sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
        conv_frontend=_find_one("*conv_frontend*.onnx"),
        encoder=_find_one("*encoder*.onnx"),
        decoder=_find_one("*decoder*.onnx"),
        tokenizer=str(root / "tokenizer") if (root / "tokenizer").is_dir() else str(root),
        num_threads=eff_threads,
        provider="cpu",
        hotwords=hotwords or "",
    )

    sample_rate = 16000
    vad_path = default_silero_vad_path(root)
    if vad_path.is_file() and hasattr(sherpa_onnx, "VoiceActivityDetector"):
        speech_chunks = _segment_with_silero_vad(sherpa_onnx, samples, sample_rate, vad_path)
    else:
        chunk_samples = int(sample_rate * SHERPA_QWEN3_CHUNK_S)
        speech_chunks = [
            (offset / float(sample_rate), (offset + len(samples[offset : offset + chunk_samples])) / float(sample_rate),
             samples[offset : offset + chunk_samples])
            for offset in range(0, len(samples), chunk_samples)
        ]

    out: List[Tuple[float, float, str]] = []
    for s0, s1, chunk in speech_chunks:
        _yield_if_fg_active(yield_check)
        if len(chunk) < 1600:
            continue
        stream = recognizer.create_stream()
        stream.accept_waveform(sample_rate, chunk)
        recognizer.decode_stream(stream)
        text = str(getattr(stream.result, "text", "") or "").strip()
        if text:
            out.append((round(s0, 2), round(s1, 2), text))
    return out


def _win_kernel32_priority():
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.argtypes = []
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.SetPriorityClass.restype = wintypes.BOOL
    k32.GetPriorityClass.argtypes = [wintypes.HANDLE]
    k32.GetPriorityClass.restype = wintypes.DWORD
    return k32


def _get_win_priority_class() -> int:
    if sys.platform != "win32":
        return 0
    try:
        k32 = _win_kernel32_priority()
        return int(k32.GetPriorityClass(k32.GetCurrentProcess()))
    except Exception:  # noqa: BLE001
        return 0


def _lower_process_priority() -> None:
    if sys.platform == "win32":
        try:
            k32 = _win_kernel32_priority()
            k32.SetPriorityClass(k32.GetCurrentProcess(), WINDOWS_BELOW_NORMAL)
        except Exception:  # noqa: BLE001
            pass
    else:
        try:
            os.nice(10)
        except OSError:
            pass


def _transcribe_faster_whisper(
    audio_path: str,
    *,
    model_name: str = DEFAULT_CPU_WHISPER_MODEL,
    language: str = "",
    cpu_threads: int = 4,
    max_duration_sec: Optional[int] = None,
    yield_check: Optional[Callable[[], bool]] = None,
) -> List[Tuple[float, float, str]]:
    fw_mod = importlib.import_module("faster_whisper")
    WhisperModel = fw_mod.WhisperModel

    samples = _decode_audio_ffmpeg_f32(audio_path, max_duration_sec=max_duration_sec)
    if len(samples) < 1600:
        return []
    model = WhisperModel(model_name, device="cpu", compute_type="int8", cpu_threads=max(1, min(6, int(cpu_threads))))
    lang_arg = (language or "").split("-")[0].strip().lower() or None
    segments, _info = model.transcribe(
        samples,
        language=lang_arg,
        vad_filter=True,
        condition_on_previous_text=False,
        beam_size=3,
    )
    out: List[Tuple[float, float, str]] = []
    last_yield_mark = 0.0
    for seg in segments:
        # Cooperative foreground yield every ~30s of transcribed audio (B11)
        if yield_check is not None and (seg.end - last_yield_mark) >= 30.0:
            last_yield_mark = seg.end
            _yield_if_fg_active(yield_check)
        text = (seg.text or "").strip()
        if text:
            out.append((float(seg.start), float(seg.end), text))
    return out


class SttWorkerClient:
    """Parent-side manager for the ephemeral CPU-only STT subprocess (no ports, auto idle exit)."""

    def __init__(self, *, idle_exit_s: float = IDLE_EXIT_S, lane_key: str = "local_chat"):
        self._idle_exit_s = idle_exit_s
        self._lane_key = lane_key
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._last_used = 0.0

    def _ensure_started(self, *, device: str = "cpu", cpu_threads: int = 4) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        env = dict(os.environ)
        if device == "cpu":
            # Hide CUDA completely so child never creates a CUDA context (B11)
            env["CUDA_VISIBLE_DEVICES"] = ""
        creation_flags = 0
        if sys.platform == "win32":
            creation_flags = subprocess.CREATE_NO_WINDOW | WINDOWS_BELOW_NORMAL
        cmd = [
            sys.executable, "-m", "app.local_ai.stt_worker",
            "--device", device,
            "--threads", str(max(1, int(cpu_threads))),
            "--idle-exit", str(int(self._idle_exit_s)),
            "--lane-key", self._lane_key,
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
            creationflags=creation_flags,
        )
        self._last_used = time.monotonic()
        return self._proc

    def ping(self, *, device: str = "cpu", cpu_threads: int = 4) -> Dict[str, Any]:
        """Health/isolation probe verifying child PID and CUDA_VISIBLE_DEVICES."""
        with self._lock:
            proc = self._ensure_started(device=device, cpu_threads=cpu_threads)
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps({"cmd": "ping"}) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            self._last_used = time.monotonic()
            return json.loads(line) if line else {"ok": False, "error": "empty ping response"}

    def transcribe(
        self,
        audio_path: str,
        *,
        model_name: str = DEFAULT_CPU_WHISPER_MODEL,
        backend: str = "auto",
        language: str = "",
        hotwords: str = "",
        max_duration_sec: Optional[int] = None,
        device: str = "cpu",
        cpu_threads: int = 4,
        timeout_s: float = 600.0,
    ) -> Dict[str, Any]:
        """Run one transcription request in the isolated subprocess over stdin/stdout JSON IPC."""
        if is_testing():
            return {"ok": False, "error": "stt_worker disabled in OMNIKEEP_TESTING=1", "segments": []}
        if not Path(audio_path).exists():
            return {"ok": False, "error": f"audio file not found: {audio_path}", "segments": []}
        with self._lock:
            proc = self._ensure_started(device=device, cpu_threads=cpu_threads)
            assert proc.stdin is not None and proc.stdout is not None
            req = {
                "cmd": "transcribe",
                "audio_path": str(audio_path),
                "model_name": model_name,
                "backend": backend,
                "language": language,
                "hotwords": hotwords,
                "max_duration_sec": max_duration_sec,
                "cpu_threads": max(1, int(cpu_threads)),
            }
            try:
                proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                self._last_used = time.monotonic()
                if not line:
                    self.close()
                    return {"ok": False, "error": "stt_worker exited unexpectedly", "segments": []}
                return json.loads(line)
            except (OSError, ValueError) as exc:
                self.close()
                return {"ok": False, "error": f"stt_worker IPC error: {exc}", "segments": []}

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                proc.stdin.flush()
        except OSError:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()


def _serve_stdio(*, cpu_threads: int, idle_exit_s: float, lane_key: str) -> int:
    _lower_process_priority()
    gate = CrossProcessSlotGate()

    def _fg_busy() -> bool:
        try:
            return gate.is_fg_active(lane_key)
        except Exception:  # noqa: BLE001
            return False

    # Idle auto-exit watchdog so 100% of worker RAM returns to the OS after IDLE_EXIT_S (B11)
    last_activity = [time.monotonic()]
    active_job = [False]
    stop_watchdog = threading.Event()

    def _idle_watchdog() -> None:
        while not stop_watchdog.wait(min(5.0, max(0.5, idle_exit_s / 4.0))):
            if not active_job[0] and (time.monotonic() - last_activity[0]) >= max(1.0, idle_exit_s):
                os._exit(0)

    if idle_exit_s > 0:
        threading.Thread(target=_idle_watchdog, name="stt-idle-exit", daemon=True).start()

    try:
        # Read line-by-line JSON commands from stdin; exit on EOF or quit
        for raw in sys.stdin:
            last_activity[0] = time.monotonic()
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                sys.stdout.write(json.dumps({"ok": False, "error": "invalid json"}) + "\n")
                sys.stdout.flush()
                continue
            cmd = msg.get("cmd")
            if cmd == "quit":
                sys.stdout.write(json.dumps({"ok": True, "bye": True}) + "\n")
                sys.stdout.flush()
                return 0
            if cmd == "ping":
                prio_val = _get_win_priority_class()
                sys.stdout.write(
                    json.dumps({
                        "ok": True,
                        "pid": os.getpid(),
                        "cuda_visible": os.environ.get("CUDA_VISIBLE_DEVICES", ""),
                        "priority_class": prio_val,
                        "preferred_backend": select_cpu_stt_backend("auto"),
                    }) + "\n"
                )
                sys.stdout.flush()
                continue
            if cmd == "transcribe":
                active_job[0] = True
                t0 = time.monotonic()
                requested = str(msg.get("backend") or "auto")
                backend = select_cpu_stt_backend(requested)
                max_dur = msg.get("max_duration_sec")
                max_dur_int = int(max_dur) if isinstance(max_dur, (int, float)) and max_dur > 0 else None
                eff_threads = int(msg.get("cpu_threads") or cpu_threads)
                fallback_model = str(msg.get("model_name") or DEFAULT_CPU_WHISPER_MODEL)
                try:
                    used_backend = backend
                    if backend == "sherpa_qwen3":
                        try:
                            segs = _transcribe_sherpa_qwen3(
                                str(msg["audio_path"]),
                                cpu_threads=eff_threads,
                                hotwords=str(msg.get("hotwords") or ""),
                                max_duration_sec=max_dur_int,
                                yield_check=_fg_busy,
                            )
                        except Exception as sherpa_exc:  # noqa: BLE001
                            if requested == "auto" and importlib.util.find_spec("faster_whisper") is not None:
                                logger.warning("[STT Worker] sherpa_qwen3 failed (%s); falling back to faster_whisper", sherpa_exc)
                                used_backend = "faster_whisper"
                                segs = _transcribe_faster_whisper(
                                    str(msg["audio_path"]),
                                    model_name=fallback_model,
                                    language=str(msg.get("language") or ""),
                                    cpu_threads=eff_threads,
                                    max_duration_sec=max_dur_int,
                                    yield_check=_fg_busy,
                                )
                            else:
                                raise
                    elif backend == "faster_whisper":
                        segs = _transcribe_faster_whisper(
                            str(msg["audio_path"]),
                            model_name=fallback_model,
                            language=str(msg.get("language") or ""),
                            cpu_threads=eff_threads,
                            max_duration_sec=max_dur_int,
                            yield_check=_fg_busy,
                        )
                    else:
                        segs = None
                    if segs is None:
                        resp = {"ok": False, "error": f"unsupported backend: {backend}", "segments": []}
                    else:
                        resp = {
                            "ok": True,
                            "backend": used_backend,
                            "elapsed_s": round(time.monotonic() - t0, 2),
                            "segments": [[s, e, txt] for s, e, txt in segs],
                        }
                except Exception as exc:  # noqa: BLE001
                    resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "segments": []}
                finally:
                    active_job[0] = False
                    last_activity[0] = time.monotonic()
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        stop_watchdog.set()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="OmniKeep ephemeral low-priority CPU STT worker")
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--idle-exit", type=float, default=IDLE_EXIT_S)
    parser.add_argument("--lane-key", default="local_chat")
    args = parser.parse_args(argv)
    if args.device == "cpu":
        os.environ["CUDA_VISIBLE_DEVICES"] = ""
    return _serve_stdio(cpu_threads=args.threads, idle_exit_s=args.idle_exit, lane_key=args.lane_key)


if __name__ == "__main__":
    raise SystemExit(main())
