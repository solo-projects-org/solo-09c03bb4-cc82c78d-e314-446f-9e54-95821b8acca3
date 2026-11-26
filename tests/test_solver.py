"""手工设计的对照场景与随机差分测试。"""

from __future__ import annotations

import random

from fastapi.testclient import TestClient

from app.main import app
from app.solver import OUT, solve
from tests.brute import brute_force

client = TestClient(app)


# ---------- 场景 1：全部保留即可，点数全对上 ----------
SCENARIO_BASIC = {
    "halls": ["A", "B"],
    "initial": {"A": 2, "B": 1},
    "doors": [
        {"name": "D1", "connects": ["A", "B"]},
        {"name": "D2", "connects": [OUT, "A"]},
    ],
    "records": [
        {"id": "r1", "door": "D1", "from": "A", "to": "B"},
        {"id": "r2", "door": "D2", "from": OUT, "to": "A"},
        {"id": "r3", "door": "D2", "from": "A", "to": OUT},
    ],
    "headcounts": [
        {"after_record": 1, "hall": "A", "count": 1},
        {"after_record": 3, "hall": "A", "count": 1},
        {"after_record": 3, "hall": "B", "count": 2},
    ],
}

# ---------- 场景 2：两笔都把人往外刷，只能留一笔；两个最优方案 ----------
SCENARIO_TIE = {
    "halls": ["A"],
    "initial": {"A": 1},
    "doors": [{"name": "D1", "connects": [OUT, "A"]}],
    "records": [
        {"id": 1, "door": "D1", "from": "A", "to": OUT},
        {"id": 2, "door": "D1", "from": "A", "to": OUT},
    ],
    "headcounts": [{"after_record": 2, "hall": "A", "count": 0}],
}

# ---------- 场景 3：第一笔物理上不可能保留（无源可出），必剔 ----------
SCENARIO_FORCED = {
    "halls": ["A"],
    "initial": {"A": 0},
    "doors": [{"name": "D1", "connects": [OUT, "A"]}],
    "records": [
        {"id": "x1", "door": "D1", "from": "A", "to": OUT},
        {"id": "x2", "door": "D1", "from": OUT, "to": "A"},
        {"id": "x3", "door": "D1", "from": "A", "to": OUT},
    ],
    "headcounts": [{"after_record": 3, "hall": "A", "count": 0}],
}

# ---------- 场景 4：第 1 次点数（第 0 笔后）就不可能对上 ----------
SCENARIO_FAIL_EARLY = {
    "halls": ["A"],
    "initial": {"A": 3},
    "doors": [{"name": "D1", "connects": [OUT, "A"]}],
    "records": [{"door": "D1", "from": OUT, "to": "A"}],
    "headcounts": [
        {"after_record": 0, "hall": "A", "count": 5},
        {"after_record": 1, "hall": "A", "count": 4},
    ],
}

# ---------- 场景 5：第 2 次点数起无法对上（前 1 次可以） ----------
SCENARIO_FAIL_LATER = {
    "halls": ["A"],
    "initial": {"A": 1},
    "doors": [{"name": "D1", "connects": [OUT, "A"]}],
    "records": [
        {"door": "D1", "from": "A", "to": OUT},      # 1: A 1->0
        {"door": "D1", "from": "A", "to": OUT},      # 2: 会变负
        {"door": "D1", "from": OUT, "to": "A"},      # 3
    ],
    "headcounts": [
        {"after_record": 1, "hall": "A", "count": 0},   # 第 1 次，可满足
        {"after_record": 3, "hall": "A", "count": 99},  # 第 2 次，绝无可能
    ],
}

# ---------- 场景 6：两个最优方案，r2 必留 ----------
SCENARIO_MIXED = {
    "halls": ["A"],
    "initial": {"A": 1},
    "doors": [{"name": "D1", "connects": [OUT, "A"]}],
    "records": [
        {"id": "r1", "door": "D1", "from": "A", "to": OUT},
        {"id": "r2", "door": "D1", "from": OUT, "to": "A"},
        {"id": "r3", "door": "D1", "from": "A", "to": OUT},
    ],
    "headcounts": [{"after_record": 3, "hall": "A", "count": 1}],
}


def test_scenario_basic():
    r = solve(SCENARIO_BASIC)
    assert r["feasible"]
    assert r["min_removed"] == 0
    assert r["max_kept"] == 3
    assert r["always_removed"] == [] and r["optional_removed"] == []
    assert r["always_kept"] == ["r1", "r2", "r3"]
    assert r["example_optimal_plan"]["removed"] == []


