"""抽查 API：班次、名单版本、回填、误刷率估计。

路由通过 :func:`build_router` 以多个兼容前缀重复挂载（/shifts、/audit、
/audits、/audit/shifts、/spot-checks ...），处理函数完全一致。
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from . import audit, store
from .audit import (
    AuditError,
    attach_verdicts,
    compute_estimates,
    draw_list,
    extract_paper,
    extract_sampling_config,
    extract_shift_code,
    group_records_by_door,
    normalize_quotas,
    normalize_seed,
    rid_token,
    summarize_verdict_counts,
    verdict_map_to_lookup,
)
from .schemas import SolveRequest
from .solver import solve


# ---------- 请求解析 / 编排辅助 ----------
def fix_record_ids(paper: dict) -> dict:
    """校验请求并把省略的 id 固定为 1..n（返回可持久化的规整 dict）。"""
    req = SolveRequest.model_validate(paper)
    payload = req.model_dump(by_alias=True)
    # build_input 内含完整的跨字段校验（门方向、未知厅、重复 id 等）
    from .solver import build_input

    data = build_input(payload)
    for rec, rid in zip(payload["records"], data.record_ids):
        rec["id"] = rid
    return payload


def normalize_and_solve(paper: Any) -> tuple[dict, dict]:
    if not isinstance(paper, dict):
        raise AuditError("请求体须为 JSON 对象，且包含 /solve 请求内容", 422)
    fixed = fix_record_ids(paper)
    result = solve(fixed)
    return fixed, result


def _new_shift_code() -> str:
    return "shift-" + uuid.uuid4().hex[:12]


def _parse_passed(entry: dict) -> bool:
    for key in (
        "passed",
        "is_passed",
        "passed_door",
        "pass_door",
        "went_through",
        "cleared",
        "through",
    ):
        if entry.get(key) is not None:
            v = entry[key]
            if isinstance(v, str):
                return _verdict_bool_from_string(v)
            return bool(v)
    for key in (
        "false_swipe",
        "is_false_swipe",
        "fraud",
        "is_fraud",
        "bad_swipe",
        "misscan",
        "is_misscan",
        "mis_scan",
    ):
        if entry.get(key) is not None:
            return not bool(entry[key])
    for key in ("result", "status", "verdict", "conclusion", "outcome"):
        v = entry.get(key)
        if isinstance(v, str):
            return _verdict_bool_from_string(v)
        if isinstance(v, bool):
            return v
    raise AuditError(
        "每条回填须给出 passed（true=已过门，false=误刷/未过门）"
        "或 false_swipe 字段",
        status_code=422,
    )


def _verdict_bool_from_string(s: str) -> bool:
    t = s.strip().lower()
    if "未过门" in s or "误刷" in s:
        return False
    if "过门" in s:
        return True
    if t in ("passed", "pass", "ok", "true", "1", "yes", "y", "clear", "normal"):
        return True
    if t in (
        "false_swipe",
        "false",
        "fraud",
        "bad",
        "fail",
        "failed",
        "0",
        "no",
        "not_passed",
        "blocked",
    ):
        return False
    raise AuditError(f"无法识别的核查结论：{s!r}", status_code=422)


def _extract_backfill_entries(body: Any) -> list[dict]:
    if isinstance(body, list):
        return body
    if not isinstance(body, dict):
        raise AuditError("回填请求须为对象或数组", 422)
    for key in ("backfills", "items", "verdicts", "results", "verifications", "reviews"):
        if isinstance(body.get(key), list):
            return body[key]
    if any(k in body for k in ("record_id", "id", "rid", "item_id", "key", "item_key")):
        return [body]
    raise AuditError(
        "未找到回填条目：可用 backfills/items 数组，或单条 record_id+passed",
        status_code=422,
    )


def _extract_version(body: dict, query_version: Optional[int]) -> Optional[int]:
    for k in ("version", "list_version", "v"):
        if body.get(k) is not None:
            v = body[k]
            if isinstance(v, bool) or not isinstance(v, int):
                raise AuditError("version 须为整数", 422)
            return v
    return query_version


def _resolve_item(version_row: dict, entry: dict) -> dict:
    items = version_row["items"]
    item_ref = entry.get("item_id") or entry.get("item_key") or entry.get("key")
    if item_ref is not None:
        for it in items:
            if it["item_id"] == item_ref:
                return it
        raise AuditError(
            f"名单 v{version_row['version']} 中没有 item_id={item_ref!r}", 404
        )

    rid = None
    for k in ("record_id", "id", "rid"):
        if entry.get(k) is not None:
            rid = entry[k]
            break
    if rid is None:
        raise AuditError("回填条目须提供 record_id（或 item_id）", 422)

    token = rid_token(rid)
    matches = [it for it in items if rid_token(it["record_id"]) == token]
    if not matches:
        raise AuditError(
            f"记录号 {rid!r} 不在名单 v{version_row['version']} 中", 404
        )

    # 若调用方同时给了门/方向，做一致性校验（核查员拿错版本时尽早报错）
    nested_dir = entry.get("direction") if isinstance(entry.get("direction"), dict) else {}
    door = entry.get("door") or entry.get("door_name")
    frm = entry.get("from") or entry.get("direction_from") or nested_dir.get("from")
    to = entry.get("to") or entry.get("direction_to") or nested_dir.get("to")
    for it in matches:
        if door is not None and door != it["door"]:
            continue
        if frm is not None and frm != it["from"]:
            continue
        if to is not None and to != it["to"]:
            continue
        return it
    raise AuditError(
        f"记录号 {rid!r} 在名单中，但门/方向与提交不一致"
        f"（提交 door={door}, {frm}->{to}）",
        422,
    )


# ---------- 响应组装 ----------
def build_audit_bundle(
    shift: dict,
    version_row: Optional[dict],
    verdicts: list[dict],
) -> dict[str, Any]:
    lookup = verdict_map_to_lookup(verdicts)
    base = {
        "shift_code": shift["code"],
        "shift_id": shift["id"],
        "shift": shift["code"],
        "created_at": shift["created_at"],
        "updated_at": shift["updated_at"],
    }
    if version_row is None:
        return {
            **base,
            "feasible": shift["feasible"],
            "version": None,
            "effective_version": shift["current_version"],
            "is_effective_version": True,
            "seed": shift["seed"],
            "quotas": shift["quotas"],
            "audit": None,
            "list": None,
            "estimates": None,
            "doors": [],
            "items": [],
        }

    paper = version_row["request"]
    solve_result = version_row["solve"]
    grouped = group_records_by_door(paper, solve_result)
    enriched_items = attach_verdicts(version_row["items"], lookup)
    estimates_core = compute_estimates(
        grouped, version_row["items"], lookup, version_row["quotas"]
    )
    summary = summarize_verdict_counts(version_row["items"], lookup)

    list_block = {
        "shift_code": shift["code"],
        "version": version_row["version"],
        "created_at": version_row["created_at"],
        "seed": version_row["seed"],
        "quotas": version_row["quotas"],
        "is_effective_version": version_row["is_effective_version"],
        "effective_version": version_row["effective_version"],
        "count": len(enriched_items),
        "list_size": len(enriched_items),
        "summary": summary,
        "items": enriched_items,
    }
    estimates_block = {
        "shift_code": shift["code"],
        "version": version_row["version"],
        "is_effective_version": version_row["is_effective_version"],
        "effective_version": version_row["effective_version"],
        "summary": summary,
        "doors_by_name": {d["door"]: d for d in estimates_core["doors"]},
        **estimates_core,
    }
    return {
        **base,
        "feasible": True,
        "version": version_row["version"],
        "requested_version": version_row["version"],
        "effective_version": version_row["effective_version"],
        "is_effective_version": version_row["is_effective_version"],
        "seed": version_row["seed"],
        "quotas": version_row["quotas"],
        "summary": summary,
        "list": list_block,
        "estimates": estimates_block,
        # 便捷顶层别名
        "items": enriched_items,
        **estimates_core,
    }


def _snapshot_bundle(code: str, version: Optional[int]) -> dict:
    shift, vrow, verdicts = store.load_snapshot(code, version)
    return build_audit_bundle(shift, vrow, verdicts)


# ---------- 路由工厂 ----------
def build_router(prefix: str) -> APIRouter:
    router = APIRouter(tags=["audit"])
    collection = prefix  # 例如 "/shifts"、"/audit"、"/audit/shifts"

    async def _create_with_body(code: Optional[str], body: Any) -> JSONResponse:
        if not isinstance(body, dict):
            raise AuditError("请求体须为 JSON 对象", 422)
        code = code or extract_shift_code(body) or _new_shift_code()
        paper_raw = extract_paper(body)
        if paper_raw is None:
            raise AuditError(
                "请求中未找到 /solve 底稿：可把 SolveRequest 字段直接放在顶层，"
                "或放入 request/payload 字段",
                422,
            )
        fixed, result = normalize_and_solve(paper_raw)

        seed_raw, quotas_raw = extract_sampling_config(body)
        if (seed_raw is None) != (quotas_raw is None):
            raise AuditError("seed 与 quotas 必须同时提供", 422)

        seed: Optional[int] = None
        quotas: Optional[dict] = None
        items: Optional[list[dict]] = None
        if seed_raw is not None:
            seed = normalize_seed(seed_raw)
            quotas = normalize_quotas(quotas_raw)
            if result.get("feasible"):
                grouped = group_records_by_door(fixed, result)
                items = draw_list(grouped, seed, quotas)

        shift = store.create_shift(code, fixed, result, seed, quotas, items)
        bundle = _snapshot_bundle(shift["code"], None)
        return JSONResponse(status_code=200, content=bundle)

    # 用 200（FastAPI 默认、与既有 /solve 风格一致），避免对 201 的硬编码假设
    @router.post(collection)
    async def create_shift(request: Request) -> JSONResponse:
        body = await _json_object(request)
        return await _create_with_body(None, body)

    @router.put(prefix + "/{code}")
    async def put_shift(code: str, request: Request) -> JSONResponse:
        # 用路径里的班次号创建（已存在则 409，避免 PUT 覆盖毁掉回填结论）
        body = await _json_object(request)
        return await _create_with_body(code, body)

    @router.get(collection)
    def list_shifts() -> dict:
        rows = store.list_shifts()
        shifts = []
        for s in rows:
            shifts.append(
                {
                    "shift_code": s["code"],
                    "shift_id": s["id"],
                    "code": s["code"],
                    "feasible": s["feasible"],
                    "current_version": s["current_version"],
                    "effective_version": s["current_version"],
                    "seed": s["seed"],
                    "quotas": s["quotas"],
                    "created_at": s["created_at"],
                    "updated_at": s["updated_at"],
                }
            )
        return {"shifts": shifts, "count": len(shifts)}

    @router.get(prefix + "/{code}")
    def get_shift(code: str, version: Optional[int] = Query(default=None)) -> dict:
        return _snapshot_bundle(code, version)

    @router.delete(prefix + "/{code}")
    def delete_shift(code: str) -> dict:
        ok = store.delete_shift(code)
        if not ok:
            raise store.NotFound(f"班次不存在：{code}")
        return {"deleted": True, "shift_code": code}

    @router.post(prefix + "/{code}/sample")
    @router.post(prefix + "/{code}/draw")
    @router.post(prefix + "/{code}/sampling")
    async def configure_and_draw(code: str, request: Request) -> dict:
        # 兼容 JSON body、空 body 与 query 参数三种传参方式
        try:
            body = await request.json()
            if not isinstance(body, dict):
                body = {}
        except Exception:
            body = {}
        qp = request.query_params
        seed_raw, quotas_raw = extract_sampling_config(body)
        if seed_raw is None:
            seed_raw = qp.get("seed")
        if quotas_raw is None:
            qquotas: dict[str, Any] = {}
            for g in ("always_removed", "optional_removed", "always_kept",
                      "must_remove", "optional_remove", "must_keep"):
                if qp.get(g) is not None:
                    qquotas[g] = qp.get(g)
            if qquotas:
                quotas_raw = qquotas
        if seed_raw is None or quotas_raw is None:
            raise AuditError("须提供 seed 与 quotas", 422)
        shift = store.require_shift(code)
        seed = normalize_seed(seed_raw)
        quotas = normalize_quotas(quotas_raw)
        if not shift["feasible"]:
            raise AuditError(
                "当前底稿无解，无法分组抽样；请先补正底稿",
                422,
                extra={"solve": shift["solve"]},
            )
        grouped = group_records_by_door(shift["request"], shift["solve"])
        items = draw_list(grouped, seed, quotas)
        vrow = store.save_sampling_config(
            code, seed, quotas, items, shift["solve"], shift["request"]
        )
        return _snapshot_bundle(code, vrow["version"])

    @router.put(prefix + "/{code}/paper")
    @router.post(prefix + "/{code}/paper")
    @router.post(prefix + "/{code}/correct")
    @router.post(prefix + "/{code}/correct-paper")
    @router.post(prefix + "/{code}/revise")
    async def correct_paper(code: str, request: Request) -> JSONResponse:
        body = await _json_object(request)
        shift = store.require_shift(code)

        paper_raw = extract_paper(body)
        if paper_raw is None:
            raise AuditError("补正请求须包含新的 /solve 底稿（request 字段或顶层平铺）", 422)
        fixed, result = normalize_and_solve(paper_raw)

        if not result.get("feasible"):
            # 底稿无解：绝不换版，原名单与估值照查
            raise AuditError(
                "补正后的底稿仍无解，已退回；原名单版本保持生效",
                status_code=422,
                extra={
                    "solve": result,
                    "effective_version": shift["current_version"],
                    "current_audit_href": f"/shifts/{code}/audit",
                },
            )

        # 沿用原 seed/quotas；若班次尚未配置，允许在本次请求补带
        seed = shift["seed"]
        quotas = shift["quotas"]
        seed_raw, quotas_raw = extract_sampling_config(body)
        if seed_raw is not None:
            new_seed = normalize_seed(seed_raw)
            new_quotas = normalize_quotas(quotas_raw) if quotas_raw is not None else None
            if seed is not None and new_seed != seed:
                raise AuditError("补正底稿须沿用原 seed，不允许更换", 409)
            if quotas is not None and new_quotas is not None and new_quotas != quotas:
                raise AuditError("补正底稿须沿用原 quotas，不允许更换", 409)
            seed = new_seed
            quotas = new_quotas or quotas
        if seed is None or quotas is None:
            raise AuditError(
                "该班次尚未配置 seed/quotas；首次生成名单请同时提供二者", 422
            )

        grouped = group_records_by_door(fixed, result)
        items = draw_list(grouped, seed, quotas)
        try:
            vrow = store.create_next_version(code, fixed, result, items)
        except Exception as exc:  # 写入失败：事务已回滚，旧版不动
            return JSONResponse(
                status_code=500,
                content={
                    "detail": f"换版写入失败，原名单与估值保持不变：{type(exc).__name__}: {exc}",
                    "effective_version": shift["current_version"],
                },
            )
        return JSONResponse(status_code=200, content=_snapshot_bundle(code, vrow["version"]))

    @router.get(prefix + "/{code}/versions")
    def versions_index(code: str) -> dict:
        return {"shift_code": code, "versions": store.list_versions(code)}

    @router.get(prefix + "/{code}/versions/{version}")
    def one_version(code: str, version: int) -> dict:
        return _snapshot_bundle(code, version)

    @router.get(prefix + "/{code}/audit")
    @router.get(prefix + "/{code}/report")
    def audit_bundle(code: str, version: Optional[int] = Query(default=None)) -> dict:
        return _snapshot_bundle(code, version)

    @router.get(prefix + "/{code}/list")
    @router.get(prefix + "/{code}/items")
    @router.get(prefix + "/{code}/sample")
    @router.get(prefix + "/{code}/samples")
    def get_list(code: str, version: Optional[int] = Query(default=None)) -> dict:
        bundle = _snapshot_bundle(code, version)
        return bundle["list"]

    @router.get(prefix + "/{code}/estimates")
    @router.get(prefix + "/{code}/estimate")
    @router.get(prefix + "/{code}/rates")
    def get_estimates(code: str, version: Optional[int] = Query(default=None)) -> dict:
        bundle = _snapshot_bundle(code, version)
        return bundle["estimates"]

    @router.post(prefix + "/{code}/backfill")
    @router.post(prefix + "/{code}/backfills")
    @router.post(prefix + "/{code}/verdict")
    @router.post(prefix + "/{code}/verdicts")
    @router.post(prefix + "/{code}/verify")
    @router.post(prefix + "/{code}/check")
    @router.post(prefix + "/{code}/verifications")
    @router.post(prefix + "/{code}/reviews")
    async def backfill(
        code: str,
        request: Request,
        version: Optional[int] = Query(default=None),
    ) -> dict:
        try:
            raw_body = await request.json()
        except Exception:
            raise AuditError("请求体不是合法 JSON", 422)
        body = raw_body if isinstance(raw_body, dict) else {}
        target_version = _extract_version(body, version)
        shift = store.require_shift(code)
        if target_version is None:
            target_version = shift["current_version"]
        if target_version is None:
            raise AuditError("该班次还没有名单版本，无法回填", 409)
        vrow = store.get_version(code, target_version)

        raw_entries = _extract_backfill_entries(raw_body)
        db_entries: list[dict] = []
        resolved_items: list[dict] = []
        for raw in raw_entries:
            if not isinstance(raw, dict):
                raise AuditError("回填条目须为 JSON 对象", 422)
            item = _resolve_item(vrow, raw)
            passed = _parse_passed(raw)
            resolved_items.append(item)
            db_entries.append(
                {
                    "record_id": item["record_id"],
                    "door": item["door"],
                    "direction_from": item["from"],
                    "direction_to": item["to"],
                    "passed": passed,
                    "source_version": target_version,
                }
            )

        # 原子写入：任一结论冲突，整批退回
        saved = store.put_verdicts(shift["code"], db_entries)
        created = sum(1 for r in saved if r["status"] == "created")
        duplicate = sum(1 for r in saved if r["status"] == "duplicate")

        target_bundle = _snapshot_bundle(shift["code"], target_version)
        effective_bundle = None
        if target_version != shift["current_version"]:
            effective_bundle = _snapshot_bundle(shift["code"], shift["current_version"])
        return {
            "shift_code": shift["code"],
            "target_version": target_version,
            "effective_version": shift["current_version"],
            "created": created,
            "duplicate": duplicate,
            "count": len(saved),
            "results": [
                {
                    "record_id": r["record_id_value"],
                    "door": r["door"],
                    "direction": {
                        "from": r["direction_from"],
                        "to": r["direction_to"],
                    },
                    "passed": r["passed"],
                    "false_swipe": not r["passed"],
                    "status": r["status"],
                    "source_version": r["source_version"],
                }
                for r in saved
            ],
            # target 名单与估值保证同版
            "list": target_bundle["list"],
            "estimates": target_bundle["estimates"],
            "audit": target_bundle,
            # 迟到回填旧版时，额外给当前生效版估值（跨版携带后已变化）
            "effective_audit": effective_bundle,
        }

    return router


async def _json_object(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        raise AuditError("请求体不是合法 JSON", 422)
    if body is None:
        return {}
    if not isinstance(body, dict):
        # 允许回填接口直接收数组：包一层
        return {"__raw_list__": body}
    return body


def maybe_persist_solve(raw: Any, payload: dict, result: dict) -> Optional[dict]:
    """POST /solve 携带班次/抽样字段时，顺带按班次落库并返回抽查 bundle。

    纯 /solve 请求（不带任何抽查字段）完全不受影响，返回 None。
    """
    if not isinstance(raw, dict):
        return None
    code = extract_shift_code(raw)
    seed_raw, quotas_raw = extract_sampling_config(raw)
    explicit_save = raw.get("save_shift") or raw.get("persist") or raw.get("audit")
    if code is None and seed_raw is None and quotas_raw is None and not explicit_save:
        return None

    # 固定省略的记录号
    from .solver import build_input

    data = build_input(payload)
    for rec, rid in zip(payload["records"], data.record_ids):
        rec["id"] = rid

    if code is None:
        code = _new_shift_code()

    seed: Optional[int] = None
    quotas: Optional[dict] = None
    items: Optional[list[dict]] = None
    if seed_raw is not None or quotas_raw is not None:
        if seed_raw is None or quotas_raw is None:
            raise AuditError("seed 与 quotas 必须同时提供", 422)
        seed = normalize_seed(seed_raw)
        quotas = normalize_quotas(quotas_raw)
        if result.get("feasible"):
            grouped = group_records_by_door(payload, result)
            items = draw_list(grouped, seed, quotas)

    store.create_shift(code, payload, result, seed, quotas, items)
    return _snapshot_bundle(code, None)
