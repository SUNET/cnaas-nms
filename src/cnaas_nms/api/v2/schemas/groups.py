from pydantic import BaseModel, Field


class GroupsList(BaseModel):
    groups: list[str] = Field(min_length=1)


class GroupOne(BaseModel):
    name: str
    group_priority: int
    templates_branch: str
    device_ids: list[int] = Field(min_length=1)
