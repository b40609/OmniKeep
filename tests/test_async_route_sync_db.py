"""`async def` 路由不准新增「直接呼叫同步資料庫函式」（只減不增的允許清單）。

FastAPI 在事件迴圈上直接執行 `async def` 路由的內容；裡面呼叫 `app/database.py`
的同步 SQLite 函式時，整個服務在那段時間不回應任何請求（架構提案
`docs/proposals/2026-12-09-architecture-review.md` 第 3 項）。Ruff 的 `ASYNC`
規則抓不到 SQLite，所以用 AST 掃描補上這條機器檢查：

- 掃 `app/routers/*.py` 裡掛 `@<APIRouter 變數>.get/post/put/patch/delete/api_route`
  的 `async def`。
- 函式本體（不含巢狀 `def`／`async def`／`lambda` 的函式本體，但包含其定義當下
  立刻求值的預設引數與裝飾器，以及巢狀 `class` 本體）裡，直接呼叫
  `app/database.py` 頂層同步 `def` 的每一處呼叫點都計數；不論是模組層或函式內
  `from app.database import X [as Y]`、`import app.database [as db]`、
  `import app [as a]` 或 `from app import database [as db]`。
- `await asyncio.to_thread(X, ...)`、`run_in_threadpool(X, ...)` 只把 X 當參數傳，
  不是呼叫，不算違規；改成一般 `def` 路由也不算（FastAPI 會丟到工作執行緒）。

`BASELINE_2026_12_09` 是 2026-12-09（main `6827782`）的凍結現況，不准修改；
`ALLOWED` 是目前尚未改掉的計數清單，只能是基線的子集且每項次數只減不增：
- 新寫 `async def` 路由直接打同步資料庫，或在既有路由多加一次同一函式呼叫 →
  `test_no_new_async_route_calls_sync_db` 變紅。
- 修掉某處呼叫後沒從 `ALLOWED` 縮減計數或移除條目 →
  `test_allowlist_has_no_stale_entries` 變紅。
- 試圖以新呼叫替換既有條目或調高次數 →
  `test_allowlist_only_shrinks_from_baseline` 變紅。
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

import pytest

ROOT = Path(__file__).resolve().parent.parent
ROUTERS_DIR = ROOT / "app" / "routers"
DATABASE_FILE = ROOT / "app" / "database.py"

ROUTE_METHODS = frozenset({"get", "post", "put", "patch", "delete", "api_route"})

# (檔名, async 路由函式名, 直接呼叫的 database 函式): 呼叫次數
# 2026-12-09 凍結基線（46 個路由、63 種呼叫、67 處呼叫點），只讀凍結、不得擴充或替換。
BASELINE_2026_12_09: Mapping[tuple[str, str, str], int] = MappingProxyType(
    {
        ("behavior.py", "deck", "get_approvals_deck"): 1,
        ("behavior.py", "deck", "get_daily_review_deck"): 1,
        ("behavior.py", "deck", "get_inbox_triage_deck"): 1,
        ("behavior.py", "deck", "get_swipe_deck"): 1,
        ("behavior.py", "inbox_triage", "get_item_by_id"): 1,
        ("behavior.py", "inbox_triage", "log_behavior_event"): 2,
        ("behavior.py", "inbox_triage", "record_swipe"): 1,
        ("behavior.py", "inbox_triage", "update_item_field"): 2,
        ("behavior.py", "record_event", "log_behavior_event"): 1,
        ("behavior.py", "record_event", "record_swipe"): 1,
        ("behavior.py", "stats", "get_behavior_stats"): 1,
        ("behavior.py", "undo_action", "reopen_proposal"): 1,
        ("behavior.py", "undo_action", "undo_swipe_event"): 1,
        ("behavior.py", "undo_action", "update_item_field"): 1,
        ("categories.py", "create_category", "add_category"): 1,
        ("categories.py", "remove_category", "delete_category"): 1,
        ("evaluations.py", "trigger_item_evaluation", "get_item_by_id"): 1,
        ("ingest.py", "ingest_url", "create_ingest_task"): 2,
        ("items.py", "analyze_item", "get_item_by_id"): 2,
        ("items.py", "export_items", "get_items"): 1,
        ("items.py", "get_deep_diagram_status", "get_item_by_id"): 1,
        ("items.py", "get_item_graph_endpoint", "get_item_knowledge_graph"): 1,
        ("items.py", "import_bookmarks_endpoint", "create_ingest_task"): 1,
        ("items.py", "import_bookmarks_endpoint", "save_item_if_new"): 1,
        ("items.py", "seed_demo", "seed_demo_items"): 1,
        ("items.py", "update_item", "get_item_by_id"): 1,
        ("items.py", "update_item", "set_items_archived"): 1,
        ("items.py", "update_item", "update_item_field"): 1,
        ("push.py", "push_config", "list_push_subscriptions"): 1,
        ("push.py", "subscribe", "upsert_push_subscription"): 1,
        ("push.py", "unsubscribe", "delete_push_subscription"): 1,
        ("radar.py", "apply_dreampass", "apply_dreampass_proposal"): 1,
        ("radar.py", "apply_dreampass", "get_interest_profile_record"): 1,
        ("radar.py", "create_or_update_source", "save_radar_source"): 1,
        ("radar.py", "dismiss_dreampass", "dismiss_dreampass_proposal"): 1,
        ("radar.py", "get_latest_dreampass", "get_latest_dreampass_proposal"): 1,
        ("radar.py", "get_profile", "get_interest_profile_record"): 1,
        ("radar.py", "get_settings", "get_radar_settings"): 1,
        ("radar.py", "handle_signal_tuning", "tune_topic_signal"): 1,
        ("radar.py", "list_digests", "get_latest_radar_digests"): 1,
        ("radar.py", "list_sources", "get_all_radar_sources"): 1,
        ("radar.py", "list_topics", "get_all_topic_weights"): 1,
        ("radar.py", "remove_source", "delete_radar_source"): 1,
        ("radar.py", "toggle_source", "toggle_radar_source_active"): 1,
        ("radar.py", "update_profile", "get_interest_profile_record"): 1,
        ("radar.py", "update_profile", "set_interest_profile"): 1,
        ("radar.py", "update_settings", "update_radar_settings"): 1,
        ("rules.py", "add_rule", "create_rule"): 1,
        ("rules.py", "add_rule", "get_rule"): 1,
        ("rules.py", "fetch_rule", "get_rule"): 1,
        ("rules.py", "list_rules", "get_all_rules"): 1,
        ("rules.py", "modify_rule", "get_rule"): 1,
        ("rules.py", "modify_rule", "update_rule"): 1,
        ("rules.py", "remove_rule", "delete_rule"): 1,
        ("watch.py", "backup_status", "get_backup_runs"): 1,
        ("watch.py", "create_target", "add_watch_target"): 1,
        ("watch.py", "decide", "decide_proposal"): 1,
        ("watch.py", "list_proposals", "get_item_by_id"): 1,
        ("watch.py", "list_proposals", "get_proposals"): 1,
        ("watch.py", "list_targets", "get_watch_targets"): 1,
        ("watch.py", "patch_target", "update_watch_target"): 1,
        ("watch.py", "remove_target", "delete_watch_target"): 1,
        ("watch.py", "trigger_scan", "get_watch_target"): 1,
    }
)

# 目前尚未改掉的呼叫次數；修掉一處呼叫就把對應次數減 1（歸 0 即刪行）。
# 只能是 BASELINE_2026_12_09 的子集，不能新增、替換或調高次數。
ALLOWED: dict[tuple[str, str, str], int] = {
    ("behavior.py", "deck", "get_approvals_deck"): 1,
    ("behavior.py", "deck", "get_daily_review_deck"): 1,
    ("behavior.py", "deck", "get_inbox_triage_deck"): 1,
    ("behavior.py", "deck", "get_swipe_deck"): 1,
    ("behavior.py", "inbox_triage", "get_item_by_id"): 1,
    ("behavior.py", "inbox_triage", "log_behavior_event"): 2,
    ("behavior.py", "inbox_triage", "record_swipe"): 1,
    ("behavior.py", "inbox_triage", "update_item_field"): 2,
    ("behavior.py", "record_event", "log_behavior_event"): 1,
    ("behavior.py", "record_event", "record_swipe"): 1,
    ("behavior.py", "stats", "get_behavior_stats"): 1,
    ("behavior.py", "undo_action", "reopen_proposal"): 1,
    ("behavior.py", "undo_action", "undo_swipe_event"): 1,
    ("behavior.py", "undo_action", "update_item_field"): 1,
    ("categories.py", "create_category", "add_category"): 1,
    ("categories.py", "remove_category", "delete_category"): 1,
    ("evaluations.py", "trigger_item_evaluation", "get_item_by_id"): 1,
    ("ingest.py", "ingest_url", "create_ingest_task"): 2,
    ("items.py", "analyze_item", "get_item_by_id"): 2,
    ("items.py", "export_items", "get_items"): 1,
    ("items.py", "get_deep_diagram_status", "get_item_by_id"): 1,
    ("items.py", "get_item_graph_endpoint", "get_item_knowledge_graph"): 1,
    ("items.py", "import_bookmarks_endpoint", "create_ingest_task"): 1,
    ("items.py", "import_bookmarks_endpoint", "save_item_if_new"): 1,
    ("items.py", "seed_demo", "seed_demo_items"): 1,
    ("items.py", "update_item", "get_item_by_id"): 1,
    ("items.py", "update_item", "set_items_archived"): 1,
    ("items.py", "update_item", "update_item_field"): 1,
    ("push.py", "push_config", "list_push_subscriptions"): 1,
    ("push.py", "subscribe", "upsert_push_subscription"): 1,
    ("push.py", "unsubscribe", "delete_push_subscription"): 1,
    ("radar.py", "apply_dreampass", "apply_dreampass_proposal"): 1,
    ("radar.py", "apply_dreampass", "get_interest_profile_record"): 1,
    ("radar.py", "create_or_update_source", "save_radar_source"): 1,
    ("radar.py", "dismiss_dreampass", "dismiss_dreampass_proposal"): 1,
    ("radar.py", "get_latest_dreampass", "get_latest_dreampass_proposal"): 1,
    ("radar.py", "get_profile", "get_interest_profile_record"): 1,
    ("radar.py", "get_settings", "get_radar_settings"): 1,
    ("radar.py", "handle_signal_tuning", "tune_topic_signal"): 1,
    ("radar.py", "list_digests", "get_latest_radar_digests"): 1,
    ("radar.py", "list_sources", "get_all_radar_sources"): 1,
    ("radar.py", "list_topics", "get_all_topic_weights"): 1,
    ("radar.py", "remove_source", "delete_radar_source"): 1,
    ("radar.py", "toggle_source", "toggle_radar_source_active"): 1,
    ("radar.py", "update_profile", "get_interest_profile_record"): 1,
    ("radar.py", "update_profile", "set_interest_profile"): 1,
    ("radar.py", "update_settings", "update_radar_settings"): 1,
    ("rules.py", "add_rule", "create_rule"): 1,
    ("rules.py", "add_rule", "get_rule"): 1,
    ("rules.py", "fetch_rule", "get_rule"): 1,
    ("rules.py", "list_rules", "get_all_rules"): 1,
    ("rules.py", "modify_rule", "get_rule"): 1,
    ("rules.py", "modify_rule", "update_rule"): 1,
    ("rules.py", "remove_rule", "delete_rule"): 1,
    ("watch.py", "backup_status", "get_backup_runs"): 1,
    ("watch.py", "create_target", "add_watch_target"): 1,
    ("watch.py", "decide", "decide_proposal"): 1,
    ("watch.py", "list_proposals", "get_item_by_id"): 1,
    ("watch.py", "list_proposals", "get_proposals"): 1,
    ("watch.py", "list_targets", "get_watch_targets"): 1,
    ("watch.py", "patch_target", "update_watch_target"): 1,
    ("watch.py", "remove_target", "delete_watch_target"): 1,
    ("watch.py", "trigger_scan", "get_watch_target"): 1,
}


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


def _attr_chain(node: ast.expr) -> tuple[str, ...] | None:
    """把 `a.b.c` 轉成 `('a', 'b', 'c')`，非純名稱屬性鏈回傳 `None`。"""
    parts: list[str] = []
    cur: ast.expr = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return tuple(reversed(parts))
    return None


def _database_bindings(
    nodes: list[ast.stmt], db_funcs: frozenset[str]
) -> tuple[dict[str, str], set[tuple[str, ...]]]:
    """回傳 (本地名稱 → database 函式名, 指向 app.database 模組的屬性鏈)。只看這層的 import。"""
    funcs: dict[str, str] = {}
    modules: set[tuple[str, ...]] = set()
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == "app.database":
                for alias in node.names:
                    if alias.name in db_funcs:
                        funcs[alias.asname or alias.name] = alias.name
            elif node.module == "app":
                for alias in node.names:
                    if alias.name == "database":
                        modules.add((alias.asname or alias.name,))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "app.database":
                    if alias.asname:
                        modules.add((alias.asname,))
                    else:
                        modules.add(("app", "database"))
                elif alias.name == "app":
                    modules.add((alias.asname or "app", "database"))
    return funcs, modules


def _has_future_annotations(tree: ast.Module) -> bool:
    """檢查模組是否啟用 `from __future__ import annotations`（PEP 563 延遲註標）。"""
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            if any(alias.name == "annotations" for alias in node.names):
                return True
    return False


def _eager_children_of_deferred(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
    *,
    eager_annotations: bool,
) -> list[ast.AST]:
    """巢狀 def／async def／lambda 建立當下即同步求值的運算式（不含延後執行的函式本體）。

    PEP 695 泛型參數（`type_params`）自 Python 3.12 起一律延遲求值，故不列入；
    函式參數與回傳標註僅在未啟用 `from __future__ import annotations` 且於
    Python 3.12（本專案最低支援與 Docker 版本）會同步求值，依 `eager_annotations` 判定。
    """
    eager: list[ast.AST] = []
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        eager.extend(node.decorator_list)
        if eager_annotations:
            if node.returns is not None:
                eager.append(node.returns)
            all_args = [
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
            ]
            if node.args.vararg is not None:
                all_args.append(node.args.vararg)
            if node.args.kwarg is not None:
                all_args.append(node.args.kwarg)
            eager.extend(arg.annotation for arg in all_args if arg.annotation is not None)
    eager.extend(node.args.defaults)
    eager.extend(d for d in node.args.kw_defaults if d is not None)
    return eager


def _walk_body_skipping_nested(fn: ast.AsyncFunctionDef, *, eager_annotations: bool = True):
    """走訪函式本體中在本次路由呼叫即同步執行的節點。

    不進入巢狀 def／async def／lambda 的函式本體（那些延後呼叫），但會走訪它們在
    定義當下立刻求值的預設引數、裝飾器與（未延遲時）型別標註；巢狀 class 的定義
    本體在執行時即同步求值，因此照常走訪 class（其內方法本體仍不會進入）。
    """
    deferred = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
    stack: list[ast.AST] = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, deferred):
            stack.extend(_eager_children_of_deferred(node, eager_annotations=eager_annotations))
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _function_level_imports(fn: ast.AsyncFunctionDef, *, eager_annotations: bool = True) -> list[ast.stmt]:
    return [
        n
        for n in _walk_body_skipping_nested(fn, eager_annotations=eager_annotations)
        if isinstance(n, (ast.Import, ast.ImportFrom))
    ]


def scan_violations(
    routers_dir: Path = ROUTERS_DIR, database_file: Path = DATABASE_FILE
) -> Counter[tuple[str, str, str]]:
    """回傳 Counter({(檔名, 路由函式名, 直接呼叫的 database 函式): 呼叫次數})。"""
    db_funcs = sync_database_functions(database_file)
    counts: Counter[tuple[str, str, str]] = Counter()
    for path in sorted(routers_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        routers = _router_names(tree)
        if not routers:
            continue
        eager_annotations = not _has_future_annotations(tree)
        mod_funcs, mod_modules = _database_bindings(tree.body, db_funcs)
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.AsyncFunctionDef) or not _is_route(fn, routers):
                continue
            local_funcs, local_modules = _database_bindings(
                _function_level_imports(fn, eager_annotations=eager_annotations), db_funcs
            )
            funcs = {**mod_funcs, **local_funcs}
            modules = mod_modules | local_modules
            for node in _walk_body_skipping_nested(fn, eager_annotations=eager_annotations):
                if not isinstance(node, ast.Call):
                    continue
                target = node.func
                if isinstance(target, ast.Name) and target.id in funcs:
                    counts[(path.name, fn.name, funcs[target.id])] += 1
                elif (
                    isinstance(target, ast.Attribute)
                    and _attr_chain(target.value) in modules
                    and target.attr in db_funcs
                ):
                    counts[(path.name, fn.name, target.attr)] += 1
    return counts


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


def check_no_new(
    found: Mapping[tuple[str, str, str], int], allowed: Mapping[tuple[str, str, str], int]
) -> None:
    excess = [
        (key, count, allowed.get(key, 0))
        for key, count in sorted(found.items())
        if count > allowed.get(key, 0)
    ]
    assert not excess, (
        "這些 async def 路由新增了直接呼叫 app/database.py 同步函式的呼叫點，會卡住事件迴圈。"
        "改成一般 def 路由，或用 `await asyncio.to_thread(func, ...)`：\n"
        + "\n".join(
            f"  {f}::{fn} → {call}（實際 {actual} 次，允許 {limit} 次）"
            for (f, fn, call), actual, limit in excess
        )
    )


def check_no_stale(
    found: Mapping[tuple[str, str, str], int], allowed: Mapping[tuple[str, str, str], int]
) -> None:
    stale = [
        (key, found.get(key, 0), limit)
        for key, limit in sorted(allowed.items())
        if limit > found.get(key, 0)
    ]
    assert not stale, (
        "這些同步呼叫已減少或移除（改成 to_thread、改成一般 def 或改名），請同步縮減 ALLOWED：\n"
        + "\n".join(
            f"  {f}::{fn} → {call}（實際 {actual} 次，清單仍允許 {limit} 次）"
            for (f, fn, call), actual, limit in stale
        )
    )


def check_subset_of_baseline(
    allowed: Mapping[tuple[str, str, str], int], baseline: Mapping[tuple[str, str, str], int]
) -> None:
    unexpected = sorted(set(allowed) - set(baseline))
    assert not unexpected, (
        "ALLOWED 不得新增或替換不在 2026-12-09 凍結基線內的條目：\n"
        + "\n".join(f"  {f}::{fn} → {call}" for f, fn, call in unexpected)
    )
    invalid_counts = [
        (key, count, baseline[key])
        for key, count in sorted(allowed.items())
        if count <= 0 or count > baseline[key]
    ]
    assert not invalid_counts, (
        "ALLOWED 的每項次數必須介於 1 與基線次數之間：\n"
        + "\n".join(
            f"  {f}::{fn} → {call}（目前 {count}，基線 {limit}）"
            for (f, fn, call), count, limit in invalid_counts
        )
    )


def test_no_new_async_route_calls_sync_db():
    check_no_new(scan_violations(), ALLOWED)


def test_allowlist_has_no_stale_entries():
    check_no_stale(scan_violations(), ALLOWED)


def test_checks_fail_on_synthetic_violations():
    """防假綠燈：三個檢查本身拿掉 assert 時這條會紅，且涵蓋同函式重複呼叫與條目替換。"""
    found = Counter(
        {
            ("a.py", "old", "get_rule"): 1,
            ("a.py", "old", "list_rules"): 2,
            ("a.py", "new", "get_rule"): 1,
        }
    )
    baseline = dict(found)
    with pytest.raises(AssertionError, match="a.py::new"):
        check_no_new(found, {k: v for k, v in baseline.items() if k != ("a.py", "new", "get_rule")})
    with pytest.raises(AssertionError, match="list_rules"):
        check_no_new(found, {**baseline, ("a.py", "old", "list_rules"): 1})
    with pytest.raises(AssertionError, match="b.py::gone"):
        check_no_stale(found, {**baseline, ("b.py", "gone", "get_rule"): 1})
    with pytest.raises(AssertionError, match="list_rules"):
        check_no_stale(found, {**baseline, ("a.py", "old", "list_rules"): 3})
    with pytest.raises(AssertionError, match="swap_func"):
        swapped = {k: v for k, v in baseline.items() if k != ("a.py", "old", "get_rule")}
        swapped[("a.py", "old", "swap_func")] = 1
        check_subset_of_baseline(swapped, baseline)
    check_no_new(found, baseline)
    check_no_stale(found, baseline)
    check_subset_of_baseline(baseline, baseline)


def test_allowlist_only_shrinks_from_baseline():
    # 2026-12-09 基線 46 個路由、63 種呼叫、67 處呼叫點；只能從基線子集往下縮減，不可替換或加次數。
    check_subset_of_baseline(ALLOWED, BASELINE_2026_12_09)
    assert len({(f, fn) for f, fn, _ in ALLOWED}) <= 46
    assert len(ALLOWED) <= 63
    assert sum(ALLOWED.values()) <= 67


def _scan_source(tmp_path: Path, router_src: str) -> Counter[tuple[str, str, str]]:
    routers = tmp_path / "routers"
    routers.mkdir()
    (routers / "demo.py").write_text(router_src, encoding="utf-8")
    db = tmp_path / "database.py"
    db.write_text("def get_item_by_id(i):\n    pass\n\ndef list_rules():\n    pass\n", encoding="utf-8")
    return scan_violations(routers, db)


def test_scanner_catches_each_import_style_and_repeat_counts(tmp_path):
    src = """