def test_scenario_tie():
    r = solve(SCENARIO_TIE)
    assert r["feasible"]
    assert r["min_removed"] == 1
    assert r["always_removed"] == []
    assert sorted(r["optional_removed"]) == [1, 2]
    assert r["always_kept"] == []
    assert len(r["example_optimal_plan"]["removed"]) == 1


def test_scenario_forced():
    # 保留序列必须是 [x2, x3]（先入后出，A 始终非负且终点为 0），
    # 任何其它组合都无法同时满足非负与终点点数，故 x1 必剔、x2/x3 必留。
    r = solve(SCENARIO_FORCED)
    b = brute_force(SCENARIO_FORCED)
    assert r["feasible"]
    assert r["min_removed"] == 1
    assert r["always_removed"] == ["x1"]
    assert r["optional_removed"] == []
    assert sorted(r["always_kept"]) == ["x2", "x3"]
    _assert_matches_brute(r, b)


def test_scenario_fail_early():
    r = solve(SCENARIO_FAIL_EARLY)
    assert not r["feasible"]
    # 第 0 笔后的初始清点是全部点数中的第 1 次，且与起始人数 3 直接冲突
    assert r["failed_headcount"]["ordinal"] == 1
    assert r["failed_headcount"]["after_record"] == 0


def test_fail_later_reports_ordinal_not_overwritten_by_earlier_boundary():
    # 回归：边界 0 已空时不能被后续空层覆盖“最早失败点数”
    r = solve(SCENARIO_FAIL_EARLY)
    assert r["failed_headcount"]["count"] == 5


def test_scenario_fail_later():
    r = solve(SCENARIO_FAIL_LATER)
    assert not r["feasible"]
    assert r["failed_headcount"]["ordinal"] == 2
    assert r["failed_headcount"]["after_record"] == 3
    assert r["failed_headcount"]["hall"] == "A"


def test_scenario_mixed():
    r = solve(SCENARIO_MIXED)
    b = brute_force(SCENARIO_MIXED)
    assert r["feasible"]
    # 两个最优方案：剔 r1（留 r2,r3）或剔 r3（留 r1,r2），r2 在两个方案中都保留
    assert r["min_removed"] == 1
    assert r["always_removed"] == []
    assert sorted(r["optional_removed"]) == ["r1", "r3"]
    assert r["always_kept"] == ["r2"]
    _assert_matches_brute(r, b)


def test_api_endpoint_ok():
    resp = client.post("/solve", json=SCENARIO_TIE)
    assert resp.status_code == 200
    body = resp.json()
    assert body["feasible"] and body["min_removed"] == 1
    assert sorted(body["optional_removed"]) == [1, 2]
    # 给出的示例方案确实是最优方案
    assert len(body["example_optimal_plan"]["kept"]) == body["max_kept"]


def test_api_endpoint_infeasible():
    resp = client.post("/solve", json=SCENARIO_FAIL_LATER)
    assert resp.status_code == 200
    body = resp.json()
    assert body["feasible"] is False
    assert body["failed_headcount"]["ordinal"] == 2


def test_api_validation_errors():
    bad = {**SCENARIO_BASIC, "halls": ["A", "A"]}
    assert client.post("/solve", json=bad).status_code == 422

    bad_door = {
        "halls": ["A"],
        "initial": {"A": 0},
        "doors": [{"name": "D1", "connects": [OUT, "A"]}],
        "records": [{"door": "D1", "from": "A", "to": "ZZ"}],
        "headcounts": [],
    }
    assert client.post("/solve", json=bad_door).status_code == 422


def test_health():
    assert client.get("/health").json() == {"status": "ok"}


