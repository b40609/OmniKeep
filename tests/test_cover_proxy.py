"""Item covers come through this server: one fetch per cover, never an error status, no SSRF."""
import asyncio
import inspect

import httpx
import pytest
from fastapi.testclient import TestClient

from app import cover_proxy
from app.config import settings
from app.database import save_item
from app.main import app
from app.network import public_http_client

HEADERS = {"Authorization": f"Bearer {settings.API_KEY}"}
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 200
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200


@pytest.fixture
def upstream(monkeypatch, isolated_runtime):
    """Answers the server's cover fetches from `routes` (url -> handler) and records each one.

    The client is the real public-only client of app/network.py with only its transport
    swapped, so the redirect and address checks of its request hook still run.
    """
    seen: list[str] = []
    routes: dict = {}

    async def handle(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        answer = routes.get(str(request.url))
        if answer is None:
            return httpx.Response(404)
        return await answer(request) if inspect.iscoroutinefunction(answer) else answer(request)

    def client(**kwargs):
        built = public_http_client(**kwargs)
        built._transport = httpx.MockTransport(handle)
        return built

    monkeypatch.setattr(cover_proxy, "public_http_client", client)
    cover_proxy._host_cooldown.clear()
    yield routes, seen
    cover_proxy._host_cooldown.clear()


def _item(cover: str, n: int = 0) -> str:
    return save_item({"url": f"https://example.com/page-{n}", "title_l1": "t", "summary_l1": "s",
                      "cover_image": cover})


def test_sniffing_keeps_raster_images_only():
    assert cover_proxy.sniff_image(JPEG) == "image/jpeg"
    assert cover_proxy.sniff_image(PNG) == "image/png"
    assert cover_proxy.sniff_image(b"GIF89a" + b"\x00" * 10) == "image/gif"
    assert cover_proxy.sniff_image(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert cover_proxy.sniff_image(b"\x00\x00\x00\x1cftypavif" + b"\x00" * 8) == "image/avif"
    for other in (b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>",
                  b"<!DOCTYPE html><html>", b"", b"\x00\x00\x01\x00"):
        assert cover_proxy.sniff_image(other) is None


@pytest.mark.parametrize("address", [
    "", None, "   ", "data:image/png;base64,AAAA", "file:///C:/Windows/win.ini", "ftp://example.com/a.jpg",
    "http://127.0.0.1/a.jpg", "http://localhost/a.jpg", "http://10.0.0.5/a.jpg", "http://192.168.1.1/a.jpg",
    "http://169.254.169.254/latest/meta-data", "http://[::1]/a.jpg", "http://example.com:8080/a.jpg",
    "http://user:pass@example.com/a.jpg", "https://example.com/" + "a" * 2100,
])
def test_only_public_web_addresses_are_ever_fetched(address):
    assert cover_proxy.cover_address(address) == ""


def test_a_cover_is_fetched_once_then_served_from_disk(upstream):
    routes, seen = upstream
    cover = "http://i1.hdslb.com/bfs/archive/abc.jpg"
    routes[cover] = lambda request: httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
    item_id = _item(cover)
    with TestClient(app) as client:
        assert client.get(f"/api/items/{item_id}/cover").status_code == 401
        first = client.get(f"/api/items/{item_id}/cover", headers=HEADERS)
        second = client.get(f"/api/items/{item_id}/cover", headers=HEADERS)
    for res in (first, second):
        assert res.status_code == 200 and res.content == JPEG
        assert res.headers["content-type"] == "image/jpeg"
        assert res.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in res.headers["content-security-policy"]
    assert seen == [cover]


def test_the_server_sends_no_referer_so_hotlink_checks_pass(upstream):
    routes, seen = upstream
    cover = "https://i0.hdslb.com/bfs/archive/x.jpg"
    sent = {}

    def answer(request):
        sent.update(request.headers)
        return httpx.Response(403) if "referer" in request.headers else httpx.Response(200, content=JPEG)

    routes[cover] = answer
    item_id = _item(cover)
    with TestClient(app) as client:
        res = client.get(f"/api/items/{item_id}/cover", headers=HEADERS)
    assert res.status_code == 200
    assert "referer" not in sent and sent["user-agent"].startswith("Mozilla/5.0")


@pytest.mark.parametrize("status", [403, 404, 410])
def test_a_refused_cover_is_204_and_not_asked_for_again(upstream, status):
    routes, seen = upstream
    cover = "https://img.example.com/gone.jpg"
    routes[cover] = lambda request: httpx.Response(status)
    item_id = _item(cover)
    with TestClient(app) as client:
        first = client.get(f"/api/items/{item_id}/cover", headers=HEADERS)
        second = client.get(f"/api/items/{item_id}/cover", headers=HEADERS)
    for res in (first, second):
        assert res.status_code == 204 and res.content == b""
        assert "retry-after" not in res.headers
    assert seen == [cover]


def test_a_rate_limited_host_is_left_alone_and_the_browser_told_when_to_ask(upstream):
    routes, seen = upstream
    first_card = "https://opengraph.githubassets.com/1/owner/one"
    second_card = "https://opengraph.githubassets.com/2/owner/two"
    routes[first_card] = lambda request: httpx.Response(429, headers={"retry-after": "30"})
    routes[second_card] = lambda request: httpx.Response(200, content=PNG)
    one, two = _item(first_card, 1), _item(second_card, 2)
    with TestClient(app) as client:
        limited = client.get(f"/api/items/{one}/cover", headers=HEADERS)
        cooling = client.get(f"/api/items/{two}/cover", headers=HEADERS)
    assert limited.status_code == 204 and limited.headers["retry-after"] == "30"
    assert cooling.status_code == 204 and 1 <= int(cooling.headers["retry-after"]) <= 30
    assert seen == [first_card]  # the second card waited out the host's cool-down


@pytest.mark.parametrize("body,headers", [
    (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", {"content-type": "image/svg+xml"}),
    (b"<!DOCTYPE html><title>login</title>", {"content-type": "text/html"}),
    (JPEG, {"content-length": str(cover_proxy.MAX_BYTES + 1)}),
])
def test_anything_but_a_reasonably_sized_raster_image_is_204(upstream, body, headers):
    routes, seen = upstream
    cover = "https://img.example.com/odd"
    routes[cover] = lambda request: httpx.Response(200, content=body, headers=headers)
    item_id = _item(cover)
    with TestClient(app) as client:
        res = client.get(f"/api/items/{item_id}/cover", headers=HEADERS)
    assert res.status_code == 204


def test_a_body_larger_than_the_limit_is_not_kept(upstream, monkeypatch):
    routes, seen = upstream
    monkeypatch.setattr(cover_proxy, "MAX_BYTES", 1024)
    cover = "https://img.example.com/huge.jpg"
    routes[cover] = lambda request: httpx.Response(200, content=JPEG + b"\x00" * 4096)
    item_id = _item(cover)
    with TestClient(app) as client:
        assert client.get(f"/api/items/{item_id}/cover", headers=HEADERS).status_code == 204
    assert not list(cover_proxy.cache_dir().glob("*.img"))


def test_a_redirect_to_a_private_address_is_not_followed(upstream):
    routes, seen = upstream
    cover = "https://img.example.com/redirect.jpg"
    routes[cover] = lambda request: httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data"})
    item_id = _item(cover)
    with TestClient(app) as client:
        res = client.get(f"/api/items/{item_id}/cover", headers=HEADERS)
    assert res.status_code == 204
    assert seen == [cover]


def test_a_private_saved_cover_or_unknown_item_never_reaches_the_network(upstream):
    routes, seen = upstream
    private = _item("http://192.168.1.10/admin.png")
    with TestClient(app) as client:
        assert client.get(f"/api/items/{private}/cover", headers=HEADERS).status_code == 204
        assert client.get("/api/items/999999/cover", headers=HEADERS).status_code == 204
    assert seen == []


def test_one_host_gets_at_most_two_fetches_at_once_and_one_cover_one_fetch(upstream):
    routes, seen = upstream
    state = {"now": 0, "peak": 0}

    async def slow(request):
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(0.02)
        state["now"] -= 1
        return httpx.Response(200, content=JPEG)

    covers = [f"https://opengraph.githubassets.com/{n}/o/r" for n in range(6)]
    for cover in covers:
        routes[cover] = slow

    async def run():
        return await asyncio.gather(*(cover_proxy.fetch_cover(c) for c in covers + covers))

    results = asyncio.run(run())
    assert all(result.found for result in results)
    assert state["peak"] <= cover_proxy.MAX_PER_HOST
    assert sorted(seen) == sorted(covers)  # each address fetched once despite two asks


def test_a_cache_folder_that_cannot_be_written_still_serves_the_image(upstream, monkeypatch):
    routes, seen = upstream
    cover = "https://img.example.com/readonly.jpg"
    routes[cover] = lambda request: httpx.Response(200, content=JPEG)

    def refuse(path, data):
        raise PermissionError("read-only")

    monkeypatch.setattr(cover_proxy, "_atomic_write", refuse)
    item_id = _item(cover)
    with TestClient(app) as client:
        res = client.get(f"/api/items/{item_id}/cover", headers=HEADERS)
    assert res.status_code == 200 and res.content == JPEG