from fastapi import APIRouter
from app.database import get_item_by_id
from app.database import list_rules as lr
import app.database as dbm
import app.database
from app import database

router = APIRouter()

@router.get("/a")
async def direct(i: int):
    get_item_by_id(i)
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

@router.get("/f")
async def dotted_module():
    return app.database.list_rules()
"""
    found = _scan_source(tmp_path, src)
    assert found == Counter(
        {
            ("demo.py", "direct", "get_item_by_id"): 2,
            ("demo.py", "aliased", "list_rules"): 1,
            ("demo.py", "module_alias", "list_rules"): 1,
            ("demo.py", "module_from_app", "get_item_by_id"): 1,
            ("demo.py", "local_import", "list_rules"): 1,
            ("demo.py", "dotted_module", "list_rules"): 1,
        }
    )


def test_scanner_catches_eager_nested_expressions(tmp_path):
    """巢狀 def／lambda 的預設引數、裝飾器與巢狀 class 本體在路由執行當下即同步求值。"""
    src = """
from fastapi import APIRouter
from app.database import get_item_by_id, list_rules

router = APIRouter()

def _passthrough(_val):
    return lambda fn: fn

@router.get("/default-arg")
async def nested_default():
    def helper(rows=list_rules()):
        return rows
    return helper

@router.get("/kw-default")
async def nested_kw_default():
    def helper(*, row=get_item_by_id(1)):
        return row
    return helper

