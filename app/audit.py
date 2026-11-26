"""抽查 / 名单版本 / 误刷率估计的纯领域逻辑。

本模块不依赖 FastAPI 与 sqlite，便于单测与复用。核心概念：

- 底稿（working paper）：一次 ``/solve`` 的完整请求体，记录号在保存时固定
  （省略 id 的记录按输入次序补 1..n，与 solver 规则一致）。
- 班次（shift）：一个班次对应一份当前底稿、一套抽样参数（种子 + 三组名额）
  和若干名单版本。补正底稿后用原种子、原名额重抽，产生新版本。
- 身份三元组（实际是四元身份）：``(原记录号, 门, 方向 from->to)``。
  旧结论只有在新名单中仍能按该身份找到时才计入新版。
- 三组（键名与 /solve 响应一致）：
  * ``always_removed``  必剔
  * ``optional_removed`` 可选剔除
  * ``always_kept``     必留

估计方法（每扇门 d、每个组 g）：

- N_g 该组在本门的总笔数（总体）；n_g 实际抽中笔数；
- c_g 已回填核查笔数；f_g 其中误刷（未过门）笔数；u_g = n_g - c_g；
- 样本误刷率（点估计，仅按已核）= f_g / c_g（c_g=0 时为 None）；
- 下界：未核样本全算过门   -> f_g / n_g；
- 上界：未核样本全算误刷   -> (f_g + u_g) / n_g；
- 门估计 = Σ_g (N_g / N_door) * 组率，N_door 为本门流水总笔数。
"""

from __future__ import annotations

import hashlib
import json
import random
from typing import Any, Optional

# 求解结论三组，顺序即抽样遍历顺序（固定，保证可复现）
GROUP_ALWAYS_REMOVED = "always_removed"
GROUP_OPTIONAL_REMOVED = "optional_removed"
GROUP_ALWAYS_KEPT = "always_kept"
SOLVER_GROUPS: tuple[str, ...] = (
    GROUP_ALWAYS_REMOVED,
    GROUP_OPTIONAL_REMOVED,
    GROUP_ALWAYS_KEPT,
)

# 短名 / 常见别名 -> solver 组键
GROUP_KEY_ALIASES: dict[str, str] = {
    "always_removed": GROUP_ALWAYS_REMOVED,
    "must_remove": GROUP_ALWAYS_REMOVED,
    "must_removed": GROUP_ALWAYS_REMOVED,
    "forced_remove": GROUP_ALWAYS_REMOVED,
    "remove": GROUP_ALWAYS_REMOVED,
    "removed": GROUP_ALWAYS_REMOVED,
    "必剔": GROUP_ALWAYS_REMOVED,
    "optional_removed": GROUP_OPTIONAL_REMOVED,
    "optional_remove": GROUP_OPTIONAL_REMOVED,
    "optional": GROUP_OPTIONAL_REMOVED,
    "可选剔除": GROUP_OPTIONAL_REMOVED,
    "always_kept": GROUP_ALWAYS_KEPT,
    "must_keep": GROUP_ALWAYS_KEPT,
    "keep": GROUP_ALWAYS_KEPT,
    "kept": GROUP_ALWAYS_KEPT,
    "必留": GROUP_ALWAYS_KEPT,
}

# 响应里使用的短组名
SHORT_GROUP_NAME: dict[str, str] = {
    GROUP_ALWAYS_REMOVED: "must_remove",
    GROUP_OPTIONAL_REMOVED: "optional_remove",
    GROUP_ALWAYS_KEPT: "must_keep",
}


