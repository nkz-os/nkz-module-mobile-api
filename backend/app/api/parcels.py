"""GET {prefix}/parcels - parcel list with one overall light per parcel."""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Request

from ..auth import identity
from ..compose import parcels as compose
from ..config import Settings
from ..forward import Identity, from_request
from ..schemas import ParcelsV1
from ..sources import crop_health, risk
from ..sources.base import gather_with_budget
from .serving import missing_sources, serve

logger = logging.getLogger(__name__)
router = APIRouter()


async def _fetch_parcels(
    app,
    settings: Settings,
    ident: Identity,
    *,
    allow_shared: bool = True,
) -> tuple[ParcelsV1, int]:
    http = app.state.http
    tenant = ident.tenant_id
    shared = app.state.cache_parcels.get(tenant, "ch:parcels") if allow_shared else None
    calls = {"risk_alerts": risk.active_alerts(http, settings, ident)}
    if shared is None:
        calls["parcels"] = crop_health.parcels(http, settings, ident)
    res = await gather_with_budget(settings.request_budget_s, **calls)
    if shared is not None:
        res["parcels"] = shared
    elif res["parcels"].status in ("ok", "empty"):
        app.state.cache_parcels.set(tenant, "ch:parcels", res["parcels"])
    out = compose.build(now=datetime.now(timezone.utc), **res)
    logger.info("parcels tenant=%s rows=%d source=%s", tenant, len(out.parcels), out.sources.cropHealth)
    return out, missing_sources(out.sources)


@router.get("/parcels", response_model=ParcelsV1)
async def get_parcels(request: Request, ctx=identity):
    app = request.app
    settings = app.state.settings
    tenant = ctx.tenant_id
    key = "parcels"

    ident = from_request(request, ctx)
    return await serve(
        settings=settings, complete=app.state.swr_parcels, partial=app.state.swr_partial,
        tenant=tenant, key=key, model=ParcelsV1,
        # Only the first load may reuse the list /today has just read.
        fetch=lambda cfg: _fetch_parcels(app, cfg, ident, allow_shared=cfg is settings),
    )
