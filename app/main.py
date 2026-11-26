"""门禁流水最小剔除 + 抽查估计 API。

启动：uvicorn app.main:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import store
from .audit import AuditError
from .audit_api import build_router, maybe_persist_solve
from .schemas import Door, Headcount, SolveRequest, SwipeRecord  # re-export 兼容
from .solver import ProblemError, solve

app = FastAPI(
    title="展馆门禁流水核对 + 抽查误刷率估计 API",
    version="1.1.0",
    description=(
        "给定各厅起始人数、各门连接位置、按序刷卡记录与人工点数，"
        "计算最少须剔除的刷卡记录，并区分必剔与可选剔除记录；"
        "进一步按班次在 SQLite 保存底稿、分组抽样、按名单版本回填核查结论，"
        "给出每扇门的加权误刷率估计与上下限。"
    ),
)

# 启动即建表（AUDIT_DB_PATH 可覆盖 SQLite 文件位置）
store.init_db()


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
    audit: Optional[dict[str, Any]] = Field(
        None, description="POST /solve 携带 shift/seed/quotas 时返回的抽查 bundle"
    )


@app.exception_handler(ProblemError)
async def _problem_error_handler(_: Request, exc: ProblemError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.exception_handler(AuditError)
async def _audit_error_handler(_: Request, exc: AuditError) -> JSONResponse:
    content: dict[str, Any] = {"detail": exc.message}
    if exc.extra:
        content.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=content)


@app.exception_handler(store.NotFound)
async def _not_found_handler(_: Request, exc: store.NotFound) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(store.StoreConflict)
async def _conflict_handler(_: Request, exc: store.StoreConflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/solve", response_model=SolveResponse)
async def solve_endpoint(req: SolveRequest, request: Request) -> dict:
    payload = req.model_dump(by_alias=True)
    result = solve(payload)
    # 兼容“直接向 /solve 传 shift+seed+quotas”的用法：顺带落库抽样
    try:
        raw = await request.json()
    except Exception:
        raw = {}
    audit_bundle = maybe_persist_solve(raw, payload, result)
    if audit_bundle is not None:
        result["audit"] = audit_bundle
    return result


# ---------- 抽查路由 ----------
# 主路径 /shifts 进入 OpenAPI 文档；其余前缀是兼容别名，功能完全一致但不在
# /docs 中重复展示（include_in_schema=False 仅隐藏文档，不影响路由）。
app.include_router(build_router("/shifts"))

for _alias_prefix in (
    "/audit/shifts",
    "/audits",
    "/spot-checks",
    "/reviews",
    "/audit",
    "/api/shifts",
    "/api/v1/shifts",
):
    app.include_router(build_router(_alias_prefix), include_in_schema=False)
