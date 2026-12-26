"""Measure what a person waits for in the app, and fail when it gets slower.

    python scripts/perf_gate.py                 # measure, compare with frontend/perf-budget.json
    python scripts/perf_gate.py --no-gate       # measure only
    python scripts/perf_gate.py --out result.json --runs 7

It starts its own OmniKeep on a free port with a throwaway database of made-up items
(OMNIKEEP_TESTING=1: no .env is read and the database must sit inside the temp folder), so the
numbers do not depend on anyone's collection and the running service is never touched.

Three profiles, each from an empty browser profile:
  desktop        Chromium 1920x1080
  phone_slow     Chromium 390x844, CPU slowed 4x, 150 ms round trip at 1.6 Mbit/s (a phone
                 on a relayed connection)
  phone_webkit   WebKit with the iPhone 15 profile (Safari's engine; cannot be slowed down)

Times are milliseconds on the page's own clock, from the action (navigation start, the press
of a pointer or key) to the frame after the result is in the page. The median of --runs.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import secrets
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BUDGET = ROOT / "frontend" / "perf-budget.json"

# ── made-up items ────────────────────────────────────────────────

_TOPICS = ["Kubernetes", "PostgreSQL", "Rust", "向量資料庫", "推論加速", "React", "SQLite", "Playwright",
           "RAG", "量化交易", "WebGPU", "Tailscale", "llama.cpp", "FastAPI", "Vue", "排程器", "記憶體管理",
           "編譯器", "分散式追蹤", "提示工程"]
_KINDS = [("web", "https://example.org/articles/{n}"), ("web", "https://github.com/acme/project-{n}"),
          ("youtube", "https://www.youtube.com/watch?v=perf{n:07d}"), ("threads", "https://www.threads.net/@acme/post/{n}"),
          ("web", "https://news.example.com/2026/{n}")]
_SENTENCES = ["這篇整理了實作時最容易踩到的三個坑，並附上可以直接套用的設定。", "作者用實測數據比較了兩種做法在高負載下的差異。",
              "核心想法是把昂貴的計算移到背景，讓互動路徑只做查表。", "文中提醒這個方法在資料量小的時候反而比較慢。",
              "The benchmark was run on commodity hardware with the default configuration.", "附錄列出了完整的重現步驟與環境版本。"]


def seed(count: int) -> None:
    """Fill the database this process is pointed at. Runs in a child process with the instance's environment."""
    sys.path.insert(0, str(ROOT))
    from app import database

    database.init_db()
    rng = random.Random(20261209)
    ids = []
    for n in range(count):
        topic, other = rng.sample(_TOPICS, 2)
        source_type, url = _KINDS[n % len(_KINDS)]
        body = "\n\n".join(f"### {i + 1}. {rng.choice(_TOPICS)}\n" + "".join(f"- {rng.choice(_SENTENCES)}\n" for _ in range(4))
                           for i in range(5))
        ids.append(database.save_item({
            "url": url.format(n=n), "source_type": source_type,
            "category_name": rng.choice(["AI", "技術架構", "開源專案", "Inbox"]),
            "title_l1": f"{topic}：{rng.choice(['入門到上線', '效能調校筆記', '架構拆解', '踩坑紀錄', '實戰指南'])}（{n}）",
            "summary_l1": f"談 {topic} 與 {other}。" + "".join(rng.sample(_SENTENCES, 2)),
            "tech_tags": [topic, other, rng.choice(_TOPICS)],
            "deep_analysis": f"## {topic} 重點\n\n{body}",
            "content_raw": " ".join(rng.choice(_SENTENCES) for _ in range(60)),
            "author": f"作者 {n % 37}", "published_date": "2026-11-01",
            "is_starred": 1 if n % 7 == 3 else 0,
            "is_read": 1 if n % 10 >= 7 else 0,
        }))
    # save_item stamps "now": spread the items over the last months, newest first, so the wall has date sections.
    from contextlib import closing
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    with closing(database.get_db_connection()) as conn, conn:
        for n, item_id in enumerate(ids):
            created = (now - timedelta(minutes=97 * (count - n))).isoformat()
            conn.execute("UPDATE items SET created_at = ?, updated_at = ? WHERE id = ?", (created, created, item_id))


# ── the throwaway instance ───────────────────────────────────────