# ---------- 随机差分测试：DP 结果与暴力枚举逐字段一致 ----------
def _random_payload(rng: random.Random) -> dict:
    hall_names = ["A", "B", "C"][: rng.randint(1, 3)]
    doors = []
    locs = hall_names + [OUT]
    door_names = ["D1", "D2", "D3"]
    for name in door_names[: rng.randint(1, 3)]:
        a, b = rng.sample(locs, 2)
        doors.append({"name": name, "connects": [a, b]})
    n = rng.randint(0, 9)
    records = []
    for i in range(1, n + 1):
        d = rng.choice(doors)
        a, b = d["connects"]
        if rng.random() < 0.5:
            frm, to = a, b
        else:
            frm, to = b, a
        records.append({"id": f"e{i}", "door": d["name"], "from": frm, "to": to})
    headcounts = []
    seen_hc = set()
    for _ in range(rng.randint(0, 2)):
        ar = rng.randint(0, n)
        hall = rng.choice(hall_names)
        if (ar, hall) in seen_hc:
            continue
        seen_hc.add((ar, hall))
        headcounts.append(
            {"after_record": ar, "hall": hall, "count": rng.randint(0, 4)}
        )
    return {
        "halls": hall_names,
        "initial": {h: rng.randint(0, 3) for h in hall_names},
        "doors": doors,
        "records": records,
        "headcounts": headcounts,
    }


def _assert_matches_brute(got: dict, expected: dict) -> None:
    assert got["feasible"] == expected["feasible"]
    if not expected["feasible"]:
        return
    assert got["max_kept"] == expected["max_kept"]
    assert got["min_removed"] == expected["min_removed"]
    assert sorted(got["always_removed"], key=str) == sorted(
        expected["always_removed"], key=str
    )
    assert sorted(got["optional_removed"], key=str) == sorted(
        expected["optional_removed"], key=str
    )
    assert sorted(got["always_kept"], key=str) == sorted(
        expected["always_kept"], key=str
    )
    # 三类划分必须互不相交且覆盖全部记录
    bucket = (
        [str(x) for x in got["always_removed"]]
        + [str(x) for x in got["optional_removed"]]
        + [str(x) for x in got["always_kept"]]
    )
    assert len(bucket) == got["total_records"]
    assert len(set(bucket)) == got["total_records"]


def test_randomized_against_brute_force():
    rng = random.Random(20261126)
    feasible_cases = infeasible_cases = 0
    for _ in range(1500):
        payload = _random_payload(rng)
        got = solve(payload)
        expected = brute_force(payload)
        _assert_matches_brute(got, expected)
        if got["feasible"]:
            feasible_cases += 1
        else:
            infeasible_cases += 1
    # 确认随机样本两类情形都覆盖到了
    assert feasible_cases > 0 and infeasible_cases > 0


def test_max_size_40_runs_fast():
    """40 笔上限下的性能冒烟测试。"""
    rng = random.Random(7)
    payload = _random_payload(rng)
    while len(payload["records"]) < 40:
        d = rng.choice(payload["doors"])
        a, b = d["connects"]
        i = len(payload["records"]) + 1
        frm, to = (a, b) if rng.random() < 0.5 else (b, a)
        payload["records"].append(
            {"id": f"big{i}", "door": d["name"], "from": frm, "to": to}
        )
    import time

    t0 = time.perf_counter()
    r = solve(payload)
    elapsed = time.perf_counter() - t0
    assert r["feasible"] in (True, False)
    assert elapsed < 5.0


# ---------- 边界情形 ----------
def test_empty_records_with_matching_headcount():
    payload = {
        "halls": ["A"],
        "initial": {"A": 2},
        "doors": [],
        "records": [],
        "headcounts": [{"after_record": 0, "hall": "A", "count": 2}],
    }
    r = solve(payload)
    assert r["feasible"] and r["min_removed"] == 0
    assert r["always_kept"] == [] and r["total_records"] == 0


def test_empty_records_conflicting_headcount():
    payload = {
        "halls": ["A"],
        "initial": {"A": 2},
        "doors": [],
        "records": [],
        "headcounts": [{"after_record": 0, "hall": "A", "count": 3}],
    }
    r = solve(payload)
    assert not r["feasible"]
    assert r["failed_headcount"]["ordinal"] == 1


def test_outside_not_counted():
    # OUT 之间不可能有门；这里验证 OUT 侧完全不记账，A 只受本厅出入影响
    payload = {
        "halls": ["A", "B"],
        "initial": {"A": 1, "B": 0},
        "doors": [
            {"name": "D1", "connects": [OUT, "A"]},
            {"name": "D2", "connects": ["A", "B"]},
        ],
        "records": [
            {"id": "a", "door": "D1", "from": "A", "to": OUT},
            {"id": "b", "door": "D1", "from": OUT, "to": "A"},
            {"id": "c", "door": "D2", "from": "A", "to": "B"},
        ],
        "headcounts": [
            {"after_record": 3, "hall": "A", "count": 0},
            {"after_record": 3, "hall": "B", "count": 1},
        ],
    }
    # 全保留模拟：A:1-1+1-1=0，B:0+1=1，全部对上，零剔除
    r = solve(payload)
    assert r["feasible"] and r["min_removed"] == 0
    _assert_matches_brute(r, brute_force(payload))


