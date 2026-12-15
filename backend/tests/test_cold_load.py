"""First load with nothing cached: answered before the app gives up, with what there is."""

import asyncio
import time

import httpx
import pytest

from app.cache import SWRCache
from app.config import Settings
from app.sources import orion
from tests.test_swr_endpoints import ENT, PARCELS_V1, RISK_EMPTY, TIMELINE, URN, WX_EMPTY

APP_TIMEOUT_S = 15.0  # nkz-mobile src/services/mobileApi.ts TIMEOUT_MS


@pytest.fixture
def clock():
    return [10_000.0]


@pytest.fixture
def app(settings_env, clock, monkeypatch):
    from app.main import create_app

    async def timeline(tenant, urn, *a, **k):
        return TIMELINE

    monkeypatch.setattr(orion, "fetch_crop_timeline", timeline)
    app = create_app()
    s = app.state.settings
    for name, ttl, stale in (
        ("swr_today", s.cache_ttl_today_s, s.cache_stale_ttl_today_s),
        ("swr_parcels", s.cache_ttl_parcels_s, s.cache_stale_ttl_parcels_s),
        ("swr_briefing", s.cache_ttl_briefing_s, s.cache_stale_ttl_briefing_s),
        ("swr_partial", s.cache_ttl_partial_s, s.cache_stale_ttl_partial_s),
    ):
        setattr(app.state, name, SWRCache(ttl, stale, clock=lambda: clock[0]))
    return app


@pytest.fixture
async def ac(app):
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c


@pytest.fixture
def upstream(respx_mock):
    """Every source answers; tests then break the ones they need."""
    ok = httpx.Response(200, json={})
    respx_mock.get(url__regex=r"http://(ch|wx|soil|fo)/.*").mock(return_value=ok)
    parcels = respx_mock.get("http://ch/api/crop-health/parcels").mock(
        return_value=httpx.Response(200, json=PARCELS_V1))
    risk = respx_mock.get("http://risk/api/risk/alerts").mock(return_value=httpx.Response(200, json=RISK_EMPTY))
    wx = respx_mock.get("http://wx/api/weather/alerts").mock(return_value=httpx.Response(200, json=WX_EMPTY))
    entity = respx_mock.get(f"{ENT}/{URN}").mock(
        return_value=httpx.Response(200, json={"id": URN, "name": "Norte"}))
    # More specific routes must win over the catch-all.
    catch_all = respx_mock.routes._routes.pop(0)
    respx_mock.routes._routes.append(catch_all)
    return {"parcels": parcels, "risk": risk, "wx": wx, "entity": entity}


def test_the_foreground_budget_leaves_the_app_a_margin(monkeypatch):
    for k in ("REQUEST_BUDGET_S", "SOURCE_TIMEOUT_S", "SOURCE_TIMEOUT_PARCELS_S"):
        monkeypatch.delenv(k, raising=False)
    s = Settings(_env_file=None)
    assert s.request_budget_s <= APP_TIMEOUT_S - 3
    assert max(s.source_timeout_s, s.source_timeout_parcels_s) <= s.request_budget_s


async def test_a_slow_source_does_not_hold_the_briefing(app, ac, upstream, respx_mock, auth_headers):
    cfg = app.state.settings
    cfg.source_timeout_s, cfg.request_budget_s = 0.8, 1.0

    async def slow_entity(request):
        await asyncio.sleep(0.7)
        return httpx.Response(200, json={"id": URN, "name": "Norte"})

    async def hang(request):
        await asyncio.sleep(30)

    upstream["entity"].mock(side_effect=slow_entity)
    upstream["risk"].mock(side_effect=hang)
    t0 = time.monotonic()
    r = await ac.get("/api/mobile/briefing/p1", headers=auth_headers)
    took = time.monotonic() - t0
    # The parcel lookup counts: 0.7 + 0.8 would be 1.5.
    assert took < 1.3
    body = r.json()
    assert r.status_code == 200 and body["parcelName"] == "Norte"
    assert body["sources"]["risk"] == "timeout"
    assert body["sources"]["weather"] == "ok"


@pytest.mark.parametrize("path, swr", [("today", "swr_today"), ("parcels", "swr_parcels"),
                                       ("briefing/p1", "swr_briefing")])