def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Instance:
    def __init__(self, items: int):
        self.dir = tempfile.TemporaryDirectory(prefix="omnikeep-perf-", ignore_cleanup_errors=True)
        root = Path(self.dir.name)
        self.port = _free_port()
        self.key = secrets.token_hex(24)
        self.base = f"http://127.0.0.1:{self.port}"
        self.env = {
            **os.environ, "OMNIKEEP_TESTING": "1", "OMNIKEEP_TEST_ROOT": str(root),
            "API_KEY": self.key, "HOST": "127.0.0.1", "PORT": str(self.port),
            "DATABASE_PATH": str(root / "perf.db"), "BACKGROUND_SERVICES_ENABLED": "false",
            "BACKUP_DIR": str(root / "backups"), "SNAPSHOT_DIR": str(root / "snapshots"),
            "COVER_CACHE_DIR": str(root / "covers"), "TRACE_DIR": str(root / "traces"),
            "BACKUP_SINK": "off", "PYTHONIOENCODING": "utf-8",
        }
        subprocess.run([sys.executable, str(Path(__file__).resolve()), "--seed-only", str(items)],
                       env=self.env, cwd=ROOT, check=True)
        self.log = open(root / "server.log", "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(self.port),
             "--log-level", "warning"], env=self.env, cwd=ROOT, stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(self.base + "/health", timeout=2) as response:
                    if response.status == 200:
                        return
            except OSError:
                if self.proc.poll() is not None:
                    break
                time.sleep(0.3)
        self.close()
        raise RuntimeError("the perf instance did not start; see its server.log")

    def close(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()
        self.dir.cleanup()


# ── in-page instrumentation ──────────────────────────────────────

INIT_SCRIPT = r"""
(() => {
  const perf = (window.__perf = { firstCard: null, longTasks: [], cls: 0, pending: null });
  try { new PerformanceObserver((l) => { for (const e of l.getEntries()) perf.longTasks.push([e.startTime, e.duration]) })
    .observe({ type: 'longtask', buffered: true }) } catch (e) {}
  try { new PerformanceObserver((l) => { for (const e of l.getEntries()) if (!e.hadRecentInput) perf.cls += e.value })
    .observe({ type: 'layout-shift', buffered: true }) } catch (e) {}
  const frame = () => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done(performance.now()))));
  const look = () => {
    if (perf.firstCard == null && document.querySelector('[data-item-id]')) {
      perf.firstCard = -1;
      frame().then((t) => { perf.firstCard = t });
    }
  };
  new MutationObserver(look).observe(document, { childList: true, subtree: true });

  // Arm before an action: resolves with the time from the next trusted press to the frame after `done()` holds.
  perf.arm = (doneSource, event) => {
    const done = new Function('return (' + doneSource + ')');
    perf.pending = new Promise((resolve, reject) => {
      window.addEventListener(event, () => {
        const start = performance.now();
        const finish = () => frame().then((t) => resolve(t - start));
        if (done()) return finish();
        const observer = new MutationObserver(() => { if (done()) { observer.disconnect(); finish() } });
        observer.observe(document.documentElement, { childList: true, subtree: true, attributes: true, characterData: true });
        setTimeout(() => { observer.disconnect(); reject(new Error('timed out waiting for: ' + doneSource)) }, 20000);
      }, { capture: true, once: true });
    });
  };

  // Scroll the cover wall for `ms`, one step per frame, and record every frame's length.
  perf.scroll = (ms) => new Promise((resolve) => {
    const wall = [...document.querySelectorAll('.mobile-scroll')].find((el) => el.querySelector('[data-item-id]'));
    const gaps = [];
    const begin = performance.now();
    let last = begin;
    const step = (now) => {
      gaps.push(now - last);
      last = now;
      wall.scrollTop += 90;
      if (now - begin < ms) requestAnimationFrame(step);
      else resolve({ gaps: gaps.slice(1), cards: document.querySelectorAll('[data-item-id]').length,
                     nodes: document.getElementsByTagName('*').length });
    };
    requestAnimationFrame(step);
  });
})();
"""

FIRST_CARD_ID = "document.querySelector('[data-item-id]')?.dataset.itemId"


def _other_card(shown: str) -> str:
    """True once the wall shows cards again and the first one is not `shown` (placeholders do not count)."""
    return f"((id) => !!id && id !== {json.dumps(shown)})({FIRST_CARD_ID})"


def _resources(page) -> dict[str, Any]:
    """What the first screen took: everything that had arrived when the first card showed. Code fetched
    afterwards while the page is idle (the reader's) is not part of it. `api_requests` counts every
    request to the API until the network went quiet, which is where a request made twice shows."""
    return page.evaluate("""() => {
        const all = [...performance.getEntriesByType('resource'), ...performance.getEntriesByType('navigation')];
        const entries = all.filter((e) => e.responseEnd <= window.__perf.firstCard);
        const kind = (e) => e.entryType === 'navigation' ? 'html' : /\\.js(\\?|$)/.test(e.name) ? 'js' : /\\.css(\\?|$)/.test(e.name) ? 'css'
          : /\\.woff2?(\\?|$)/.test(e.name) ? 'font' : e.name.includes('/api/') ? 'api' : 'other';
        const out = { requests: entries.length, api_requests: all.filter((e) => kind(e) === 'api').length,
                      transfer_kb: 0, decoded_kb: 0, js_decoded_kb: 0, css_decoded_kb: 0, font_kb: 0 };
        for (const e of entries) {
            out.transfer_kb += (e.transferSize || 0) / 1024; out.decoded_kb += (e.decodedBodySize || 0) / 1024;
            if (kind(e) === 'js') out.js_decoded_kb += (e.decodedBodySize || 0) / 1024;
            if (kind(e) === 'css') out.css_decoded_kb += (e.decodedBodySize || 0) / 1024;
            if (kind(e) === 'font') out.font_kb += (e.transferSize || 0) / 1024;
        }
        return out;
    }""")


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))]


