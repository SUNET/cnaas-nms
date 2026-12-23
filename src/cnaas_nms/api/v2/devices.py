from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cnaas_nms.api.v2.auth import require_login
from cnaas_nms.api.v2.schemas.devices import (
    DeviceSchedulingError,
    FactsUpdateRequest,
    FactsUpdateResponse,
    ScheduledDeviceJob,
)
from cnaas_nms.db.device import Device, DeviceState
from cnaas_nms.db.session import async_sqla_session
from cnaas_nms.scheduler.client import schedule_job_async

router = APIRouter(prefix="/devices", tags=["devices"])


@router.post("/facts", status_code=status.HTTP_202_ACCEPTED)
async def update_device_facts(
    body: FactsUpdateRequest,
    db: Annotated[AsyncSession, Depends(async_sqla_session)],
    identity: Annotated[str | None, Depends(require_login)],
) -> FactsUpdateResponse:
    if identity is None:
        raise HTTPException(status_code=403, detail="An authenticated identity is required to schedule jobs")
    device_ids = list(dict.fromkeys(body.device_ids))
    result = await db.execute(select(Device.id, Device.hostname, Device.state).where(Device.id.in_(device_ids)))
    devices = {row.id: row for row in result}
    eligible = []
    errors: list[DeviceSchedulingError] = []
    for device_id in device_ids:
        device = devices.get(device_id)
        if device is None:
            errors.append(DeviceSchedulingError(device_id=device_id, detail="Device not found"))
        elif device.state not in (DeviceState.MANAGED, DeviceState.UNMANAGED):
            errors.append(
                DeviceSchedulingError(device_id=device_id, detail=f"Device is in invalid state {device.state.name}")
            )
        else:
            eligible.append(device)
    if not eligible:
        raise HTTPException(
            status_code=400,
            detail={"message": "No eligible devices", "errors": [error.model_dump() for error in errors]},
        )
    jobs = []
    for device in eligible:
        job_id = await schedule_job_async(
            db,
            "cnaas_nms.devicehandler.update:update_facts",
            when=1,
            scheduled_by=identity,
            kwargs={"hostname": device.hostname},
        )
        jobs.append(ScheduledDeviceJob(device_id=device.id, job_id=job_id))
    await db.commit()
    return FactsUpdateResponse(jobs=jobs, errors=errors)
