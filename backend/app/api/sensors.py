"""GET {prefix}/sensors - the sensors of the tenant, each with its latest measurements."""

import asyncio
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..auth import identity
from ..compose import sensors as compose
from ..forward import from_request
from ..schemas import SensorsSources, SensorsV1
from ..sources import orion

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/sensors", response_model=SensorsV1)
async def get_sensors(request: Request, ctx=identity):
    client = request.app.orion(ctx)
    rid = from_request(request, ctx).request_id
    devices, measurements = await asyncio.gather(
        orion.devices(client, rid), orion.device_measurements(client, rid))
    if devices.status not in ("ok", "empty"):
        # An empty list would replace the good copy the app keeps.
        return JSONResponse(status_code=503, content={"error": "sensors_unavailable"})
    out = compose.build(devices.data or [], measurements.data or [])
    logger.info("sensors tenant=%s n=%d measurements=%s", ctx.tenant_id, len(out), measurements.status)
    return SensorsV1(generatedAt=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     sources=SensorsSources(devices=devices.status, measurements=measurements.status),
                     sensors=out)
