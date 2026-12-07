"""Dual-resource arbiter: VRAM budget with tenant reservation + shared-engine accounting & hysteresis (B4),
plus CPU thread cap + RAM gate for mmap MoE protection (B11 + C1).

Invariants:
- `guest_budget = free_vram_now + guest_used_now - tenant_reserved - max(768 MB, total_vram * 6%)`
- `guest_used_now` includes BOTH our guest subprocesses AND models hosted on shared engines (Ollama `/api/ps` `size_vram`).
- Placement hysteresis: downgrade on `budget < 0`, OOM, spill (< 0.8x CPU baseline), or larger tenant footprint;
  upgrade back to GPU ONLY when `budget >= need_mb + 1024 MB` continuously for >= 10 minutes (600s).
- Ollama `/api/embed` ALWAYS receives a single fixed options dict `{"num_gpu": 0, "num_thread": guest_threads}`
  when on CPU tier to prevent runner reload thrashing (C1).
- RAM gate (C1): `free_ram_mb >= model_size_mb + 2048` before sending CPU embed batches so mmap MoE weights
  of the primary LLM are never evicted into the pagefile.
- Under `OMNIKEEP_TESTING=1`, returns deterministic fake hardware snapshot without touching nvidia-smi/psutil.
"""
from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from typing import Dict, Optional

from app.local_ai.config import is_testing
from app.local_ai.observability import record_event

UPGRADE_HEADROOM_MB = 1024.0
UPGRADE_HOLD_SECONDS = 600.0  # 10 minutes continuous headroom before upgrading back to GPU (B4)
RAM_RESERVE_MB = 2048.0  # C1: keep >= 2 GB free RAM headroom for mmap MoE experts
SPILL_SPEED_RATIO = 0.8


@dataclass(frozen=True)
class HardwareSnapshot:
    total_vram_mb: float
    used_vram_mb: float
    free_vram_mb: float
    gpu_util_pct: float
    total_ram_mb: float
    free_ram_mb: float
    physical_cores: int
    source: str = "real"


_hw_cache: Optional[tuple[float, HardwareSnapshot]] = None


def fake_hardware_snapshot(
    *,
    total_vram_mb: float = 0.0,
    used_vram_mb: float = 0.0,
    free_vram_mb: float = 0.0,
    gpu_util_pct: float = 0.0,
    total_ram_mb: float = 16384.0,
    free_ram_mb: float = 10240.0,
    physical_cores: int = 8,
) -> HardwareSnapshot:
    return HardwareSnapshot(
        total_vram_mb=total_vram_mb,
        used_vram_mb=used_vram_mb,
        free_vram_mb=free_vram_mb,
        gpu_util_pct=gpu_util_pct,
        total_ram_mb=total_ram_mb,
        free_ram_mb=free_ram_mb,
        physical_cores=physical_cores,
        source="fake",
    )


