"""The web app and the server agree on the API.

Every address the web app asks for is served with that method. Every /api route either has a
caller in the web app or is listed here with who calls it instead, so a route nobody calls is found
by this test, not by a reader of the code. And the answers the first screen is drawn from carry
every field the web app's own types declare.

api.ts is read with the TypeScript parser (tests/read_api_calls.mjs, run by node with the
frontend's own typescript), so comments, strings and regular expressions are never taken for
requests.
"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app import database
from app.config import settings
from app.main import app

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
API_TS = FRONTEND / "src" / "lib" / "api.ts"
READER = Path(__file__).with_name("read_api_calls.mjs")


def web_app_calls(source: str) -> set[tuple[str, str]]:
    """(method, path) for every request written in `source` (api.ts): each call of `request` or `fetch`.

    A call whose address or method cannot be read fails this, so that no request goes unseen:
    write the address as a literal (or return one from a function in api.ts) and the method in the
    options of the call itself."""
    node = shutil.which("node")
    run = node and subprocess.run([node, str(READER), str(FRONTEND)], input=source, capture_output=True,
                                  text=True, encoding="utf-8", check=False)
    if not run or run.returncode == 3:  # no node, or no typescript for it
        reason = run.stderr.strip() if run else "node is not installed"
        if os.environ.get("CI"):
            pytest.fail(f"CI installs node and frontend/node_modules before the backend tests: {reason}")
        pytest.skip(f"reading api.ts needs node and the frontend's typescript: {reason}")
    assert run.returncode == 0, run.stderr
    found = json.loads(run.stdout)
    assert found["unread"] == [], f"requests in api.ts whose address or method this test cannot read: {found['unread']}"
    return {(call["method"], path.split("?")[0].rstrip("/")) for call in found["calls"] for path in call["paths"]}


def server_routes() -> set[tuple[str, str]]:
    """(method, path) for every /api route, as the app's own description of itself lists them."""
    return {(method.upper(), path) for path, methods in app.openapi()["paths"].items() if path.startswith("/api/")
            for method in methods if method in {"get", "post", "put", "patch", "delete"}}


def _matches(call_path: str, route_path: str) -> bool:
    """Name for name; only a `${…}` stands for a `{parameter}`, so a misspelt name is not taken for an id."""
    ours, theirs = call_path.split("/"), route_path.rstrip("/").split("/")
    return len(ours) == len(theirs) and all(
        (a == "*") if b.startswith("{") and b.endswith("}") else a == b for a, b in zip(ours, theirs, strict=True))


def _called(route: tuple[str, str], calls: set[tuple[str, str]]) -> bool:
    return any(method == route[0] and _matches(path, route[1]) for method, path in calls)


# Routes the web app does not call, and who does.
CALLED_FROM_ELSEWHERE = {
    ("POST", "/api/setup/preview"): "the setup tools: app/mcp_server.py, scripts/setup_cli.py",
    ("POST", "/api/setup/apply"): "the setup tools: app/mcp_server.py, scripts/setup_cli.py",
    ("POST", "/api/setup/run-radar"): "the setup tools: app/mcp_server.py, scripts/setup_cli.py",
    ("POST", "/api/setup/import-opml"): "app/setup_flow.py, for a service running in another process",
    ("PUT", "/api/items/{item_id}/diagram"): "an agent handing a drawn diagram back: app/deep_diagram.py",
    ("POST", "/api/line/webhook"): "LINE's servers",
}

# Routes with no caller in this repository on 2026-12-09 other than their own tests. Listed so that
# the list can only shrink: a new route needs a caller, and one of these is either given a caller,
# moved up with who calls it, or removed. Nothing here says they are safe to delete; an agent or a
# script outside the repository may call them.
NO_CALLER_FOUND = {
    ("GET", "/api/ai/slots"),
    ("GET", "/api/brain/wiki/lint"),
    ("GET", "/api/brain/wiki/topics"),
    ("POST", "/api/brain/wiki/compile"),
    ("GET", "/api/items/{item_id}/graph"),
    ("POST", "/api/items/{item_id}/dismiss"),
    ("POST", "/api/items/{item_id}/internalize"),
    ("GET", "/api/local-ai/diagnostics/export"),
    ("GET", "/api/local-ai/status"),
    ("POST", "/api/local-ai/intent"),
    ("POST", "/api/local-ai/overrides"),
    ("POST", "/api/local-ai/rediscover"),
    ("GET", "/api/radar/metrics"),
    ("POST", "/api/radar/digest/generate"),
    ("GET", "/api/rules/{rule_id}"),
    ("GET", "/api/setup/provider-options"),
    ("GET", "/api/setup/scan"),
    ("POST", "/api/setup/check-sources"),
    ("POST", "/api/setup/peek"),
    ("GET", "/api/watch/presets"),
}