def _slow_down(context, page) -> None:
    session = context.new_cdp_session(page)
    session.send("Emulation.setCPUThrottlingRate", {"rate": 4})
    session.send("Network.enable")
    session.send("Network.emulateNetworkConditions", {
        "offline": False, "latency": 150, "downloadThroughput": 1.6 * 1024 * 1024 / 8, "uploadThroughput": 750 * 1024 / 8})


def _press(page, name: str) -> None:
    """Click the first visible control with this name (the sidebar row on a desktop, the bottom tab on a phone)."""
    width = page.viewport_size["width"]
    # Navigation only: on a phone every card has a 加星 button of its own.
    for locator in page.locator(".nav-row, .bottom-tab").filter(has_text=re.compile("^" + name)).all():
        box = locator.bounding_box() if locator.is_visible() else None
        # The phone keeps the sidebar off-screen to the left: "visible", but not there to press.
        if box and box["x"] >= 0 and box["x"] + box["width"] <= width:
            locator.click()
            return
    raise RuntimeError(f"no visible control named {name}")


def run_once(browser_type, profile: str, base: str, playwright, problems: list[str]) -> dict[str, float]:
    options: dict[str, Any] = {"viewport": {"width": 1920, "height": 1080}}
    if profile == "phone_slow":
        options = {"viewport": {"width": 390, "height": 844}, "is_mobile": True, "has_touch": True, "device_scale_factor": 3}
    elif profile == "phone_webkit":
        options = dict(playwright.devices["iPhone 15"])
    browser = browser_type.launch()
    out: dict[str, float] = {}
    try:
        context = browser.new_context(**options)
        context.add_init_script(INIT_SCRIPT)
        context.add_init_script("sessionStorage.setItem('omnikeep-setup-later', '1')")
        # The made-up items point at real sites, and the reader asks each site for its icon. Those
        # requests are answered here where they can be (not the ones a service worker makes), and
        # what another site answers is not this app's problem: example.org has no favicon, and its
        # 404 was the console error of unknown origin in the first baseline.
        context.route(lambda url: not url.startswith(base), lambda route: route.fulfill(status=204))
        page = context.new_page()

        def ours(url: str | None) -> bool:
            return not url or url.startswith(base)

        page.on("pageerror", lambda error: problems.append(f"[{profile}] page error: {error}"))
        page.on("console", lambda message: problems.append(
            f"[{profile}] console error: {message.text} ({message.location.get('url') or 'no address'})")
                if message.type == "error" and ours(message.location.get("url")) else None)
        page.on("response", lambda response: problems.append(f"[{profile}] HTTP {response.status} {response.url}")
                if response.status >= 400 and ours(response.url) else None)
        # A reload or a closed reader cancels what was still on its way; that is not a failure.
        page.on("requestfailed", lambda request: problems.append(
            f"[{profile}] no answer ({request.failure}): {request.method} {request.url}")
                if ours(request.url) and not re.search("abort|cancel", request.failure or "", re.I) else None)
        if profile == "phone_slow":
            _slow_down(context, page)
        tap = "pointerdown"

        # 1. First visit: nothing cached.
        page.goto(base + "/")
        page.wait_for_function("window.__perf.firstCard > 0", timeout=60000)
        out["cold_first_card_ms"] = page.evaluate("window.__perf.firstCard")
        page.wait_for_load_state("networkidle")
        out.update({"cold_" + key: value for key, value in _resources(page).items()})
        out["cold_long_tasks_ms"] = page.evaluate("window.__perf.longTasks.reduce((sum, t) => sum + t[1], 0)")
        out["cold_cls"] = page.evaluate("window.__perf.cls")

        # 2. Coming back: the HTTP cache and the service worker are warm.
        page.wait_for_timeout(600)
        page.reload()
        page.wait_for_function("window.__perf.firstCard > 0", timeout=60000)
        out["reload_first_card_ms"] = page.evaluate("window.__perf.firstCard")
        page.wait_for_load_state("networkidle")

        # 3. Another view, there and back.
        before = page.evaluate(FIRST_CARD_ID)
        page.evaluate(f"window.__perf.arm({json.dumps(_other_card(before))}, '{tap}')")
        _press(page, "加星")
        out["switch_view_ms"] = page.evaluate("window.__perf.pending")
        starred = page.evaluate(FIRST_CARD_ID)
        page.evaluate(f"window.__perf.arm({json.dumps(_other_card(starred))}, '{tap}')")
        _press(page, "收件匣")
        out["switch_back_ms"] = page.evaluate("window.__perf.pending")

        # 4. Open an item: the first time loads the reader's code, the second does not.
        reader = "!!document.querySelector('[data-reader-root] .prose-reader')?.textContent"
        cards = page.locator("[data-item-id] .cover-card__open")
        page.evaluate(f"window.__perf.arm({json.dumps(reader)}, '{tap}')")
        cards.nth(0).click()
        out["open_item_first_ms"] = page.evaluate("window.__perf.pending")
        page.keyboard.press("Escape")
        page.wait_for_selector("[data-reader-root]", state="detached")
        page.evaluate(f"window.__perf.arm({json.dumps(reader)}, '{tap}')")
        cards.nth(1).click()
        out["open_item_again_ms"] = page.evaluate("window.__perf.pending")
        page.keyboard.press("Escape")
        page.wait_for_selector("[data-reader-root]", state="detached")

        # 5. Scroll the wall for four seconds; pages load on the way.
        scroll = page.evaluate("window.__perf.scroll(4000)")
        gaps = scroll["gaps"]
        out["scroll_frame_p95_ms"] = _percentile(gaps, 0.95)
        out["scroll_frame_max_ms"] = max(gaps)
        out["scroll_slow_frames"] = sum(1 for gap in gaps if gap > 50)
        out["scroll_fps"] = 1000 * len(gaps) / sum(gaps)
        out["scroll_cards_loaded"] = scroll["cards"]
        out["scroll_dom_nodes"] = scroll["nodes"]

        # 6. Search: from the last key to the results.
        if profile != "desktop":
            _press(page, "搜尋")
        box = page.get_by_role("combobox", name="搜尋或提問").first
        box.click()
        page.keyboard.type("Kubernete")
        found = "!document.querySelector('[aria-busy=\"true\"]') && document.body.innerText.includes('Kubernetes')" \
                " && document.querySelector('[data-item-id]') != null && window.__searched === true"
        page.evaluate("""() => { window.__searched = false; const seen = window.fetch;
            window.fetch = (...a) => { const p = seen(...a); if (String(a[0]).includes('q=Kubernetes')) p.finally(() => { window.__searched = true }); return p } }""")
        page.evaluate(f"window.__perf.arm({json.dumps(found)}, 'keydown')")
        page.keyboard.press("s")
        out["search_ms"] = page.evaluate("window.__perf.pending")
        context.close()
    finally:
        browser.close()
    return out


