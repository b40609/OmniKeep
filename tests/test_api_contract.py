"""The web app and the server agree on the API.

Every address the web app asks for is served with that method. Every /api route either has a
caller in the web app or is listed here with who calls it instead, so a route nobody calls is found
by this test, not by a reader of the code. And the answers the first screen is drawn from carry
every field the web app's own types declare.
"""
import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app import database
from app.config import settings
from app.main import app

API_TS = Path(__file__).resolve().parents[1] / "frontend" / "src" / "lib" / "api.ts"

_METHOD = re.compile(r"""method:\s*['"]([A-Z]+)['"]""")
_ONE_OF_TWO = re.compile(r"""[^?]+\?\s*'([\w-]+)'\s*:\s*'([\w-]+)'""")


def _address(source: str, start: int) -> tuple[list[str], int]:
    """The paths an address written at `start` (just past its opening quote) can stand for, and where
    it ends. `*` stands for a `${…}` that fills a whole segment; one that picks between two names
    gives both paths; one glued to a segment is a query string and is left out."""
    quote = source[start - 1]
    if quote != "`":
        end = source.index(quote, start)
        return [source[start:end]], end
    paths, at = [""], start
    while source[at] != "`":
        if source.startswith("${", at):
            depth, end = 1, at + 2
            while depth:
                depth += {"{": 1, "}": -1}.get(source[end], 0)
                end += 1
            names = _ONE_OF_TWO.fullmatch(source[at + 2:end - 1])
            if not paths[0].endswith("/"):
                fill = [""]
            elif names:
                fill = list(names.groups())
            else:
                fill = ["*"]
            paths, at = [path + name for path in paths for name in fill], end
        else:
            paths, at = [path + source[at] for path in paths], at + 1
    return paths, at


_CLOSE = {"(": ")", "[": "]", "{": "}"}


def _regex_end(source: str, at: int) -> int | None:
    """Just past the regular expression literal that opens at `at`, if a `/` there opens one."""
    before = source[:at].rstrip()[-1:]
    if source.startswith(("//", "/*"), at) or (before and before not in "(,=:[!&|?{};+-"):
        return None
    end, in_class = at + 1, False
    while in_class or source[end] != "/":
        if source[end] == "\\":
            end += 1
        elif source[end] == "[":
            in_class = True
        elif source[end] == "]":
            in_class = False
        end += 1
    return end + 1


def _next(source: str, at: int) -> int:
    """Past the character at `at`, or past the whole bracket, string, comment or regular expression that opens there."""
    if source[at] in "([{'\"`":
        return _end(source, at)
    if source.startswith("//", at):
        return source.index("\n", at)
    if source.startswith("/*", at):
        return source.index("*/", at) + 2
    if source[at] == "/":
        return _regex_end(source, at) or at + 1
    return at + 1


def _end(source: str, at: int) -> int:
    """Just past the bracket, string or template literal that opens at `at`."""
    opener = source[at]
    if opener in "'\"`":
        end = at + 1
        while source[end] != opener:
            if source[end] == "\\":
                end += 2
            elif opener == "`" and source.startswith("${", end):
                end = _end(source, end + 1)
            else:
                end += 1
        return end + 1
    close, end = _CLOSE[opener], at + 1
    while source[end] != close:
        end = _next(source, end)
    return end + 1


def _arguments(source: str, at: int) -> list[str]:
    """The arguments of the call whose `(` is at `at` (or the entries of the object whose `{` is), as written."""
    close, args, start, end = _end(source, at) - 1, [], at + 1, at + 1
    while end < close:
        if source[end] == ",":
            args.append(source[start:end].strip())
            start = end = end + 1
        else:
            end = _next(source, end)
    args.append(source[start:close].strip())
    return [arg for arg in args if arg]


def _body(source: str, name: str) -> str | None:
    """The source of `function name` in api.ts, which ends where a line starts with "}"."""
    found = re.search(rf"^(?:export )?(?:async )?function {name}\b", source, flags=re.MULTILINE)
    return source[found.start():source.index("\n}", found.start()) + 2] if found else None


def _paths(source: str, address: str) -> list[str] | None:
    """The paths the first argument of a request can stand for, or None when this test cannot tell."""
    if address[:1] in "'\"`" and address[1:].startswith("/api/"):
        paths, end = _address(address, 1)
        return paths if end == len(address) - 1 else None  # a literal and nothing added to it
    helper = re.fullmatch(r"(\w+)\(.*\)", address, flags=re.DOTALL)
    body = _body(source, helper.group(1)) if helper else None
    if body is None:
        return None
    paths = [path for found in re.finditer(r"""['"`](?=/api/)""", body) for path in _address(body, found.end())[0]]
    return paths or None


def _method(options: str | None) -> str | None:
    """GET when a request has no options; the method written in them; None when they are not written out."""
    if options is None or options == "undefined":
        return "GET"
    if not options.startswith("{"):
        return None
    method = "GET"
    for entry in _arguments(options, 0):
        if entry.startswith("..."):
            return None
        if re.match(r"method\b", entry):
            written = re.fullmatch(r"""method\s*:\s*['"]([A-Z]+)['"]""", entry)
            if not written:
                return None
            method = written.group(1)
    return method


def web_app_calls(source: str) -> set[tuple[str, str]]:
    """(method, path) for every request written in api.ts: each call of `request` or `fetch`.

    A call whose address or method this test cannot read fails it, so that no request goes unseen:
    write the address as a literal (or return one from a function in api.ts) and the method in
    the options of the call itself."""
    defined = re.search(r"^async function request\b", source, flags=re.MULTILINE)
    own = range(defined.start(), source.index("\n}", defined.start())) if defined else range(0)
    calls, unread = set(), []
    for found in re.finditer(r"(?<![\w.$])(?:request|fetch)\s*(?=[<(])", source):
        if found.start() in own:
            continue  # request itself, and the fetch it makes for every call above
        at = found.end()
        if source[at] == "<":  # the type of the answer
            depth = 0
            while depth or at == found.end():
                if source[at] in "{(['\"`":
                    at = _end(source, at)
                elif source.startswith("=>", at):
                    at += 2
                else:
                    depth += {"<": 1, ">": -1}.get(source[at], 0)
                    at += 1
            while source[at].isspace():
                at += 1
        args = _arguments(source, at)
        paths = _paths(source, args[0]) if args else None
        method = _method(args[1] if len(args) > 1 else None)
        if paths is None or method is None:
            unread.append(" ".join(source[found.start():_end(source, at)].split())[:120])
            continue
        calls.update((method, path.split("?")[0].rstrip("/")) for path in paths)
    assert unread == [], f"requests in api.ts whose address or method this test cannot read: {unread}"
    return calls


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
"""
    assert web_app_calls(source) == {
        ("GET", "/api/items/*"), ("POST", "/api/items/archive"), ("POST", "/api/items/unarchive"), ("GET", "/api/items"),
        ("DELETE", "/api/rules/*"), ("GET", "/api/items/stats"), ("PUT", "/api/items")}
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
])
def test_a_request_whose_address_or_method_cannot_be_read_is_not_passed_over(call):
    with pytest.raises(AssertionError, match="cannot read"):
        web_app_calls(f"export function g(id: number, archived: boolean) {{\n  {call}\n}}\n")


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
