"""`async def` 路由不准新增「直接呼叫同步資料庫函式」（只減不增的允許清單）。

FastAPI 在事件迴圈上直接執行 `async def` 路由的內容；裡面呼叫 `app/database.py`
的同步 SQLite 函式時，整個服務在那段時間不回應任何請求（架構提案
`docs/proposals/2026-12-09-architecture-review.md` 第 3 項）。Ruff 的 `ASYNC`
規則抓不到 SQLite，所以用 AST 掃描補上這條機器檢查：

- 掃 `app/routers/*.py` 裡掛 `@<APIRouter 變數>.get/post/put/patch/delete/api_route`
  的 `async def`。
- 函式本體（不含巢狀 `def`／`lambda`）裡，直接呼叫 `app/database.py` 頂層同步
  `def` 的地方都算違規；不論是模組層或函式內 `from app.database import X [as Y]`、
  `import app.database as db` 或 `from app import database` 後用 `db.X(...)`。
- `await asyncio.to_thread(X, ...)`、`run_in_threadpool(X, ...)` 只把 X 當參數傳，
  不是呼叫，不算違規；改成一般 `def` 路由也不算（FastAPI 會丟到工作執行緒）。

`ALLOWED` 是 2026-12-09（main `6827782`）的現況，只能變少：
- 新寫的 `async def` 路由直接打同步資料庫 → `test_no_new_async_route_calls_sync_db` 變紅。
- 修掉某個舊路由後沒從清單拿掉 → `test_allowlist_has_no_stale_entries` 變紅，
  逼清單跟著縮小。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ROUTERS_DIR = ROOT / "app" / "routers"
DATABASE_FILE = ROOT / "app" / "database.py"

ROUTE_METHODS = frozenset({"get", "post", "put", "patch", "delete", "api_route"})

# (檔名, async 路由函式名, 直接呼叫的 database 函式) — 2026-12-09 基線（46 個路由），只能刪不能加。
# 以呼叫為單位：清單裡的路由再多直接打一個同步函式也會變紅。
ALLOWED: frozenset[tuple[str, str, str]] = frozenset(
    {
        # 由 scan_violations() 產生；修掉一個呼叫就刪一行。
        ("behavior.py", "deck", "get_approvals_deck"),
        ("behavior.py", "deck", "get_daily_review_deck"),
        ("behavior.py", "deck", "get_inbox_triage_deck"),
        ("behavior.py", "deck", "get_swipe_deck"),
        ("behavior.py", "inbox_triage", "get_item_by_id"),
        ("behavior.py", "inbox_triage", "log_behavior_event"),
        ("behavior.py", "inbox_triage", "record_swipe"),
        ("behavior.py", "inbox_triage", "update_item_field"),
        ("behavior.py", "record_event", "log_behavior_event"),
        ("behavior.py", "record_event", "record_swipe"),
        ("behavior.py", "stats", "get_behavior_stats"),
        ("behavior.py", "undo_action", "reopen_proposal"),
        ("behavior.py", "undo_action", "undo_swipe_event"),
        ("behavior.py", "undo_action", "update_item_field"),
        ("categories.py", "create_category", "add_category"),
        ("categories.py", "remove_category", "delete_category"),
        ("evaluations.py", "trigger_item_evaluation", "get_item_by_id"),
        ("ingest.py", "ingest_url", "create_ingest_task"),
        ("items.py", "analyze_item", "get_item_by_id"),
        ("items.py", "export_items", "get_items"),
        ("items.py", "get_deep_diagram_status", "get_item_by_id"),
        ("items.py", "get_item_graph_endpoint", "get_item_knowledge_graph"),
        ("items.py", "import_bookmarks_endpoint", "create_ingest_task"),
        ("items.py", "import_bookmarks_endpoint", "save_item_if_new"),
        ("items.py", "seed_demo", "seed_demo_items"),
        ("items.py", "update_item", "get_item_by_id"),
        ("items.py", "update_item", "set_items_archived"),
        ("items.py", "update_item", "update_item_field"),
        ("push.py", "push_config", "list_push_subscriptions"),
        ("push.py", "subscribe", "upsert_push_subscription"),
        ("push.py", "unsubscribe", "delete_push_subscription"),
        ("radar.py", "apply_dreampass", "apply_dreampass_proposal"),
        ("radar.py", "apply_dreampass", "get_interest_profile_record"),
        ("radar.py", "create_or_update_source", "save_radar_source"),
        ("radar.py", "dismiss_dreampass", "dismiss_dreampass_proposal"),
        ("radar.py", "get_latest_dreampass", "get_latest_dreampass_proposal"),
        ("radar.py", "get_profile", "get_interest_profile_record"),
        ("radar.py", "get_settings", "get_radar_settings"),
        ("radar.py", "handle_signal_tuning", "tune_topic_signal"),
        ("radar.py", "list_digests", "get_latest_radar_digests"),
        ("radar.py", "list_sources", "get_all_radar_sources"),
        ("radar.py", "list_topics", "get_all_topic_weights"),
        ("radar.py", "remove_source", "delete_radar_source"),
        ("radar.py", "toggle_source", "toggle_radar_source_active"),
        ("radar.py", "update_profile", "get_interest_profile_record"),
        ("radar.py", "update_profile", "set_interest_profile"),
        ("radar.py", "update_settings", "update_radar_settings"),
        ("rules.py", "add_rule", "create_rule"),
        ("rules.py", "add_rule", "get_rule"),
        ("rules.py", "fetch_rule", "get_rule"),
        ("rules.py", "list_rules", "get_all_rules"),
        ("rules.py", "modify_rule", "get_rule"),
        ("rules.py", "modify_rule", "update_rule"),
        ("rules.py", "remove_rule", "delete_rule"),
        ("watch.py", "backup_status", "get_backup_runs"),
        ("watch.py", "create_target", "add_watch_target"),
        ("watch.py", "decide", "decide_proposal"),
        ("watch.py", "list_proposals", "get_item_by_id"),
        ("watch.py", "list_proposals", "get_proposals"),
        ("watch.py", "list_targets", "get_watch_targets"),
        ("watch.py", "patch_target", "update_watch_target"),
        ("watch.py", "remove_target", "delete_watch_target"),
        ("watch.py", "trigger_scan", "get_watch_target"),
    }
)


def sync_database_functions(path: Path = DATABASE_FILE) -> frozenset[str]:
    """`app/database.py` 頂層的同步 `def`（不含 `async def`、不含底線開頭的私有函式也照算）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return frozenset(node.name for node in tree.body if isinstance(node, ast.FunctionDef))


