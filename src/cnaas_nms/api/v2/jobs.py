import logging
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent
from redis.asyncio import Redis
from redis.exceptions import RedisError

from cnaas_nms.app_settings import app_settings
from cnaas_nms.db.session import CONNECT_TIMEOUT
from cnaas_nms.tools.redis_handler import job_log_key

router = APIRouter(prefix="/jobs", tags=["jobs"])
logger = logging.getLogger(__name__)


async def log_redis() -> AsyncIterator[Redis]:
    async with Redis(
        host=app_settings.REDIS_HOSTNAME,
        port=app_settings.REDIS_PORT,
        decode_responses=True,
        socket_connect_timeout=CONNECT_TIMEOUT,
        socket_timeout=20,
    ) as redis:
        try:
            await redis.ping()
        except RedisError as exc:
            logger.exception("Could not connect to Redis job log cache")
            raise HTTPException(status_code=503, detail="Job log cache unavailable") from exc
        yield redis


@router.get(
    "/{job_id}/logs",
    response_class=EventSourceResponse,
)
async def job_logs(
    request: Request,
    job_id: Annotated[int, Path(gt=0)],
    redis: Annotated[Redis, Depends(log_redis)],
    last_event_id: Annotated[str, Header(pattern=r"^[0-9]{1,19}-[0-9]{1,19}$", alias="Last-Event-ID")] = "0-0",
) -> AsyncIterator[ServerSentEvent]:
    cursor = last_event_id
    try:
        while not await request.is_disconnected():
            streams = await redis.xread({job_log_key(job_id): cursor}, count=100, block=15000)
            if not isinstance(streams, list):
                raise TypeError("Expected a list of Redis log streams")
            if not streams:
                yield ServerSentEvent(comment="ping")
            for _, entries in streams:
                for entry_id, fields in entries:
                    cursor = entry_id
                    yield ServerSentEvent(id=entry_id, event="log", data=fields)
    except RedisError:
        logger.exception("Could not read Redis logs for job %s", job_id)
        yield ServerSentEvent(event="error", data={"detail": "Job log cache unavailable"})