def probe_hardware(*, force_refresh: bool = False) -> HardwareSnapshot:
    """Query GPU VRAM, system RAM, and physical CPU cores (cached 2s; fake in OMNIKEEP_TESTING=1)."""
    global _hw_cache
    if is_testing():
        return fake_hardware_snapshot()
    now = time.monotonic()
    if not force_refresh and _hw_cache is not None and (now - _hw_cache[0]) < 2.0:
        return _hw_cache[1]

    total_vram = used_vram = free_vram = gpu_util = 0.0
    try:
        res = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.total,memory.used,memory.free,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")]
            if len(parts) >= 4:
                total_vram = float(parts[0])
                used_vram = float(parts[1])
                free_vram = float(parts[2])
                gpu_util = float(parts[3])
    except (OSError, ValueError, subprocess.SubprocessError):
        pass

    total_ram = 16384.0
    free_ram = 8192.0
    phys_cores = max(2, (os.cpu_count() or 4) // 2)
    try:
        import psutil
        vm = psutil.virtual_memory()
        total_ram = vm.total / (1024 * 1024)
        free_ram = vm.available / (1024 * 1024)
        phys_cores = psutil.cpu_count(logical=False) or phys_cores
    except ImportError:
        pass

    snap = HardwareSnapshot(
        total_vram_mb=round(total_vram, 1),
        used_vram_mb=round(used_vram, 1),
        free_vram_mb=round(free_ram_v := free_vram, 1),
        gpu_util_pct=round(gpu_util, 1),
        total_ram_mb=round(total_ram, 1),
        free_ram_mb=round(free_ram, 1),
        physical_cores=max(1, int(phys_cores)),
        source="real",
    )
    _ = free_ram_v
    _hw_cache = (now, snap)
    return snap


def compute_guest_vram_budget(
    hw: HardwareSnapshot,
    *,
    tenant_footprint_mb: float,
    tenant_sleeping: bool,
    tenant_disabled: bool = False,
    local_guest_vram_mb: float = 0.0,
    ollama_guest_vram_mb: float = 0.0,
) -> float:
    """Compute safe GPU VRAM budget for guest workloads (B4: includes Ollama size_vram accounting)."""
    if hw.total_vram_mb <= 0:
        return -1.0
    safety_margin = max(768.0, hw.total_vram_mb * 0.06)
    guest_used_now = max(0.0, local_guest_vram_mb) + max(0.0, ollama_guest_vram_mb)
    tenant_reserved = max(0.0, tenant_footprint_mb) if (tenant_sleeping and not tenant_disabled) else 0.0
    return round(hw.free_vram_mb + guest_used_now - tenant_reserved - safety_margin, 1)


def compute_guest_cpu_threads(
    physical_cores: int,
    *,
    tenant_cpu_threads: Optional[int],
) -> int:
    """Compute CPU thread cap for guest workloads (B11 + C1: conservative=1 when tenant threads unknown)."""
    cores = max(1, int(physical_cores or 1))
    if tenant_cpu_threads is None or tenant_cpu_threads <= 0:
        return 1  # C1: assume primary tenant uses all physical cores when unknown
    return max(1, cores - 2 - int(tenant_cpu_threads))


def ollama_embed_options(*, guest_threads: int, use_gpu: bool = False) -> Dict[str, int]:
    """Single canonical Ollama `/api/embed` options dict so every caller sends identical options (C1)."""
    if use_gpu:
        return {"num_thread": max(1, int(guest_threads))}
    return {"num_gpu": 0, "num_thread": max(1, int(guest_threads))}


def can_run_cpu_embed_batch(
    hw: HardwareSnapshot,
    *,
    model_size_mb: float = 5500.0,
    fg_active: bool = False,
) -> tuple[bool, str]:
    """RAM & foreground gate before CPU embedding batch (C1: protects mmap MoE experts from paging)."""
    if fg_active:
        return False, "前景 Ask Brain 執行中，延後批次嵌入讓出記憶體頻寬"
    needed = max(0.0, model_size_mb) + RAM_RESERVE_MB
    if hw.free_ram_mb < needed:
        return False, f"可用 RAM {hw.free_ram_mb:.0f} MB 低於安全門檻 {needed:.0f} MB（保護主模型 mmap）"
    return True, "RAM 與前景閘門通過"


@dataclass
class PlacementDecision:
    workload: str
    device: str  # "cuda" | "cpu"
    reason: str
    guest_budget_mb: float
    guest_threads: int


class ResourceArbiter:
    """Stateful placement arbiter with 10-minute GPU-upgrade hysteresis and OOM/spill memory (B4 + B11 + C1)."""

    def __init__(self, *, clock=time.time):
        self._clock = clock
        self._current_device: Dict[str, str] = {}
        self._upgrade_ready_since: Dict[str, float] = {}
        self._oom_floor_mb: Dict[str, float] = {}
        self._last_tenant_footprint_mb: float = 0.0

    def decide_placement(
        self,
        workload: str,
        *,
        need_vram_mb: float,
        hw: HardwareSnapshot,
        tenant_footprint_mb: float,
        tenant_sleeping: bool,
        tenant_cpu_threads: Optional[int] = None,
        local_guest_vram_mb: float = 0.0,
        ollama_guest_vram_mb: float = 0.0,
    ) -> PlacementDecision:
        now = float(self._clock())
        budget = compute_guest_vram_budget(
            hw,
            tenant_footprint_mb=tenant_footprint_mb,
            tenant_sleeping=tenant_sleeping,
            local_guest_vram_mb=local_guest_vram_mb,
            ollama_guest_vram_mb=ollama_guest_vram_mb,
        )
        threads = compute_guest_cpu_threads(hw.physical_cores, tenant_cpu_threads=tenant_cpu_threads)
        prev = self._current_device.get(workload)
        oom_floor = self._oom_floor_mb.get(workload)

        # Detect tenant footprint growth -> force re-check
        tenant_grew = tenant_footprint_mb > self._last_tenant_footprint_mb + 256.0
        if tenant_footprint_mb > 0:
            self._last_tenant_footprint_mb = max(self._last_tenant_footprint_mb, tenant_footprint_mb)

        # Already on CPU -> sticky unless budget >= need + 1024 MB continuously for >= 10 min (B4)
        if prev == "cpu":
            min_required = need_vram_mb + UPGRADE_HEADROOM_MB
            if oom_floor is not None:
                min_required = max(min_required, oom_floor + need_vram_mb)
            if budget >= min_required:
                since = self._upgrade_ready_since.setdefault(workload, now)
                if (now - since) >= UPGRADE_HOLD_SECONDS:
                    self._current_device[workload] = "cuda"
                    self._upgrade_ready_since.pop(workload, None)
                    return PlacementDecision(workload, "cuda", f"顯存連續 10 分鐘充裕（{budget:.0f} MB），升階回 GPU", budget, threads)
                return PlacementDecision(
                    workload, "cpu",
                    f"維持 CPU 黏著（顯存 {budget:.0f} MB，尚需持續滿 10 分鐘才升階）",
                    budget, threads,
                )
            self._upgrade_ready_since.pop(workload, None)
            return PlacementDecision(workload, "cpu", f"GPU 預算不足（{budget:.0f} MB），維持 CPU", budget, threads)

        # Already on CUDA -> stay unless budget < 0 or tenant grew beyond budget
        if prev == "cuda":
            if budget < 0 or (tenant_grew and budget < need_vram_mb):
                self._current_device[workload] = "cpu"
                self._upgrade_ready_since.pop(workload, None)
                record_event("guest_downgraded", f"{workload} 降階至 CPU（budget={budget:.0f} MB）", workload=workload)
                return PlacementDecision(workload, "cpu", f"顯存預算轉負（{budget:.0f} MB），降階 CPU", budget, threads)
            return PlacementDecision(workload, "cuda", f"維持 GPU 黏著（預算 {budget:.0f} MB）", budget, threads)

        # Initial placement
        if oom_floor is not None and hw.free_vram_mb < (oom_floor + need_vram_mb):
            self._current_device[workload] = "cpu"
            return PlacementDecision(workload, "cpu", "OOM 記憶遲滯保護，使用 CPU", budget, threads)
        if budget >= need_vram_mb:
            self._current_device[workload] = "cuda"
            return PlacementDecision(workload, "cuda", f"GPU 預算足夠（{budget:.0f} >= {need_vram_mb:.0f} MB）", budget, threads)
        self._current_device[workload] = "cpu"
        return PlacementDecision(workload, "cpu", f"GPU 預算不足（{budget:.0f} < {need_vram_mb:.0f} MB，已保留租客足跡），走 CPU", budget, threads)

    def record_oom_or_spill(self, workload: str, *, free_vram_mb: float, reason: str = "cuda_oom") -> None:
        self._oom_floor_mb[workload] = max(self._oom_floor_mb.get(workload, 0.0), float(free_vram_mb))
        self._current_device[workload] = "cpu"
        self._upgrade_ready_since.pop(workload, None)
        record_event("guest_oom_downgrade", f"{workload} 觸發 {reason}，降階 CPU", workload=workload, free_vram_mb=free_vram_mb)

    def check_windows_spill(self, workload: str, *, gpu_throughput: float, cpu_baseline: float, free_vram_mb: float) -> bool:
        """Detect Windows shared GPU memory spill (< 0.8x CPU throughput; §8.6)."""
        if cpu_baseline > 0 and gpu_throughput < cpu_baseline * SPILL_SPEED_RATIO:
            self.record_oom_or_spill(workload, free_vram_mb=free_vram_mb, reason="windows_shared_mem_spill")
            return True
        return False
