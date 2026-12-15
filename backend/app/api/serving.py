"""How /today, /parcels and /briefing answer: cached, partial or composed now.

Someone is waiting for a first load, so it runs on the short deadlines and answers with the
sources that arrived. What is missing is fetched once behind it, on the long ones. A partial
answer is kept apart and briefly: it never replaces a complete one. What the sources return
depends on the tenant (and the role, which is in the key), never on the user.
"""

from typing import Any, Awaitable, Callable, TypeVar

from pydantic import BaseModel

from ..cache import SWRCache
from ..config import Settings

M = TypeVar("M", bound=BaseModel)
# (settings with the deadlines to use) -> (answer or None when not found, sources missing)
Fetch = Callable[[Settings], Awaitable[tuple[M | None, int]]]


def missing_sources(sources: BaseModel) -> int:
    return sum(v in ("failed", "timeout") for v in sources.model_dump().values())


def _background(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "source_timeout_s": settings.swr_refresh_source_timeout_s,
            "source_timeout_parcels_s": settings.swr_refresh_timeout_parcels_s,
            "request_budget_s": settings.swr_refresh_budget_s,
        }
    )


async def serve(
    *,
    settings: Settings,
    complete: SWRCache,
    partial: SWRCache,
    tenant: str,
    key: str,
    model: type[M],
    fetch: Fetch,
) -> M | None:
    """The answer for (tenant, key), or None when the thing asked for does not exist."""
    async def keep(out: M, missing: int) -> None:
        payload: dict[str, Any] = out.model_dump(by_alias=True)
        if missing == 0:
            await complete.set(tenant, key, payload)
            return
        kept = (await partial.get(tenant, key)).payload
        if kept is None or missing <= kept["missing"]:
            await partial.set(tenant, key, {"missing": missing, "answer": payload})

    async def refresh() -> None:
        out, missing = await fetch(_background(settings))
        if out is not None:
            await keep(out, missing)

    hit = await complete.get(tenant, key)
    payload = hit.payload
    if payload is None:
        hit = await partial.get(tenant, key)
        payload = hit.payload["answer"] if hit.payload else None
    if payload is not None:
        out = model.model_validate(payload)
        if hit.status == "fresh":
            return out
        complete.trigger_refresh(tenant, key, refresh)
        return out.model_copy(update={"stale": True})

    out, missing = await fetch(settings)
    if out is None:
        return None
    await keep(out, missing)
    if missing:
        complete.trigger_refresh(tenant, key, refresh)
    return out