def test_reading_api_ts_finds_the_method_and_the_path_of_each_request():
    source = """
async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, { ...init })
  return res.json()
}
export function a(id: number) {
  return request<Item>(`/api/items/${id}?related=false`)
}
export function b(archived: boolean, target: object) {
  return request<{ ok: boolean; at: Record<string, number> }>(`/api/items/${archived ? 'archive' : 'unarchive'}`, { method: 'POST', body: JSON.stringify(target) })
}
function query(qs: string): string {
  return `/api/items${qs ? `?${qs}` : ''}`
}
export function c(qs: string) {
  return request<Item[]>(query(qs))
}
export function d(id: number) {
  return request(
    `/api/rules/${encodeURIComponent(String(id))}`,
    {
      headers: { 'X-Note': 'method: GET' },
      method: 'DELETE',
    },
  )
}
export async function e() {
  const res = await fetch('/api/items/stats', { headers: { Authorization: 'Bearer x' } })
  return res.json()
}
export function f() {
  return request(query(''), { method: 'PUT' })
}
/** request() and fetch() in a comment, or a string, are not requests: 'fetch() failed' */
export function h(n: number) {
  // return request('/api/never-asked')
  const said = 'request("/api/never-asked")'
  const half = n++ / 2
  return request<
    // the server's count, >= 0
    Stats
  >('/api/categories', {
    /* how */ 'method': 'PATCH', // written with quotes
  })
}
export function k(header: string) {
  return /filename="([^;]+)/.exec(header)
}
"""
    assert web_app_calls(source) == {
        ("GET", "/api/items/*"), ("POST", "/api/items/archive"), ("POST", "/api/items/unarchive"), ("GET", "/api/items"),
        ("DELETE", "/api/rules/*"), ("GET", "/api/items/stats"), ("PUT", "/api/items"), ("PATCH", "/api/categories")}
    assert _matches("/api/items/*", "/api/items/{item_id}") and _matches("/api/items/stats", "/api/items/stats")
    assert not _matches("/api/items/*", "/api/items") and not _matches("/api/items/*", "/api/items/{item_id}/cover")
    assert not _matches("/api/items/statz", "/api/items/{item_id}")  # a misspelt name is not an id
    assert not _matches("/api/items/*", "/api/items/stats") and not _matches("/api/item/*", "/api/items/{item_id}")


@pytest.mark.parametrize("call", [
    "const base = '/api'\n  return request(`${base}/items/stats`)",
    "return request('/api/items/' + id)",
    "return fetch(where)",
    "const init = { method: 'PUT' }\n  return request('/api/items/stats', init)",
    "return request(`/api/items/${id}`, { ...init })",
    "return request(`/api/items/${id}`, { method: archived ? 'POST' : 'DELETE' })",
    "return request(`/api/items/${id}`, { [key]: 'POST' })",
    "return request(path(id) + encodeURIComponent(String(id)))",
    "return request(path(id).replace('items', 'rules'))",
    "return request(joined(id))",
])
def test_a_request_whose_address_or_method_cannot_be_read_is_not_passed_over(call):
    helpers = "function path(id: number) {\n  return `/api/items/${id}`\n}\nfunction joined(id: number) {\n  return '/api/items/' + id\n}\n"
    with pytest.raises(AssertionError, match="cannot read"):
        web_app_calls(f"{helpers}export function g(id: number, archived: boolean, key: string) {{\n  {call}\n}}\n")


def test_every_address_the_web_app_asks_for_is_served():
    calls, routes = web_app_calls(API_TS.read_text(encoding="utf-8")), server_routes()
    assert len(calls) > 80 and len(routes) > 100  # both were read, not an empty file or an app without routers
    unserved = sorted(call for call in calls if not any(call[0] == method and _matches(call[1], path) for method, path in routes))
    assert unserved == []