def api_timings(base: str, key: str, rounds: int = 30) -> dict[str, float]:
    """The server's own time for the requests the first screen makes, on a kept-alive connection."""
    import http.client
    paths = {
        "api_items_page_ms": "/api/items?read=false&origin=curated&sort=newest&limit=60&offset=0",
        "api_items_page_deep_ms": "/api/items?read=false&origin=curated&sort=newest&limit=60&offset=600",
        "api_stats_ms": "/api/items/stats",
        "api_categories_ms": "/api/categories",
        "api_search_ms": "/api/items?q=Kubernetes&sort=newest&limit=60&offset=0",
    }
    host = base.removeprefix("http://")
    out: dict[str, float] = {}
    for name, path in paths.items():
        connection = http.client.HTTPConnection(host, timeout=30)
        times, size = [], 0
        for _ in range(rounds):
            started = time.perf_counter()
            connection.request("GET", path, headers={"Authorization": f"Bearer {key}", "Accept-Encoding": "gzip"})
            response = connection.getresponse()
            body = response.read()
            times.append((time.perf_counter() - started) * 1000)
            size = len(body)
            if response.status != 200:
                raise RuntimeError(f"{path} answered {response.status}")
        connection.close()
        out[name] = statistics.median(times[3:])
        out[name.replace("_ms", "_gzip_kb")] = size / 1024
    return out


