"""共享的 Pydantic 请求模型（/solve 与抽查 API 复用）。"""

from __future__ import annotations

from typing import Annotated, Any, Optional

from pydantic import BaseModel, Field, field_validator


class Door(BaseModel):
    name: str = Field(..., description="门的名称/编号")
    connects: Annotated[list[str], Field(min_length=2, max_length=2)] = Field(
        ..., description="门连接的两处位置，展厅名或室外 OUT"
    )


class SwipeRecord(BaseModel):
    id: Optional[Any] = Field(
        default=None, description="原记录号；缺省时按输入次序用 1..n，保存后固定"
    )
    door: str
    from_: str = Field(..., alias="from", description="出发点（展厅名或 OUT）")
    to: str = Field(..., description="到达点（展厅名或 OUT）")

    model_config = {"populate_by_name": True, "extra": "ignore"}


class Headcount(BaseModel):
    after_record: int = Field(
        ..., ge=0, description="在第几笔刷卡之后清点（0 表示开门前的初始清点）"
    )
    hall: str
    count: int = Field(..., ge=0, description="清点到的人数")


class SolveRequest(BaseModel):
    halls: Annotated[list[str], Field(min_length=1, max_length=3)]
    initial: dict[str, int] = Field(
        default_factory=dict, description="各厅起始人数，缺省为 0"
    )
    doors: list[Door]
    records: Annotated[list[SwipeRecord], Field(max_length=40)]
    headcounts: list[Headcount] = Field(default_factory=list)

    model_config = {"extra": "ignore"}

    @field_validator("halls")
    @classmethod
    def _unique_halls(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("展厅名称不可重复")
        if "OUT" in v:
            raise ValueError("OUT 为保留名称，不能用作展厅名")
        return v