@router.get("/lambda-default")
async def nested_lambda_default():
    return lambda rows=list_rules(): rows

@router.get("/decorator")
async def nested_decorator():
    @_passthrough(list_rules())
    def helper():
        return 1
    return helper

@router.get("/class-body")
async def nested_class_body():
    class Box:
        rows = list_rules()
        def deferred(self):
            return get_item_by_id(1)
    return Box.rows

@router.get("/return-annotation")
async def nested_return_annotation():
    def helper() -> type(list_rules()):
        return []
    return helper()

@router.get("/arg-annotation")
async def nested_arg_annotation():
    def helper(x: type(get_item_by_id(1))):
        return x
    return helper
"""
    found = _scan_source(tmp_path, src)
    assert found == Counter(
        {
            ("demo.py", "nested_default", "list_rules"): 1,
            ("demo.py", "nested_kw_default", "get_item_by_id"): 1,
            ("demo.py", "nested_lambda_default", "list_rules"): 1,
            ("demo.py", "nested_decorator", "list_rules"): 1,
            ("demo.py", "nested_class_body", "list_rules"): 1,
            ("demo.py", "nested_return_annotation", "list_rules"): 1,
            ("demo.py", "nested_arg_annotation", "get_item_by_id"): 1,
        }
    )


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

@router.get("/e")
async def nested_generic():
    def work[T: get_item_by_id(1)](x: T) -> T:
        return x
    return work

async def not_a_route(i: int):
    return get_item_by_id(i)
"""
    assert _scan_source(tmp_path, src) == Counter()


def test_scanner_skips_deferred_future_annotations(tmp_path):
    """啟用 `from __future__ import annotations` 時，註標改為延遲求值字串，不應誤報。"""
    src = """
from __future__ import annotations
from fastapi import APIRouter
from app.database import get_item_by_id, list_rules

router = APIRouter()

@router.get("/future-ann")
async def future_ann():
    def helper(x: type(get_item_by_id(1))) -> type(list_rules()):
        return x
    return helper
"""
    assert _scan_source(tmp_path, src) == Counter()