def test_every_route_is_called_by_the_web_app_or_listed_with_who_calls_it():
    calls, routes = web_app_calls(API_TS.read_text(encoding="utf-8")), server_routes()
    listed = set(CALLED_FROM_ELSEWHERE) | NO_CALLER_FOUND
    assert sorted(route for route in routes if not _called(route, calls) and route not in listed) == []  # a new route without a caller
    assert sorted(listed - routes) == []  # a listed route is gone: take it off the list
    assert sorted(route for route in listed if _called(route, calls)) == []  # the web app calls it now: take it off the list
    assert set(CALLED_FROM_ELSEWHERE) & NO_CALLER_FOUND == set()


def test_the_routes_listed_as_called_from_elsewhere_are_still_named_where_the_list_says():
    """The list above is only as good as its reasons: each file it names still holds the path."""
    root = API_TS.parents[3]
    for (_method, path), who in CALLED_FROM_ELSEWHERE.items():
        named = re.compile(re.sub(r"\\\{\w+\\\}", r"\\{\\w+\\}", re.escape(path)) + r"(?![\w/-])")  # any name for the id, and no longer path
        for file in re.findall(r"(?:app|scripts)/\w+\.py", who):
            assert named.search((root / file).read_text(encoding="utf-8")), f"{file} no longer names {path}"


# ── what the first screen is drawn from ──────────────────────────

def declared(interface: str) -> tuple[set[str], set[str]]:
    """(always there, may be missing): the fields of an interface in api.ts."""
    source = API_TS.read_text(encoding="utf-8")
    body = source.split(f"export interface {interface} {{\n", 1)[1].split("\n}", 1)[0]
    fields = re.findall(r"^  (\w+)(\??):", body, flags=re.MULTILINE)
    return {name for name, optional in fields if not optional}, {name for name, optional in fields if optional}


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Authorization": f"Bearer {settings.API_KEY}"})


# What an item in a list leaves out: the long texts (asked for with include_body) and what only
# the answer for one item carries.
ONLY_ON_ONE_ITEM = {"latest_evaluation", "citations", "sub_entities", "related_items", "graph"}
THE_LONG_TEXTS = {"deep_analysis", "content_raw"}


async def test_the_answers_the_first_screen_is_drawn_from_carry_every_field_the_web_app_declares():
    first = database.save_item({"url": "https://example.com/a", "title_l1": "a", "tech_tags": ["sqlite"], "is_starred": 1})
    database.save_item({"url": "https://example.com/b", "title_l1": "b", "tech_tags": ["sqlite"]})
    async with _client() as client:
        wall = (await client.get("/api/items?limit=60&include_body=false")).json()
        with_texts = (await client.get("/api/items?limit=60")).json()
        one = (await client.get(f"/api/items/{first}")).json()
        stats = (await client.get("/api/items/stats")).json()
        categories = (await client.get("/api/categories")).json()
        status = (await client.get("/api/settings/status")).json()

    always, sometimes = declared("Item")
    assert {"id", "title_l1", "url", "created_at"} <= always and "cover_image" in sometimes  # the interface was read
    assert len(wall) == 2
    for card in wall:
        assert (always | sometimes) - set(card) == ONLY_ON_ONE_ITEM | THE_LONG_TEXTS
    for card in with_texts:
        assert (always | sometimes) - set(card) == ONLY_ON_ONE_ITEM
    assert (always | sometimes) - set(one) == set()
    assert set(one["graph"]) == declared("KnowledgeGraph")[0] == {"nodes", "edges"}

    assert set(stats) == declared("Stats")[0] == {"inbox", "starred", "archived", "radar", "total"}
    always, sometimes = declared("Category")
    assert categories and all(always <= set(category) and sometimes <= set(category) for category in categories)
    always, _sometimes = declared("ServiceStatus")
    assert always <= set(status) and isinstance(status["services"], dict) and status["needs_setup"] in (True, False)


@pytest.mark.parametrize("path", ["/api/items?limit=1", "/api/items/stats", "/api/categories", "/api/settings/status",
                                  "/api/items/no-such-item"])
async def test_the_first_screen_requests_are_refused_without_the_key(path):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        refused = await client.get(path)
    assert refused.status_code == 401 and set(refused.json()) == {"error"}