async def test_a_partial_answer_is_completed_once_behind(app, ac, upstream, auth_headers, path, swr):
    gate = asyncio.Event()
    calls = 0

    async def risk(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(500)
        await gate.wait()
        return httpx.Response(200, json=RISK_EMPTY)

    upstream["risk"].mock(side_effect=risk)
    first = (await ac.get(f"/api/mobile/{path}", headers=auth_headers)).json()
    assert first["sources"]["risk"] == "failed"
    # Opened again and again while the refresh runs: same answer, no new fan-out.
    for _ in range(3):
        again = (await ac.get(f"/api/mobile/{path}", headers=auth_headers)).json()
        assert again["sources"]["risk"] == "failed"
        assert again["generatedAt"] == first["generatedAt"]
    await asyncio.sleep(0)
    assert calls == 2
    gate.set()
    await getattr(app.state, swr).wait_inflight()
    full = (await ac.get(f"/api/mobile/{path}", headers=auth_headers)).json()
    assert full["sources"]["risk"] not in ("failed", "timeout")
    assert calls == 2


@pytest.mark.parametrize("path, swr", [("today", "swr_today"), ("parcels", "swr_parcels"),
                                       ("briefing/p1", "swr_briefing")])
async def test_a_source_that_stays_down_does_not_make_every_load_wait(app, ac, upstream, auth_headers, clock,
                                                                      path, swr):
    upstream["risk"].mock(return_value=httpx.Response(500))
    await ac.get(f"/api/mobile/{path}", headers=auth_headers)
    await getattr(app.state, swr).wait_inflight()
    before = upstream["risk"].call_count
    clock[0] += app.state.settings.cache_ttl_partial_s + 1
    gate = asyncio.Event()

    async def hang(request):
        await gate.wait()
        return httpx.Response(500)

    upstream["risk"].mock(side_effect=hang)
    r = await asyncio.wait_for(ac.get(f"/api/mobile/{path}", headers=auth_headers), 2)
    assert r.json()["stale"] is True and r.json()["sources"]["risk"] == "failed"
    gate.set()
    await getattr(app.state, swr).wait_inflight()
    assert upstream["risk"].call_count == before + 1


async def test_a_worse_refresh_does_not_replace_the_partial_answer(app, ac, upstream, auth_headers, clock):
    upstream["risk"].mock(return_value=httpx.Response(500))
    await ac.get("/api/mobile/today", headers=auth_headers)
    await app.state.swr_today.wait_inflight()
    upstream["parcels"].mock(return_value=httpx.Response(500))
    clock[0] += app.state.settings.cache_ttl_partial_s + 1
    await ac.get("/api/mobile/today", headers=auth_headers)
    await app.state.swr_today.wait_inflight()
    body = (await ac.get("/api/mobile/today", headers=auth_headers)).json()
    assert body["sources"]["cropHealth"] == "ok"
    assert body["cards"]


async def test_a_partial_answer_is_shared_in_the_tenant_and_never_outside(app, ac, upstream, auth_headers):
    upstream["risk"].mock(return_value=httpx.Response(500))
    risk = upstream["risk"]

    async def calls_of(**other):
        before = risk.call_count
        await ac.get("/api/mobile/today", headers={**auth_headers, **other})
        await app.state.swr_today.wait_inflight()
        return risk.call_count - before

    assert await calls_of() == 2  # the load and its refresh
    assert await calls_of(**{"X-User-ID": "user-2"}) == 0
    assert await calls_of(**{"X-Tenant-ID": "othercoop"}) == 2


@pytest.mark.parametrize("path, swr", [("today", "swr_today"), ("parcels", "swr_parcels"),
                                       ("briefing/p1", "swr_briefing")])
async def test_a_source_that_comes_back_is_seen(app, ac, upstream, auth_headers, clock, path, swr):
    async def load():
        body = (await ac.get(f"/api/mobile/{path}", headers=auth_headers)).json()
        await getattr(app.state, swr).wait_inflight()
        return body["sources"]["risk"]

    upstream["risk"].mock(return_value=httpx.Response(500))
    assert await load() == "failed"
    upstream["risk"].mock(return_value=httpx.Response(200, json=RISK_EMPTY))
    clock[0] += app.state.settings.cache_ttl_partial_s + 1
    assert await load() == "failed"  # what there was, while it asks again
    assert await load() not in ("failed", "timeout")
    n = upstream["risk"].call_count
    await load()
    assert upstream["risk"].call_count == n  # complete, so cached


@pytest.mark.parametrize("path, swr", [("today", "swr_today"), ("parcels", "swr_parcels"),
                                       ("briefing/p1", "swr_briefing")])
async def test_a_complete_answer_starts_no_refresh(app, ac, upstream, auth_headers, path, swr):
    body = (await ac.get(f"/api/mobile/{path}", headers=auth_headers)).json()
    assert not {"failed", "timeout"} & set(body["sources"].values())
    assert not getattr(app.state, swr)._inflight
    assert upstream["risk"].call_count == 1


async def test_an_unknown_parcel_is_404_and_starts_no_refresh(app, ac, upstream, auth_headers):
    upstream["entity"].mock(return_value=httpx.Response(404))
    r = await ac.get("/api/mobile/briefing/p1", headers=auth_headers)
    assert r.status_code == 404
    assert not app.state.swr_briefing._inflight
    assert upstream["risk"].call_count == 0


async def test_the_crop_source_gets_the_long_deadline_behind(app, ac, upstream, auth_headers, monkeypatch):
    cfg = app.state.settings
    cfg.source_timeout_s = 0.1

    async def slow_timeline(tenant, urn, *a, **k):
        await asyncio.sleep(0.4)
        return TIMELINE

    monkeypatch.setattr(orion, "fetch_crop_timeline", slow_timeline)
    first = (await ac.get("/api/mobile/briefing/p1", headers=auth_headers)).json()
    assert first["sources"]["cropHealth"] == "timeout"
    await app.state.swr_briefing.wait_inflight()
    full = (await ac.get("/api/mobile/briefing/p1", headers=auth_headers)).json()
    assert full["sources"]["cropHealth"] == "ok"