def _router_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        func = node.value.func
        func_name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if func_name != "APIRouter":
            continue
        names.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return names


def _is_route(fn: ast.AsyncFunctionDef, routers: set[str]) -> bool:
    for dec in fn.decorator_list:
        if (
            isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and dec.func.attr in ROUTE_METHODS
            and isinstance(dec.func.value, ast.Name)
            and dec.func.value.id in routers
        ):
            return True
    return False


def _database_bindings(nodes: list[ast.stmt], db_funcs: frozenset[str]) -> tuple[dict[str, str], set[str]]:
    """回傳 (本地名稱 → database 函式名, 指向 app.database 模組的別名)。只看這層的 import。"""
    funcs: dict[str, str] = {}
    modules: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == "app.database":
                for alias in node.names:
                    if alias.name in db_funcs:
                        funcs[alias.asname or alias.name] = alias.name
            elif node.module == "app":
                for alias in node.names:
                    if alias.name == "database":
                        modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "app.database" and alias.asname:
                    modules.add(alias.asname)
    return funcs, modules


def _walk_body_skipping_nested(fn: ast.AsyncFunctionDef):
    """走訪函式本體，不進巢狀 def／async def／lambda／class（那些不在這次呼叫裡執行）。"""
    nested = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
    stack: list[ast.AST] = [stmt for stmt in fn.body if not isinstance(stmt, nested)]
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if isinstance(child, nested):
                continue
            stack.append(child)


def _function_level_imports(fn: ast.AsyncFunctionDef) -> list[ast.stmt]:
    return [n for n in _walk_body_skipping_nested(fn) if isinstance(n, (ast.Import, ast.ImportFrom))]


def scan_violations(
    routers_dir: Path = ROUTERS_DIR, database_file: Path = DATABASE_FILE
) -> dict[tuple[str, str], list[str]]:
    """回傳 {(檔名, 路由函式名): [直接呼叫到的 database 函式, ...]}。"""
    db_funcs = sync_database_functions(database_file)
    found: dict[tuple[str, str], list[str]] = {}
    for path in sorted(routers_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        routers = _router_names(tree)
        if not routers:
            continue
        mod_funcs, mod_modules = _database_bindings(tree.body, db_funcs)
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.AsyncFunctionDef) or not _is_route(fn, routers):
                continue
            local_funcs, local_modules = _database_bindings(_function_level_imports(fn), db_funcs)
            funcs = {**mod_funcs, **local_funcs}
            modules = mod_modules | local_modules
            calls: list[str] = []
            for node in _walk_body_skipping_nested(fn):
                if not isinstance(node, ast.Call):
                    continue
                target = node.func
                if isinstance(target, ast.Name) and target.id in funcs:
                    calls.append(funcs[target.id])
                elif (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id in modules
                    and target.attr in db_funcs
                ):
                    calls.append(target.attr)
            if calls:
                found[(path.name, fn.name)] = sorted(set(calls))
    return found