class AuditError(ValueError):
    """抽查领域 / API 业务错误，携带建议 HTTP 状态码。"""

    def __init__(self, message: str, status_code: int = 400, extra: Optional[dict] = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.extra = extra or {}


# ---------- 记录号 / 身份的稳定编码 ----------
def rid_token(record_id: Any) -> str:
    """把 JSON 原记录号编码成可比较、可做 SQLite 主键片段的规范字符串。

    1 与 "1" 的编码不同（保留 JSON 类型差异）。
    """
    return json.dumps(record_id, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def identity_token(record_id: Any, door: str, frm: str, to: str) -> str:
    """身份四元组的规范编码（名单 item_id 也使用它）。"""
    return json.dumps(
        [door, frm, to, record_id],
        sort_keys=False,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def parse_identity_token(token: str) -> tuple[str, str, str, Any]:
    data = json.loads(token)
    door, frm, to, rid = data
    return door, frm, to, rid


# ---------- 种子 / 名额规整 ----------
def normalize_seed(seed: Any) -> int:
    if isinstance(seed, bool):
        raise AuditError("seed 须为整数或字符串", status_code=422)
    if isinstance(seed, int):
        return seed
    if isinstance(seed, str) and seed != "":
        # Python 内置 hash(str) 带随机盐，不能用；显式 sha256 得到稳定 int
        digest = hashlib.sha256(seed.encode("utf-8")).digest()
        return int.from_bytes(digest[:8], "big", signed=True)
    raise AuditError("seed 须为整数或非空字符串", status_code=422)


_QUOTA_KEY_CANDIDATES = (
    "quotas",
    "quota",
    "sample_quotas",
    "sample_quota",
    "limits",
    "名额",
)


def _coerce_positive_int(v: Any, where: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        # 宽容数字字符串
        if isinstance(v, str) and v.strip().lstrip("-").isdigit():
            v = int(v.strip())
        else:
            raise AuditError(f"{where} 须为正整数", status_code=422)
    if v <= 0:
        raise AuditError(f"{where} 须为正整数（>0），收到 {v}", status_code=422)
    return v


def normalize_quotas(raw: Any) -> dict[str, int]:
    """把多种名额写法规整为 ``{always_removed, optional_removed, always_kept}``。

    支持：
    - {"always_removed": 2, ...} / {"must_remove": 2, "optional_remove":..,"must_keep":..}
    - 位置数组 [a, b, c]（顺序：必剔、可选剔除、必留）
    - 顶层平铺的 quota_* 字段由调用方先收拢后传入。
    """
    if isinstance(raw, (list, tuple)):
        if len(raw) != 3:
            raise AuditError("名额数组须恰好为 [必剔名额, 可选剔除名额, 必留名额]", 422)
        raw = dict(zip(SOLVER_GROUPS, raw))
    if not isinstance(raw, dict):
        raise AuditError("quotas 须为对象 {组: 正整数名额} 或三元数组", 422)

    out: dict[str, int] = {}
    for key, value in raw.items():
        if key in SOLVER_GROUPS:
            gkey = key
        else:
            gkey = GROUP_KEY_ALIASES.get(str(key))
        if gkey is None:
            # 未知键不直接报错：可能是每门覆盖配置，调用方另行处理；这里忽略
            continue
        out[gkey] = _coerce_positive_int(value, f"quotas[{key}]")

    missing = [g for g in SOLVER_GROUPS if g not in out]
    if missing:
        raise AuditError(
            "quotas 缺少组名额：" + ", ".join(missing),
            status_code=422,
        )
    return out


def extract_sampling_config(body: dict) -> tuple[Optional[Any], Optional[dict]]:
    """从创建请求体里宽容地找出 seed 与 quotas（找不到返回 None）。

    兼容把配置嵌在 sample/sampling/config 等子对象里的写法。
    """
    nested: dict = {}
    for k in ("sample", "sampling", "sample_config", "sampling_config", "config"):
        v = body.get(k)
        if isinstance(v, dict):
            nested = v
            break

    seed = body.get(
        "seed",
        body.get("random_seed", body.get("sample_seed", nested.get("seed"))),
    )
    if seed is None and nested:
        seed = nested.get("random_seed")

    quotas_raw: Any = None
    for k in _QUOTA_KEY_CANDIDATES:
        if k in body and body[k] is not None:
            quotas_raw = body[k]
            break
    if quotas_raw is None and nested:
        for k in _QUOTA_KEY_CANDIDATES:
            if k in nested and nested[k] is not None:
                quotas_raw = nested[k]
                break
        if quotas_raw is None and any(
            g in nested for g in GROUP_KEY_ALIASES
        ):
            quotas_raw = nested

    # 平铺写法：quota_always_removed / quota_must_remove / q_must_remove ...
    if quotas_raw is None:
        flat: dict[str, Any] = {}
        for key, value in body.items():
            lk = str(key).lower()
            for prefix in ("quota_", "quotas_", "q_", "limit_"):
                if lk.startswith(prefix):
                    tail = key[len(prefix) :]
                    gkey = GROUP_KEY_ALIASES.get(tail) or GROUP_KEY_ALIASES.get(lk[len(prefix) :])
                    if gkey:
                        flat[gkey] = value
        if flat:
            quotas_raw = flat

    # 单一名额简写：quota / sample_size / n 同时用于三组
    if quotas_raw is None:
        common = body.get("quota_per_group", body.get("each_quota"))
        if common is not None:
            q = _coerce_positive_int(common, "quota_per_group")
            quotas_raw = {g: q for g in SOLVER_GROUPS}

    return seed, quotas_raw


def extract_shift_code(body: dict) -> Optional[str]:
    for k in ("shift", "shift_code", "shift_id", "shift_name", "code", "batch", "banci"):
        v = body.get(k)
        if v is not None and str(v) != "":
            return str(v)
    return None


def extract_paper(body: dict) -> Optional[dict]:
    """从请求体中取出 /solve 请求；支持嵌套或顶层平铺。"""
    for k in (
        "request",
        "payload",
        "problem",
        "solve_request",
        "solve",
        "working_paper",
        "paper",
        "data",
        "底稿",
    ):
        v = body.get(k)
        if isinstance(v, dict) and ("records" in v or "halls" in v):
            return v
    # 顶层平铺：body 本身就是 SolveRequest
    if "records" in body and "halls" in body:
        return body
    return None


# ---------- 按门、按结论分组 ----------
def group_records_by_door(
    paper: dict, solve_result: dict
) -> dict[str, dict[str, list[dict]]]:
    """返回 ``{door: {solver_group: [record, ...原次序]}}``。

    门的顺序取 paper["doors"] 中的声明顺序；没有任何流水的门也保留空组。
    """
    doors_order = [d["name"] for d in paper.get("doors", [])]
    records = paper.get("records", [])
    record_door_names = {r["door"] for r in records}
    for name in sorted(record_door_names):  # 防御：记录引用但 doors 缺失（理论上过不了校验）
        if name not in doors_order:
            doors_order.append(name)

    result: dict[str, dict[str, list[dict]]] = {
        name: {g: [] for g in SOLVER_GROUPS} for name in doors_order
    }
    if not solve_result.get("feasible"):
        return result

    group_of_id: dict[str, str] = {}
    for g in SOLVER_GROUPS:
        for rid in solve_result.get(g) or []:
            group_of_id[rid_token(rid)] = g

    for rec in records:
        door = rec["door"]
        g = group_of_id.get(rid_token(rec["id"]))
        if g is None:  # 理论不可能：三类覆盖全部记录
            continue
        result.setdefault(door, {x: [] for x in SOLVER_GROUPS})
        result[door][g].append(rec)
    return result


# ---------- 确定性无放回抽样 ----------
def draw_list(
    grouped: dict[str, dict[str, list[dict]]],
    seed: Any,
    quotas: dict[str, int],
) -> list[dict]:
    """按固定遍历顺序抽取名次名单（扁平 item 列表）。

    遍历：门声明顺序 -> 三组固定顺序 -> 组内原记录次序。
    仅当需要部分抽取（0 < k < N）时消耗随机数；不足（k >= N）全取且不消耗
    随机流。同一个 seed + quotas + paper 必然得到同一名单。
    """
    seed_int = normalize_seed(seed)
    rng = random.Random(seed_int)
    items: list[dict] = []
    order = 0
    for door_index, (door, groups) in enumerate(grouped.items()):
        for group_index, gkey in enumerate(SOLVER_GROUPS):
            members = groups.get(gkey, [])
            quota = quotas[gkey]
            n = len(members)
            if n == 0:
                chosen: list[int] = []
            elif quota >= n:
                chosen = list(range(n))  # 不足（含恰好等于）全取
            else:
                chosen = sorted(rng.sample(range(n), quota))
            for member_pos in chosen:
                rec = members[member_pos]
                frm, to = rec["from"], rec["to"]
                rid = rec["id"]
                items.append(
                    {
                        "order": order,
                        "item_id": identity_token(rid, door, frm, to),
                        "record_id": rid,
                        "door": door,
                        "from": frm,
                        "to": to,
                        "direction": {"from": frm, "to": to},
                        "group": SHORT_GROUP_NAME[gkey],
                        "solver_group": gkey,
                        "door_order": door_index,
                        "group_order": group_index,
                    }
                )
                order += 1
    return items


# ---------- 结论归并（含跨版携带 / 迟到回填） ----------
def verdict_map_to_lookup(verdicts: list[dict]) -> dict[str, dict]:
    """store 读出的 verdict 行列表 -> identity_token -> 行。"""
    out: dict[str, dict] = {}
    for v in verdicts:
        token = identity_token(
            v["record_id_value"], v["door"], v["direction_from"], v["direction_to"]
        )
        out[token] = v
    return out


def attach_verdicts(items: list[dict], verdict_lookup: dict[str, dict]) -> list[dict]:
    """给名单 item 附上当前结论（若身份四元组命中）。

    这正是跨版携带规则：结论按身份四元组存放，只有仍在本版名单中的同身份
    item 才能 join 上；旧名单上未重选 / 改门 / 改方向的结论自然不会出现。
    """
    enriched: list[dict] = []
    for item in items:
        v = verdict_lookup.get(item["item_id"])
        row = dict(item)
        if v is None:
            row["verdict"] = None
            row["verified"] = False
        else:
            passed = bool(v["passed"])
            row["verified"] = True
            row["verdict"] = {
                "passed": passed,
                "false_swipe": not passed,
                "result": "passed" if passed else "false_swipe",
                "source_version": v.get("source_version"),
                "backfilled_at": v.get("created_at"),
                "updated_at": v.get("updated_at"),
            }
        enriched.append(row)
    return enriched


# ---------- 误刷率估计 ----------
def _zero_group_stats(population: int, quota: int, weight: float) -> dict[str, Any]:
    return {
        "population": population,
        "total": population,
        "sampled": 0,
        "sample_size": 0,
        "quota": quota,
        "verified": 0,
        "checked": 0,
        "false_swipe": 0,
        "false_count": 0,
        "passed_count": 0,
        "unverified": 0,
        "pending": 0,
        "weight": weight,
        "sample_false_rate": None,
        "false_rate": None,
        "lower_rate": None,
        "upper_rate": None,
        "lower_bound": None,
        "upper_bound": None,
    }


def compute_estimates(
    grouped: dict[str, dict[str, list[dict]]],
    items: list[dict],
    verdict_lookup: dict[str, dict],
    quotas: dict[str, int],
) -> dict[str, Any]:
    """按规格计算每扇门的分层样本误刷率与上下限。"""
    # (door, solver_group) -> 计数
    counts: dict[tuple[str, str], dict[str, int]] = {}
    for door, groups in grouped.items():
        for g in SOLVER_GROUPS:
            counts[(door, g)] = {
                "population": len(groups.get(g, [])),
                "sampled": 0,
                "verified": 0,
                "false": 0,
                "passed": 0,
            }

    for item in items:
        key = (item["door"], item["solver_group"])
        c = counts[key]
        c["sampled"] += 1
        v = verdict_lookup.get(item["item_id"])
        if v is not None:
            c["verified"] += 1
            if bool(v["passed"]):
                c["passed"] += 1
            else:
                c["false"] += 1

    door_reports: list[dict[str, Any]] = []
    for door, groups in grouped.items():
        flow_total = sum(len(groups.get(g, [])) for g in SOLVER_GROUPS)
        group_reports: dict[str, dict[str, Any]] = {}
        # 同时用短名 / solver 名做键，方便不同调用习惯
        aliased_reports: dict[str, dict[str, Any]] = {}

        strict_weighted_sum: Optional[float] = 0.0
        lower_sum = 0.0
        upper_sum = 0.0
        partial_weight_sum = 0.0
        partial_weighted_sum = 0.0

        for g in SOLVER_GROUPS:
            c = counts[(door, g)]
            n_pop = c["population"]
            n = c["sampled"]
            checked = c["verified"]
            false_n = c["false"]
            passed_n = c["passed"]
            unverified = n - checked
            weight = (n_pop / flow_total) if flow_total else 0.0

            central = (false_n / checked) if checked > 0 else None
            if n > 0:
                lower = false_n / n
                upper = (false_n + unverified) / n
            else:
                lower = upper = None

            stat = {
                "group": SHORT_GROUP_NAME[g],
                "solver_group": g,
                "population": n_pop,
                "total": n_pop,
                "quota": quotas[g],
                "sampled": n,
                "sample_size": n,
                "verified": checked,
                "checked": checked,
                "false_swipe": false_n,
                "false_count": false_n,
                "passed_count": passed_n,
                "unverified": unverified,
                "pending": unverified,
                "weight": weight,
                "sample_false_rate": central,
                "false_rate": central,
                "lower_rate": lower,
                "upper_rate": upper,
                "lower_bound": lower,
                "upper_bound": upper,
            }
            group_reports[g] = stat
            aliased_reports[g] = stat
            aliased_reports[SHORT_GROUP_NAME[g]] = stat

            if flow_total > 0:
                if central is None:
                    # 只有“有人口但零核查”的组才使严格点估计不可算；
                    # 空组权重为 0，不应污染结果
                    if n_pop > 0:
                        strict_weighted_sum = None
                elif strict_weighted_sum is not None:
                    strict_weighted_sum += weight * central
                if lower is not None:
                    lower_sum += weight * lower
                if upper is not None:
                    upper_sum += weight * upper
                if central is not None:
                    partial_weight_sum += weight
                    partial_weighted_sum += weight * central

        if flow_total == 0:
            estimate = lower_bound = upper_bound = None
            partial_estimate = None
        else:
            estimate = strict_weighted_sum
            lower_bound = lower_sum
            upper_bound = upper_sum
            # 参考值：仅在已有核查结论的组之间按总体权重重归一化
            partial_estimate = (
                partial_weighted_sum / partial_weight_sum
                if partial_weight_sum > 0
                else None
            )

        door_reports.append(
            {
                "door": door,
                "door_name": door,
                "flow_total": flow_total,
                "total_records": flow_total,
                "records_count": flow_total,
                "flow": flow_total,
                "groups": aliased_reports,
                "estimate": estimate,
                "false_rate_estimate": estimate,
                "estimated_false_rate": estimate,
                "false_swipe_rate": estimate,
                "false_scan_rate": estimate,
                "misscan_rate": estimate,
                "error_rate": estimate,
                "rate": estimate,
                "point_estimate": estimate,
                "checked_groups_renormalized_estimate": partial_estimate,
                "partial_estimate": partial_estimate,
                "lower_bound": lower_bound,
                "upper_bound": upper_bound,
                "lower": lower_bound,
                "upper": upper_bound,
                "lower_rate": lower_bound,
                "upper_rate": upper_bound,
                "min_rate": lower_bound,
                "max_rate": upper_bound,
                "estimate_lower": lower_bound,
                "estimate_upper": upper_bound,
            }
        )

    return {
        "doors": door_reports,
        "door_rates": door_reports,
    }


def summarize_verdict_counts(items: list[dict], verdict_lookup: dict[str, dict]) -> dict[str, int]:
    """整份名单的核查进度汇总。"""
    verified = false_n = passed_n = 0
    for item in items:
        v = verdict_lookup.get(item["item_id"])
        if v is None:
            continue
        verified += 1
        if bool(v["passed"]):
            passed_n += 1
        else:
            false_n += 1
    return {
        "list_size": len(items),
        "sampled": len(items),
        "verified": verified,
        "checked": verified,
        "unverified": len(items) - verified,
        "pending": len(items) - verified,
        "false_swipe": false_n,
        "passed": passed_n,
    }