PROFILES = {"desktop": "chromium", "phone_slow": "chromium", "phone_webkit": "webkit"}


def measure(base: str, key: str, runs: int, profiles: list[str]) -> tuple[dict[str, dict[str, float]], list[str]]:
    from playwright.sync_api import sync_playwright

    results: dict[str, dict[str, float]] = {"server": api_timings(base, key)}
    problems: list[str] = []
    with sync_playwright() as playwright:
        for profile in profiles:
            samples = []
            for run in range(runs):
                print(f"{profile}: run {run + 1} of {runs}", file=sys.stderr, flush=True)
                samples.append(run_once(getattr(playwright, PROFILES[profile]), profile, base, playwright, problems))
            results[profile] = {metric: statistics.median(sample[metric] for sample in samples) for metric in samples[0]}
    return results, problems


def over_budget(results: dict[str, dict[str, float]], budget: dict[str, dict[str, float]]) -> list[str]:
    """Every budgeted number that came out worse, among the profiles that were measured (--profiles
    can leave some out). `scroll_fps` is a floor; everything else a ceiling."""
    failures = []
    for profile, limits in budget.items():
        if profile.startswith("_"):
            continue
        if profile not in results:
            if profile != "server" and profile not in PROFILES:
                failures.append(f"{profile}: the budget names a profile that does not exist")
            continue
        for metric, limit in limits.items():
            value = results.get(profile, {}).get(metric)
            if value is None:
                failures.append(f"{profile}.{metric}: not measured")
            elif (value < limit) if metric.endswith("_fps") else (value > limit):
                failures.append(f"{profile}.{metric}: {value:.1f} (budget {limit})")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--seed-only", type=int, metavar="N", help=argparse.SUPPRESS)
    parser.add_argument("--items", type=int, default=1500, help="made-up items in the throwaway database")
    parser.add_argument("--runs", type=int, default=5, help="browser runs per profile; the median is reported")
    parser.add_argument("--profiles", default=",".join(PROFILES), help="comma-separated: " + ", ".join(PROFILES))
    parser.add_argument("--out", type=Path, help="write the numbers here as JSON")
    parser.add_argument("--no-gate", action="store_true", help="measure only, do not compare with the budget")
    args = parser.parse_args(argv)
    if args.seed_only is not None:
        seed(args.seed_only)
        return 0
    if not (ROOT / "static" / "dist" / "index.html").is_file():
        print("static/dist is missing: run `npm run build` in frontend/ first.")
        return 2

    instance = Instance(args.items)
    try:
        results, problems = measure(instance.base, instance.key, args.runs, args.profiles.split(","))
    finally:
        instance.close()
    for profile, numbers in results.items():
        print(f"\n[{profile}]")
        for metric, value in numbers.items():
            print(f"  {metric:28} {value:10.1f}")
    if args.out:
        args.out.write_text(json.dumps({"items": args.items, "runs": args.runs, "results": results, "problems": problems},
                                       ensure_ascii=False, indent=2), encoding="utf-8")
    failures = [] if args.no_gate else over_budget(results, json.loads(BUDGET.read_text(encoding="utf-8")))
    for line in dict.fromkeys(problems):
        print("PROBLEM", line)
    for line in failures:
        print("OVER BUDGET", line)
    if problems or failures:
        return 1
    print("\nperf gate: ok" if not args.no_gate else "\nmeasured (no gate)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