def test_mixed_string_and_int_record_ids():
    payload = {
        "halls": ["A"],
        "initial": {"A": 0},
        "doors": [{"name": "D1", "connects": [OUT, "A"]}],
        "records": [
            {"id": "evt-7", "door": "D1", "from": "A", "to": OUT},
            {"door": "D1", "from": OUT, "to": "A"},  # 缺省 id -> 2
        ],
        "headcounts": [{"after_record": 2, "hall": "A", "count": 1}],
    }
    # 第 1 笔（evt-7，空厅外出）任何方案都不能留；第 2 笔把 A 变 1，与点数对上
    r = solve(payload)
    assert r["feasible"]
    assert r["always_removed"] == ["evt-7"]
    assert r["always_kept"] == [2]
    _assert_matches_brute(r, brute_force(payload))


def test_no_headcounts_longest_feasible_subsequence():
    # 无点数时，唯一约束是非负；空厅连刷两笔外出，最多留一笔
    payload = {
        "halls": ["A"],
        "initial": {"A": 0},
        "doors": [{"name": "D1", "connects": [OUT, "A"]}],
        "records": [
            {"id": 1, "door": "D1", "from": "A", "to": OUT},
            {"id": 2, "door": "D1", "from": "A", "to": OUT},
            {"id": 3, "door": "D1", "from": OUT, "to": "A"},
        ],
        "headcounts": [],
    }
    r = solve(payload)
    _assert_matches_brute(r, brute_force(payload))
    assert r["feasible"] and r["max_kept"] == 1


def test_two_halls_headcount_same_boundary_both_must_hold():
    payload = {
        "halls": ["A", "B"],
        "initial": {"A": 1, "B": 1},
        "doors": [{"name": "D1", "connects": ["A", "B"]}],
        "records": [{"door": "D1", "from": "A", "to": "B"}],
        "headcounts": [
            {"after_record": 1, "hall": "A", "count": 0},
            {"after_record": 1, "hall": "B", "count": 2},
        ],
    }
    r = solve(payload)
    assert r["feasible"] and r["max_kept"] == 1
    # 把 B 的点数改成对不上的值即无解；同一失败边界上的两条点数都要列出
    payload["headcounts"][1]["count"] = 9
    r2 = solve(payload)
    assert not r2["feasible"]
    assert r2["failed_headcount"]["ordinal"] == 1
    failed_at_boundary = r2["failed_headcounts_at_boundary"]
    assert [x["ordinal"] for x in failed_at_boundary] == [1, 2]
    assert [x["hall"] for x in failed_at_boundary] == ["A", "B"]


# ---------- 输入合法性 ----------
def test_input_validation_rules():
    from app.solver import ProblemError

    base = {
        "halls": ["A"],
        "initial": {"A": 1},
        "doors": [{"name": "D1", "connects": [OUT, "A"]}],
        "records": [],
        "headcounts": [],
    }
    bad = [
        ({**base, "initial": {"Z": 1}}, "未知展厅"),
        (
            {
                **base,
                "doors": [
                    {"name": "D1", "connects": [OUT, "A"]},
                    {"name": "D1", "connects": [OUT, "A"]},
                ],
            },
            "门名称重复",
        ),
        (
            {
                **base,
                "records": [
                    {"id": "k", "door": "D1", "from": OUT, "to": "A"},
                    {"id": "k", "door": "D1", "from": "A", "to": OUT},
                ],
            },
            "记录号重复",
        ),
        (
            {
                **base,
                "records": [
                    {"id": 2, "door": "D1", "from": OUT, "to": "A"},
                    {"door": "D1", "from": "A", "to": OUT},
                ],
            },
            "缺省序号撞号",
        ),
        (
            {**base, "initial": {"A": -1}},
            "非负整数",
        ),
    ]
    for payload, hint in bad:
        try:
            solve(payload)
            raise AssertionError(f"应当拒绝：{hint}")
        except ProblemError as e:
            assert hint in str(e) or (hint == "缺省序号撞号" and "重复" in str(e))