def test_scanner_sees_routes_and_database_functions():
    """防假綠燈：掃描器要真的讀到路由與資料庫函式，否則下面兩條永遠綠。"""
    db_funcs = sync_database_functions()
    assert len(db_funcs) > 50, f"app/database.py 只讀到 {len(db_funcs)} 個同步函式"
    route_count = 0
    for path in ROUTERS_DIR.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        routers = _router_names(tree)
        route_count += sum(1 for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and _is_route(n, routers))
    assert route_count > 50, f"app/routers 只讀到 {route_count} 個 async 路由"


def as_triples(found: dict[tuple[str, str], list[str]]) -> set[tuple[str, str, str]]:
    return {(f, fn, call) for (f, fn), calls in found.items() for call in calls}


def check_no_new(found: dict[tuple[str, str], list[str]], allowed: frozenset[tuple[str, str, str]]) -> None:
    new = as_triples(found) - allowed
    assert not new, (
        "這些 async def 路由直接呼叫了 app/database.py 的同步函式，會卡住事件迴圈。"
        "改成一般 def 路由，或用 `await asyncio.to_thread(func, ...)`：\n"
        + "\n".join(f"  {f}::{fn} → {call}" for f, fn, call in sorted(new))
    )


def check_no_stale(found: dict[tuple[str, str], list[str]], allowed: frozenset[tuple[str, str, str]]) -> None:
    stale = allowed - as_triples(found)
    assert not stale, (
        "這些呼叫已經不在（改成 to_thread、改成一般 def 或改名），請從 ALLOWED 拿掉讓清單變少：\n"
        + "\n".join(f"  {f}::{fn} → {call}" for f, fn, call in sorted(stale))
    )


def test_no_new_async_route_calls_sync_db():
    check_no_new(scan_violations(), ALLOWED)


def test_allowlist_has_no_stale_entries():
    check_no_stale(scan_violations(), ALLOWED)


def test_checks_fail_on_synthetic_violations():
    """防假綠燈：兩個檢查本身拿掉 assert 時這條會紅。"""
    found = {("a.py", "old"): ["get_rule", "list_rules"], ("a.py", "new"): ["get_rule"]}
    everything = frozenset(as_triples(found))
    with pytest.raises(AssertionError, match="a.py::new"):
        check_no_new(found, everything - {("a.py", "new", "get_rule")})
    with pytest.raises(AssertionError, match="list_rules"):
        check_no_new(found, everything - {("a.py", "old", "list_rules")})
    with pytest.raises(AssertionError, match="b.py::gone"):
        check_no_stale(found, everything | {("b.py", "gone", "get_rule")})
    check_no_new(found, everything)
    check_no_stale(found, everything)


def test_allowlist_only_shrinks_from_baseline():
    # 2026-12-09 基線 46 個路由、63 個呼叫；這兩個數字只能往下改。
    assert len({(f, fn) for f, fn, _ in ALLOWED}) <= 46
    assert len(ALLOWED) <= 63


def _scan_source(tmp_path: Path, router_src: str) -> dict[tuple[str, str], list[str]]:
    routers = tmp_path / "routers"
    routers.mkdir()
    (routers / "demo.py").write_text(router_src, encoding="utf-8")
    db = tmp_path / "database.py"
    db.write_text("def get_item_by_id(i):\n    pass\n\ndef list_rules():\n    pass\n", encoding="utf-8")
    return scan_violations(routers, db)


def test_scanner_catches_each_import_style(tmp_path):
    src = """
from fastapi import APIRouter
from app.database import get_item_by_id
from app.database import list_rules as lr
import app.database as dbm
from app import database

router = APIRouter()

@router.get("/a")
async def direct(i: int):
    return get_item_by_id(i)

@router.post("/b")
async def aliased():
    return lr()

@router.put("/c")
async def module_alias():
    return dbm.list_rules()

@router.delete("/d")
async def module_from_app():
    return database.get_item_by_id(1)

@router.patch("/e")
async def local_import():
    from app.database import list_rules
    return list_rules()
"""
    found = _scan_source(tmp_path, src)
    assert set(found) == {
        ("demo.py", "direct"),
        ("demo.py", "aliased"),
        ("demo.py", "module_alias"),
        ("demo.py", "module_from_app"),
        ("demo.py", "local_import"),
    }


def test_scanner_allows_offloaded_and_sync_routes(tmp_path):
    src = """
import asyncio
from fastapi import APIRouter
from starlette.concurrency import run_in_threadpool
from app.database import get_item_by_id

router = APIRouter()

@router.get("/a")
async def offloaded(i: int):
    return await asyncio.to_thread(get_item_by_id, i)

@router.get("/b")
async def threadpool(i: int):
    return await run_in_threadpool(get_item_by_id, i)

@router.get("/c")
def plain_def(i: int):
    return get_item_by_id(i)

@router.get("/d")
async def nested_helper(i: int):
    def work():
        return get_item_by_id(i)
    return await asyncio.to_thread(work)

async def not_a_route(i: int):
    return get_item_by_id(i)
"""
    assert _scan_source(tmp_path, src) == {}
