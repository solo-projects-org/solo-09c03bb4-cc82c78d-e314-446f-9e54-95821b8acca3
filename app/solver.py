"""门禁流水最小剔除求解器。

问题建模
========
- 最多 3 个展厅（厅内人数必须始终 >= 0），外加一个不受人数约束的室外 ``OUT``。
- 每扇门连接两个位置；一笔刷卡记录给出 ``door`` 与 ``from``/``to``（须与门的
  两端一致）。保留该记录时，出发点人数 -1、到达点人数 +1（OUT 不记账）。
- 人工点数是边界约束：在第 ``after_record`` 笔刷卡的决定全部做完之后，某厅人数
  必须恰好等于清点值。
- 要找保留记录数最多（剔除最少）的子序列；并区分：
  * 所有最优方案都剔除的记录（必剔）；
  * 仅部分最优方案剔除的记录（可选剔除）；
  * 所有最优方案都保留的记录（必留，辅助输出）。

算法
====
按刷卡次序分层做 0/1 DP，状态是各厅当前人数。

* 前向 ``F[i][state]``：处理完前 i 笔（i 取 0..n）后处于 state 时，最多保留几笔。
* 后向 ``B[i][state]``：处理完前 i 笔后处于 state，到序列结束最多还能保留几笔
  （含全部点数约束）。
* 对第 i+1 笔记录（delta 为其人数增量）：
  - 能出现在某个最优方案中（保留），当且仅当存在合法转移
    state -> state+delta（非负、第 i+1 边界点数通过），使
    ``F[i][state] + 1 + B[i+1][state+delta] == best``；
  - 能被某个最优方案剔除，当且仅当存在 state（第 i+1 边界点数通过）使
    ``F[i][state] + B[i+1][state] == best``。
  注意剔除分支的后缀值必须取 ``B[i+1]`` 而非 ``B[i]``（后者已含本笔决策）。

人数有界：每笔最多让一个厅 +/-1，因此任何状态相对初值的偏移都在 [-n, n]，
状态空间完全可控（n <= 40，厅数 <= 3）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

OUT = "OUT"


class ProblemError(ValueError):
    """输入数据本身不合法（与“无解”不同：无解指约束互相冲突）。"""


@dataclass(frozen=True)
class SolveInput:
    halls: list[str]
    initial: dict[str, int]
    doors: dict[str, tuple[str, str]]
    directions: list[tuple[str, str]]  # 每笔刷卡的 (from, to)
    deltas: list[tuple[int, ...]]      # 每笔刷卡对各厅人数的增量
    headcounts: list[dict]             # [{after_record, hall, count}]
    record_ids: list                   # 原始记录号（用于回显）


def build_input(payload: dict) -> SolveInput:
    halls = payload["halls"]
    if not 1 <= len(halls) <= 3:
        raise ProblemError("展厅数量须在 1~3 之间")
    if len(set(halls)) != len(halls):
        raise ProblemError("展厅名称不可重复")
    if OUT in halls:
        raise ProblemError(f"{OUT} 为保留名称，不能用作展厅名")

    initial = payload.get("initial", {})
    unknown_init = set(initial) - set(halls)
    if unknown_init:
        raise ProblemError(f"initial 包含未知展厅：{sorted(unknown_init)}")
    init_vec = []
    for h in halls:
        v = initial.get(h, 0)
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ProblemError(f"展厅 {h} 的起始人数须为非负整数")
        init_vec.append(v)

    doors: dict[str, tuple[str, str]] = {}
    for d in payload.get("doors", []):
        name = d["name"]
        if name in doors:
            raise ProblemError(f"门名称重复：{name}")
        a, b = d["connects"][0], d["connects"][1]
        for loc in (a, b):
            if loc != OUT and loc not in halls:
                raise ProblemError(f"门 {name} 连接了未知位置 {loc}")
        if a == b:
            raise ProblemError(f"门 {name} 的两端不能相同")
        doors[name] = (a, b)

    records = payload.get("records", [])
    if len(records) > 40:
        raise ProblemError("刷卡记录最多 40 笔")

    directions: list[tuple[str, str]] = []
    deltas: list[tuple[int, ...]] = []
    record_ids: list = []
    for idx, r in enumerate(records, start=1):
        rid = r.get("id")
        if rid is None:
            rid = idx
        if rid in record_ids:
            raise ProblemError(f"刷卡记录号重复：{rid}")
        record_ids.append(rid)
        door = r["door"]
        if door not in doors:
            raise ProblemError(f"记录 {rid} 引用了未知的门 {door}")
        frm, to = r["from"], r["to"]
        ends = doors[door]
        if (frm, to) != ends and (to, frm) != ends:
            raise ProblemError(f"记录 {rid} 的方向与门 {door} 的两端不符")
        directions.append((frm, to))
        delta = [0] * len(halls)
        if frm != OUT:
            delta[halls.index(frm)] -= 1
        if to != OUT:
            delta[halls.index(to)] += 1
        deltas.append(tuple(delta))

    headcounts = payload.get("headcounts", [])
    seen = set()
    for hc in headcounts:
        ar, hall, cnt = hc["after_record"], hc["hall"], hc["count"]
        if not 0 <= ar <= len(records):
            raise ProblemError("after_record 超出刷卡记录范围")
        if hall not in halls:
            raise ProblemError(f"点数针对未知展厅 {hall}")
        if not isinstance(cnt, int) or isinstance(cnt, bool) or cnt < 0:
            raise ProblemError("人工点数值须为非负整数")
        key = (ar, hall)
        if key in seen:
            raise ProblemError(f"同一厅在同一边界（第 {ar} 笔后）只能有一次点数")
        seen.add(key)

    return SolveInput(
        halls=halls,
        initial={h: init_vec[i] for i, h in enumerate(halls)},
        doors=doors,
        directions=directions,
        deltas=deltas,
        headcounts=headcounts,
        record_ids=record_ids,
    )


def _boundary_spec(
    headcounts: list[dict], n: int
) -> list[dict[int, int]]:
    """boundary[i] = 第 i 笔决定做完之后（i 取 0..n）各厅要求的人数。"""
    boundary: list[dict[int, int]] = [dict() for _ in range(n + 1)]
    for hc in headcounts:
        boundary[hc["after_record"]][hc["hall_index"]] = hc["count"]
    return boundary


def _passes(state: tuple[int, ...], required: dict[int, int]) -> bool:
    return all(state[hi] == cnt for hi, cnt in required.items())


def _add_delta(state: tuple[int, ...], delta: tuple[int, ...]) -> tuple[int, ...]:
    return tuple(s + d for s, d in zip(state, delta))


def solve(payload: dict) -> dict:
    data = build_input(payload)
    n = len(data.deltas)
    hall_index = {h: i for i, h in enumerate(data.halls)}
    indexed_hc = [
        {
            "after_record": hc["after_record"],
            "hall": hc["hall"],
            "hall_index": hall_index[hc["hall"]],
            "count": hc["count"],
        }
        for hc in data.headcounts
    ]
    boundary = _boundary_spec(indexed_hc, n)
    start = tuple(data.initial[h] for h in data.halls)

    # ---------- 前向 DP ----------
    # F[i]：第 i 笔之后的状态 -> 到此最多保留笔数。F[0] 为初始边界。
    F: list[dict[tuple[int, ...], int]] = [dict() for _ in range(n + 1)]
    if _passes(start, boundary[0]):
        F[0][start] = 0
    else:
        failed_list = _hcs_at(indexed_hc, 0)
        detail = ", ".join(f"{x['hall']}={x['count']}" for x in failed_list)
        return {
            "feasible": False,
            "total_records": n,
            "failed_headcount": failed_list[0],
            "failed_headcounts_at_boundary": failed_list,
            "message": (
                f"第 {failed_list[0]['ordinal']} 次人工点数"
                f"（开门前/第 0 笔刷卡后清点 {detail}）"
                "与起始人数冲突，从该次点数起无法同时对上"
            ),
        }

    earliest_failed: Optional[int] = None
    for i in range(n):
        delta = data.deltas[i]
        nxt: dict[tuple[int, ...], int] = {}
        for state, kept in F[i].items():
            # 剔除本笔：状态不变
            cand = nxt.get(state)
            if cand is None or kept > cand:
                nxt[state] = kept
            # 保留本笔：出发点厅不能变负（所有 -1 都落在源厅）
            new_state = _add_delta(state, delta)
            if all(v >= 0 for v in new_state):
                cand = nxt.get(new_state)
                if cand is None or kept + 1 > cand:
                    nxt[new_state] = kept + 1
        # 施加本笔之后的边界点数
        required = boundary[i + 1]
        if required:
            nxt = {s: k for s, k in nxt.items() if _passes(s, required)}
            if not nxt and earliest_failed is None:
                earliest_failed = i + 1
        F[i + 1] = nxt

    if not F[n]:
        if earliest_failed is None:  # 理论上不会发生，留作防御
            return {
                "feasible": False,
                "total_records": n,
                "failed_headcount": None,
                "failed_headcounts_at_boundary": None,
                "message": "无可行方案",
            }
        failed_list = _hcs_at(indexed_hc, earliest_failed)
        first = failed_list[0]
        detail = ", ".join(
            f"第 {x['ordinal']} 次 {x['hall']}={x['count']}" for x in failed_list
        )
        return {
            "feasible": False,
            "total_records": n,
            "failed_headcount": first,
            "failed_headcounts_at_boundary": failed_list,
            "message": (
                f"第 {first['ordinal']} 次人工点数起无法同时对上"
                f"（第 {first['after_record']} 笔刷卡后的清点：{detail}）"
            ),
        }

    best = max(F[n].values())

    # ---------- 后向 DP ----------
    # B[i][state]：第 i 笔之后处于 state，到序列结束最多还能保留几笔。
    B: list[dict[tuple[int, ...], int]] = [dict() for _ in range(n + 1)]
    for state, kept in F[n].items():
        B[n][state] = 0
    for i in range(n - 1, -1, -1):
        delta = data.deltas[i]
        required = boundary[i + 1]
        bi: dict[tuple[int, ...], int] = {}
        # 本层状态来自 F[i]（已通过 boundary[i]），其决定后的状态必须通过 boundary[i+1]
        for state in F[i]:
            best_suffix: Optional[int] = None
            # 剔除第 i+1 笔
            if _passes(state, required) and state in B[i + 1]:
                best_suffix = B[i + 1][state]
            # 保留第 i+1 笔
            new_state = _add_delta(state, delta)
            if all(v >= 0 for v in new_state) and _passes(new_state, required):
                cand = B[i + 1].get(new_state)
                if cand is not None:
                    v = cand + 1
                    if best_suffix is None or v > best_suffix:
                        best_suffix = v
            if best_suffix is not None:
                bi[state] = best_suffix
        B[i] = bi

    # ---------- 逐笔分类 ----------
    always_removed, optional_removed, always_kept = [], [], []
    for i in range(n):  # 第 i+1 笔
        rid = data.record_ids[i]
        delta = data.deltas[i]
        required = boundary[i + 1]
        retainable = False
        removable = False
        for state, kept in F[i].items():
            # 该记录能否进入某个最优方案（保留）
            new_state = _add_delta(state, delta)
            if (
                all(v >= 0 for v in new_state)
                and _passes(new_state, required)
                and B[i + 1].get(new_state) is not None
                and kept + 1 + B[i + 1][new_state] == best
            ):
                retainable = True
            # 该记录能否在某个最优方案中被剔除
            # 剔除后状态不变，对应后缀最优值在 B[i+1]（B[i] 已含本笔决策，不可用）
            if (
                _passes(state, required)
                and B[i + 1].get(state) is not None
                and kept + B[i + 1][state] == best
            ):
                removable = True
            if retainable and removable:
                break
        if not retainable:
            always_removed.append(rid)
        elif removable:
            optional_removed.append(rid)
        else:
            always_kept.append(rid)

    # ---------- 构造一份具体最优方案（贪心：能留就留）----------
    chosen_kept, chosen_removed = [], []
    state = start
    for i in range(n):
        rid = data.record_ids[i]
        delta = data.deltas[i]
        required = boundary[i + 1]
        new_state = _add_delta(state, delta)
        if (
            all(v >= 0 for v in new_state)
            and _passes(new_state, required)
            and B[i + 1].get(new_state) is not None
            and F[i][state] + 1 + B[i + 1][new_state] == best
        ):
            chosen_kept.append(rid)
            state = new_state
        else:
            chosen_removed.append(rid)
            # 剔除后状态不变；它必能通过边界，否则该 state 不会出现在 F[i+1]
    # 校验构造结果
    assert len(chosen_kept) == best and len(chosen_removed) == n - best
    _verify_plan(data, start, chosen_kept, boundary)

    return {
        "feasible": True,
        "total_records": n,
        "max_kept": best,
        "min_removed": n - best,
        "always_removed": always_removed,
        "optional_removed": optional_removed,
        "always_kept": always_kept,
        "example_optimal_plan": {
            "kept": chosen_kept,
            "removed": chosen_removed,
        },
    }


def _hcs_at(headcounts: list[dict], boundary_idx: int) -> list[dict]:
    """返回该边界上的全部点数（按输入次序），并标注各自是第几次点数。"""
    return [
        {
            "ordinal": ordinal,
            "after_record": hc["after_record"],
            "hall": hc["hall"],
            "count": hc["count"],
        }
        for ordinal, hc in enumerate(headcounts, start=1)
        if hc["after_record"] == boundary_idx
    ]


def _verify_plan(
    data: SolveInput,
    start: tuple[int, ...],
    kept_ids: list,
    boundary: list[dict[int, int]],
) -> None:
    """对构造出的方案做一次独立模拟校验（人数非负 + 点数全对上）。"""
    state = start
    assert _passes(state, boundary[0])
    kept_set = set(kept_ids)
    for i in range(len(data.deltas)):
        if data.record_ids[i] in kept_set:
            state = _add_delta(state, data.deltas[i])
            assert all(v >= 0 for v in state), "方案导致厅内人数为负"
        assert _passes(state, boundary[i + 1]), "方案未通过人工点数"
