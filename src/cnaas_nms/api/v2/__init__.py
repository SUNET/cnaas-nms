from fastapi import APIRouter, Depends

from cnaas_nms.api.v2.auth import require_login
from cnaas_nms.api.v2.devices import router as devices_router
from cnaas_nms.api.v2.groups import router as groups_router
from cnaas_nms.api.v2.jobs import router as jobs_router

router = APIRouter(prefix="/api/v2", dependencies=[Depends(require_login)])

router.include_router(devices_router)
router.include_router(groups_router)
router.include_router(jobs_router)
