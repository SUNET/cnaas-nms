from fastapi import APIRouter, HTTPException

from cnaas_nms.db import settings
from cnaas_nms.db.settings_fields.groups import f_group, f_groups
from cnaas_nms.db.settings_fields.shared import GroupName

router = APIRouter(prefix="/groups", tags=["groups"])


@router.get("")
def list_groups() -> f_groups:
    groups, _ = settings.get_group_settings()
    return groups


@router.get("/{group_name}")
def get_group(group_name: GroupName) -> f_group:
    group = settings.get_group(group_name)
    if group is None:
        raise HTTPException(status_code=404, detail="No such group found")
    return group
