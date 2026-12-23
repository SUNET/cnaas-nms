from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from cnaas_nms.api.v2.schemas.groups import GroupOne, GroupsList
from cnaas_nms.db.device import Device
from cnaas_nms.db.session import async_sqla_session
from cnaas_nms.db.settings import get_group_settings
from cnaas_nms.db.settings_fields.groups import f_groups
from cnaas_nms.db.settings_fields.shared import GroupName

router = APIRouter(prefix="/groups", tags=["groups"])


@router.get("")
async def list_groups() -> GroupsList:
    groups, _ = get_group_settings()  # type: ignore
    assert groups is not None
    assert isinstance(groups, f_groups)

    group_names = [f.name for f in groups.groups or []]

    return GroupsList(groups=set(group_names))


@router.get("/{group_name}")
async def get_group_(db: Annotated[AsyncSession, Depends(async_sqla_session)], group_name: GroupName) -> GroupOne:
    groups, _ = get_group_settings()  # type: ignore
    group = next((g for g in groups.groups or [] if g.name == group_name), None)
    if group is None:
        raise HTTPException(status_code=404, detail="No such group found")

    devices = group.devices or []
    device_filter = group.device_filter.model_dump(exclude_none=True) if group.device_filter else {}

    # Match either the hostname or the device filter regex patterns
    match_stmt = and_(
        or_(Device.hostname.in_(devices), *[getattr(Device, k).op("~")(v) for k, v in device_filter.items()])
    )

    # Get group members
    result = await db.execute(select(Device.id).where(match_stmt).distinct())

    # Extract the device IDs from the query result into a list of ids
    device_ids = list(result.scalars().all())

    return GroupOne(
        name=group_name,
        group_priority=group.group_priority,
        templates_branch=group.templates_branch,
        device_ids=device_ids,
    )
