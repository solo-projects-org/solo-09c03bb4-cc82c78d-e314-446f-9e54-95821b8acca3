"""门禁流水最小剔除 API。

启动：uvicorn app.main:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

from typing import Annotated, Any, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from .solver import ProblemError, solve

app = FastAPI(
    title="展馆门禁流水核对 API",
    version="1.0.0",
    description=(
        "给定各厅起始人数、各门连接位置、按序刷卡记录与人工点数，"
        "计算最少须剔除的刷卡记录，并区分必剔与可选剔除记录。"
    ),
)


# ---------- 请求模型 ----------
class Door(BaseModel):
    name: str = Field(..., description="门的名称/编号")
    connects: Annotated[list[str], Field(min_length=2, max_length=2)] = Field(
        ..., description="门连接的两处位置，展厅名或室外 OUT"
    )


class SwipeRecord(BaseModel):
    id: Optional[Any] = Field(
        default=None, description="原记录号；缺省时按输入次序用 1..n"
    )
    door: str
    from_: str = Field(..., alias="from", description="出发点（展厅名或 OUT）")
    to: str = Field(..., description="到达点（展厅名或 OUT）")

    model_config = {"populate_by_name": True}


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

    @field_validator("halls")
    @classmethod
    def _unique_halls(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("展厅名称不可重复")
        if "OUT" in v:
            raise ValueError("OUT 为保留名称，不能用作展厅名")
        return v


# ---------- 响应模型 ----------
class OptimalPlan(BaseModel):
    kept: list[Any] = Field(..., description="该最优方案保留的原记录号（按原次序）")
    removed: list[Any] = Field(..., description="该最优方案剔除的原记录号（按原次序）")


class FailedHeadcount(BaseModel):
    ordinal: int = Field(..., description="该点数是全部人工点数中的第几次（从 1 起）")
    after_record: int = Field(..., description="在第几笔刷卡之后清点")
    hall: str
    count: int


class SolveResponse(BaseModel):
    feasible: bool = Field(..., description="是否存在满足全部约束的方案")
    total_records: int
    max_kept: Optional[int] = Field(
        None, description="可行时：最多可保留的记录笔数"
    )
    min_removed: Optional[int] = Field(
        None, description="可行时：最少须剔除的记录笔数"
    )
    always_removed: Optional[list[Any]] = Field(
        None, description="所有最优方案都要剔除的原记录号"
    )
    optional_removed: Optional[list[Any]] = Field(
        None, description="仅部分最优方案要剔除的原记录号"
    )
    always_kept: Optional[list[Any]] = Field(
        None, description="所有最优方案都保留的原记录号（辅助信息）"
    )
    example_optimal_plan: Optional[OptimalPlan] = Field(
        None, description="一份可直接核对的具体最优方案"
    )
    failed_headcount: Optional[FailedHeadcount] = Field(
        None, description="不可行时：最早无法对上的边界上，第一条点数"
    )
    failed_headcounts_at_boundary: Optional[list[FailedHeadcount]] = Field(
        None, description="不可行时：该失败边界上全部未能同时对上的点数"
    )
    message: Optional[str] = None


@app.exception_handler(ProblemError)
async def _problem_error_handler(_: Request, exc: ProblemError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/solve", response_model=SolveResponse)
def solve_endpoint(req: SolveRequest) -> dict:
    payload = req.model_dump(by_alias=True)
    return solve(payload)
