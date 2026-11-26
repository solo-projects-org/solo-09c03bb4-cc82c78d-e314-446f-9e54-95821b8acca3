"""暴力枚举参照实现，用于小样本下与 DP 求解器逐字段对账。"""

from __future__ import annotations

from itertools import combinations

from app.solver import OUT, build_input


def _feasible(data, kept_positions: list[int]) -> bool:
    state = tuple(data.initial[h] for h in data.halls)
    n = len(data.deltas)
    hc_by_boundary: dict[int, dict[int, int]] = {i: {} for i in range(n + 1)}
    hall_index = {h: i for i, h in enumerate(data.halls)}
    for hc in data.headcounts:
        hc_by_boundary[hc["after_record"]][hall_index[hc["hall"]]] = hc["count"]

    def ok(s):
        return all(s[hi] == c for hi, c in hc_by_boundary[step].items())

    step = 0
    if not ok(state):
        return False
    for i in range(n):
        if i in kept_positions:
            state = tuple(s + d for s, d in zip(state, data.deltas[i]))
            if any(v < 0 for v in state):
                return False
        step = i + 1
        if not ok(state):
            return False
    return True


def brute_force(payload: dict) -> dict:
    data = build_input(payload)
    n = len(data.deltas)
    best_kept_sets: list[frozenset] = []
    best = -1
    for size in range(n, -1, -1):
        if size < best:
            break
        for combo in combinations(range(n), size):
            kept = frozenset(combo)
            if _feasible(data, list(combo)):
                if size > best:
                    best = size
                    best_kept_sets = [kept]
                elif size == best:
                    best_kept_sets.append(kept)
        if best >= 0 and size < best:
            break

    if best < 0:
        return {"feasible": False}

    ids = data.record_ids
    always_removed, optional_removed, always_kept = [], [], []
    for i in range(n):
        rid = ids[i]
        kept_in = [i in s for s in best_kept_sets]
        if not any(kept_in):
            always_removed.append(rid)
        elif all(kept_in):
            always_kept.append(rid)
        else:
            optional_removed.append(rid)
    return {
        "feasible": True,
        "max_kept": best,
        "min_removed": n - best,
        "always_removed": always_removed,
        "optional_removed": optional_removed,
        "always_kept": always_kept,
    }
