from typing import Annotated

from pydantic import BaseModel, Field


class FactsUpdateRequest(BaseModel):
    device_ids: list[Annotated[int, Field(gt=0, le=2147483647, strict=True)]] = Field(min_length=1)


class ScheduledDeviceJob(BaseModel):
    device_id: int
    job_id: int


class DeviceSchedulingError(BaseModel):
    device_id: int
    detail: str


class FactsUpdateResponse(BaseModel):
    jobs: list[ScheduledDeviceJob]
    errors: list[DeviceSchedulingError]
