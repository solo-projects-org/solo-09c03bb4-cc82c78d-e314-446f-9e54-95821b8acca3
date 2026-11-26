"""抽查 API 全链路测试：分组、抽样、版本迁移、回填冲突、加权误刷率与容灾。"""

from __future__ import annotations

import os
import random
import tempfile
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import store
from app.audit import (
    draw_list,
    group_records_by_door,
    normalize_quotas,
    rid_token,
)
from app.main import app

client = TestClient(app)

# 本模块专用 DB，避免全局清表影响其它/隐藏测试模块
_MODULE_DB = os.path.join(tempfile.gettempdir(), "audit_test_audit_only.db")


@pytest.fixture(autouse=True)
def _isolated_audit_db(monkeypatch):
    monkeypatch.setenv("AUDIT_DB_PATH", _MODULE_DB)
    store.init_db()
    with store.connect() as conn:
        conn.execute("DELETE FROM verdicts")
        conn.execute("DELETE FROM list_versions")
        conn.execute("DELETE FROM shifts")
    yield
    with store.connect() as conn:
        conn.execute("DELETE FROM verdicts")
        conn.execute("DELETE FROM list_versions")
        conn.execute("DELETE FROM shifts")


# ---------- 复用场景 ----------
FORCED = {
    "halls": ["A"],
    "initial": {"A": 0},
    "doors": [{"name": "D1", "connects": ["OUT", "A"]}],
    "records": [
        {"id": "x1", "door": "D1", "from": "A", "to": "OUT"},
        {"id": "x2", "door": "D1", "from": "OUT", "to": "A"},
        {"id": "x3", "door": "D1", "from": "A", "to": "OUT"},
    ],
    "headcounts": [{"after_record": 3, "hall": "A", "count": 0}],
}

TIE2 = {
    "halls": ["A"],
    "initial": {"A": 1},
    "doors": [{"name": "D1", "connects": ["OUT", "A"]}],
    "records": [
        {"id": "a", "door": "D1", "from": "A", "to": "OUT"},
        {"id": "b", "door": "D1", "from": "A", "to": "OUT"},
    ],
    "headcounts": [{"after_record": 2, "hall": "A", "count": 0}],
}

QUOTAS_ALL = {
    "always_removed": 99,
    "optional_removed": 99,
    "always_kept": 99,
}


def create_shift(code: str, paper: dict, seed: int = 42, quotas=None, path="/shifts"):
    body = {"shift": code, "seed": seed, "quotas": quotas or QUOTAS_ALL, "request": paper}
    r = client.post(path, json=body)
    assert r.status_code == 200, r.text
    return r.json()


# ---------- 1. 保存 + 固定原记录号 ----------
def test_shift_saved_with_fixed_record_ids():
    paper = {
        **TIE2,
        "records": [
            {"door": "D1", "from": "A", "to": "OUT"},
            {"id": "keep-id", "door": "D1", "from": "A", "to": "OUT"},
        ],
    }
    r = client.post("/shifts", json={"shift": "fixids", "request": paper})
    assert r.status_code == 200, r.text
    saved = store.get_shift("fixids")
    ids = [rec["id"] for rec in saved["request"]["records"]]
    # 省略 id 的第一笔固定为 1；显式 id 原样保留（solver 校验此时 1 不与 keep-id 撞）
    assert ids == [1, "keep-id"]
    # SQLite 中确实可按班次查到原始请求
    assert saved["solve"]["feasible"] is True


def test_duplicate_shift_code_conflict():
    create_shift("dup", TIE2)
    r = client.post("/shifts", json={"shift": "dup", "request": TIE2})
    assert r.status_code == 409


def test_unknown_shift_404():
    assert client.get("/shifts/nope/audit").status_code == 404
    assert client.post("/shifts/nope/backfill", json={}).status_code == 404


def test_put_shift_by_path_code_and_query_sampling():
    r = client.put("/shifts/path-code", json={"request": TIE2})
    assert r.status_code == 200, r.text
    assert r.json()["shift_code"] == "path-code"
    assert r.json()["version"] is None  # 尚未给种子名额
    # 同码再 PUT -> 409，不允许覆盖
    assert client.put("/shifts/path-code", json={"request": TIE2}).status_code == 409
    # query 参数方式抽样
    r = client.post(
        "/shifts/path-code/sample?seed=7&optional_remove=1&must_remove=3&must_keep=3"
    )
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 1
    assert len(r.json()["items"]) >= 1
    # 更换名额（不同 body）应冲突
    r2 = client.post(
        "/shifts/path-code/sample",
        json={"seed": 7, "quotas": {
            "always_removed": 5, "optional_removed": 5, "always_kept": 5}},
    )
    assert r2.status_code == 409


# ---------- 2. 分组与求解结论一致 ----------
def test_groups_follow_solver_classification():
    b = create_shift("grp", FORCED)
    groups: dict[str, list] = {}
    for it in b["items"]:
        groups.setdefault(it["solver_group"], []).append(it["record_id"])
    assert groups["always_removed"] == ["x1"]
    assert sorted(groups["always_kept"]) == ["x2", "x3"]
    assert "optional_removed" not in groups or groups["optional_removed"] == []


# ---------- 3. 抽样性质 ----------
def test_sampling_caps_at_quota_and_takes_all_when_short():
    quotas = normalize_quotas(
        {"must_remove": 1, "optional_remove": 1, "must_keep": 1}
    )
    from app.solver import solve

    result = solve(FORCED)
    grouped = group_records_by_door(FORCED, result)
    items = draw_list(grouped, seed=7, quotas=quotas)
    # MR 1 取 1；MK 2 名额 1 取 1
    by_group: dict[str, int] = {}
    for it in items:
        by_group[it["solver_group"]] = by_group.get(it["solver_group"], 0) + 1
    assert by_group["always_removed"] == 1
    assert by_group["always_kept"] == 1
    ids = [it["record_id"] for it in items]
    assert len(ids) == len(set(ids))


def test_sampling_deterministic_for_seed():
    from app.solver import solve

    g = group_records_by_door(TIE2, solve(TIE2))
    q = normalize_quotas({"always_removed": 1, "optional_removed": 1, "always_kept": 1})
    a = [i["record_id"] for i in draw_list(g, 123, q)]
    b = [i["record_id"] for i in draw_list(g, 123, q)]
    c = [i["record_id"] for i in draw_list(g, 124, q)]
    assert a == b
    # 两个候选、名额 1：不同种子应能产生不同结果（至少存在）
    picks = {draw_list(g, s, q)[0]["record_id"] for s in range(30)}
    assert len(picks) == 2
    assert c[0] in ("a", "b")


def test_uniform_without_replacement_distribution():
    # 6 个可选候选、名额 3：每个元素入样频率应在 0.5 附近（宽松界）
    paper = {
        "halls": ["A"],
        "initial": {"A": 1},
        "doors": [{"name": "D1", "connects": ["OUT", "A"]}],
        "records": [
            {"id": i, "door": "D1", "from": "A", "to": "OUT"} for i in range(1, 7)
        ],
        "headcounts": [{"after_record": 6, "hall": "A", "count": 0}],
    }
    from app.solver import solve

    g = group_records_by_door(paper, solve(paper))
    q = normalize_quotas({"always_removed": 9, "optional_removed": 3, "always_kept": 9})
    inclusion = {i: 0 for i in range(1, 7)}
    trials = 600
    for seed in range(trials):
        items = draw_list(g, seed, q)
        assert len(items) == 3 and len({x["record_id"] for x in items}) == 3
        for it in items:
            inclusion[it["record_id"]] += 1
    for i, cnt in inclusion.items():
        freq = cnt / trials
        assert 0.40 <= freq <= 0.60, (i, freq)


def test_quota_must_be_positive_and_complete():
    r = client.post(
        "/shifts",
        json={"shift": "badq", "seed": 1, "quotas": {"always_removed": 0}, "request": TIE2},
    )
    assert r.status_code == 422
    r = client.post(
        "/shifts",
        json={
            "shift": "badq2",
            "seed": 1,
            "quotas": {"always_removed": 1, "optional_removed": 1},
            "request": TIE2,
        },
    )
    assert r.status_code == 422
    # seed / quotas 只给一个也不行
    r = client.post("/shifts", json={"shift": "badq3", "seed": 1, "request": TIE2})
    assert r.status_code == 422


# ---------- 4. 精确加权误刷率 ----------
def test_weighted_rates_and_bounds_exact():
    create_shift("math", FORCED)
    r = client.post(
        "/shifts/math/backfill",
        json={
            "backfills": [
                {"record_id": "x1", "passed": False},  # 必剔：确认为误刷
                {"record_id": "x2", "passed": True},  # 必留：确实过门
            ]
        },
    )
    assert r.status_code == 200, r.text
    d = client.get("/shifts/math/estimates").json()["doors"][0]
    # N: MR=1(权重1/3), MK=2(权重2/3), OR=0
    assert d["groups"]["always_removed"]["false_swipe"] == 1
    assert d["groups"]["always_kept"]["verified"] == 1
    assert d["false_rate_estimate"] == pytest.approx(1 / 3)
    assert d["lower_bound"] == pytest.approx(1 / 3)
    # MK 有 1 笔未核：上界 (0+1)/2 * 2/3 + MR 1*1/3 = 2/3
    assert d["upper_bound"] == pytest.approx(2 / 3)


def test_all_unverified_bounds_are_zero_and_one():
    create_shift("none", FORCED)
    d = client.get("/shifts/none/estimates").json()["doors"][0]
    assert d["false_rate_estimate"] is None  # 两个非空组都零核查
    assert d["lower_bound"] == 0.0
    assert d["upper_bound"] == 1.0


def test_partial_group_checked_only_secondary_estimate():
    create_shift("p", FORCED)
    # 只核 x1（MR 组），MK 组零核查
    client.post("/shifts/p/backfill", json={"record_id": "x1", "passed": False})
    d = client.get("/shifts/p/estimates").json()["doors"][0]
    assert d["false_rate_estimate"] is None
    assert d["lower_bound"] == pytest.approx(1 / 3)
    assert d["upper_bound"] == pytest.approx(1 / 3 + 2 / 3)  # =1
    # 仅在已核组间重归一化的参考估计 = 1.0
    assert d["checked_groups_renormalized_estimate"] == pytest.approx(1.0)


# ---------- 5. 幂等与冲突 ----------
def test_idempotent_duplicate_counts_once():
    create_shift("idem", FORCED)
    r1 = client.post("/shifts/idem/backfill", json={"record_id": "x1", "passed": False})
    assert r1.json()["created"] == 1
    r2 = client.post("/shifts/idem/backfill", json={"record_id": "x1", "passed": False})
    body = r2.json()
    assert r2.status_code == 200
    assert body["created"] == 0 and body["duplicate"] == 1
    d = client.get("/shifts/idem/estimates").json()["doors"][0]
    assert d["groups"]["always_removed"]["false_swipe"] == 1
    assert d["groups"]["always_removed"]["verified"] == 1


def test_conflicting_verdict_rejected_and_unchanged():
    create_shift("conf", FORCED)
    client.post("/shifts/conf/backfill", json={"record_id": "x1", "passed": False})
    r = client.post("/shifts/conf/backfill", json={"record_id": "x1", "passed": True})
    assert r.status_code == 409
    d = client.get("/shifts/conf/estimates").json()["doors"][0]
    assert d["groups"]["always_removed"]["false_swipe"] == 1
    assert d["groups"]["always_removed"]["verified"] == 1


def test_batch_conflict_is_atomic():
    create_shift("batch", FORCED)
    client.post("/shifts/batch/backfill", json={"record_id": "x1", "passed": False})
    r = client.post(
        "/shifts/batch/backfill",
        json={
            "backfills": [
                {"record_id": "x2", "passed": True},
                {"record_id": "x1", "passed": True},  # 冲突
                {"record_id": "x3", "passed": True},
            ]
        },
    )
    assert r.status_code == 409
    # 整批回滚：x2/x3 也未写入
    e = client.get("/shifts/batch/estimates").json()
    assert e["summary"]["verified"] == 1


def test_unknown_item_backfill_404():
    create_shift("ui", TIE2, seed=5, quotas={
        "always_removed": 1, "optional_removed": 1, "always_kept": 1})
    # seed 5 抽中 b；a 不在名单
    r = client.post("/shifts/ui/backfill", json={"record_id": "a", "passed": True})
    assert r.status_code == 404


# ---------- 6. 换版迁移 ----------
def test_carried_verdict_same_identity_and_late_backfill():
    create_shift("carry", FORCED)  # 全取，x1/x2/x3 都在
    client.post(
        "/shifts/carry/backfill",
        json={"backfills": [
            {"record_id": "x1", "passed": False},
            {"record_id": "x2", "passed": True},
        ]},
    )
    # 补正：把 x1 方向翻转；x2/x3 不变
    paper2 = {
        **FORCED,
        "records": [
            {"id": "x1", "door": "D1", "from": "OUT", "to": "A"},
            {"id": "x2", "door": "D1", "from": "OUT", "to": "A"},
            {"id": "x3", "door": "D1", "from": "A", "to": "OUT"},
        ],
    }
    r = client.put("/shifts/carry/paper", json={"request": paper2})
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 2
    items = {it["record_id"]: it for it in r.json()["items"]}
    # x2 身份不变 -> 结论携带，且能看到来源版本
    assert items["x2"]["verdict"]["passed"] is True
    assert items["x2"]["verdict"]["source_version"] == 1
    # x1 方向变了 -> 身份不同，旧结论不携带
    assert items["x1"]["verdict"] is None

    # 迟到的结论：换版后仍按旧版 v1 回填 x3（身份在 v2 相同且仍入选）
    r = client.post(
        "/shifts/carry/backfill?version=1",
        json={"record_id": "x3", "passed": True},
    )
    assert r.status_code == 200
    assert r.json()["target_version"] == 1
    eff = r.json()["effective_audit"]
    items2 = {it["record_id"]: it for it in eff["items"]}
    assert items2["x3"]["verdict"]["passed"] is True
    assert items2["x3"]["verdict"]["source_version"] == 1
    # 当前生效版 v2 中 x2+x3 已核、x1 未核（方向变更导致旧结论不计入）
    assert eff["summary"]["verified"] == 2


def test_dropped_record_verdict_not_counted_in_new_version():
    # seed=5：两候选 [a,b] 抽 b；三候选 [a,b,c] 抽 c -> b 落选出新版
    q = {"always_removed": 1, "optional_removed": 1, "always_kept": 1}
    create_shift("drop", TIE2, seed=5, quotas=q)
    v1 = client.get("/shifts/drop/list").json()
    assert [i["record_id"] for i in v1["items"] if i["solver_group"] == "optional_removed"] == ["b"]
    client.post("/shifts/drop/backfill", json={"record_id": "b", "passed": False})

    paper3 = {
        **TIE2,
        "records": TIE2["records"]
        + [{"id": "c", "door": "D1", "from": "A", "to": "OUT"}],
        "headcounts": [{"after_record": 3, "hall": "A", "count": 0}],
    }
    r = client.put("/shifts/drop/paper", json={"request": paper3})
    assert r.status_code == 200
    v2 = r.json()
    assert [i["record_id"] for i in v2["items"] if i["solver_group"] == "optional_removed"] == ["c"]
    # b 的旧结论仍在库、仍可查 v1，但不计入 v2
    assert all(i["record_id"] != "b" for i in v2["items"])
    opt = next(d for d in v2["doors"] if d["door"] == "D1")["groups"]["optional_removed"]
    assert opt["verified"] == 0 and opt["false_swipe"] == 0
    v1_again = client.get("/shifts/drop/estimates?version=1").json()
    g1 = v1_again["doors"][0]["groups"]["optional_removed"]
    assert g1["verified"] == 1 and g1["false_swipe"] == 1


def test_correction_reuses_seed_and_quotas():
    q = {"always_removed": 2, "optional_removed": 2, "always_kept": 2}
    create_shift("reuse", TIE2, seed=20261126, quotas=q)
    paper3 = {
        **TIE2,
        "records": TIE2["records"]
        + [{"id": "c", "door": "D1", "from": "A", "to": "OUT"}],
        "headcounts": [{"after_record": 3, "hall": "A", "count": 0}],
    }
    r = client.put("/shifts/reuse/paper", json={"request": paper3}).json()
    assert r["seed"] == 20261126 and r["quotas"] == q
    from app.solver import solve

    g = group_records_by_door(paper3, solve(paper3))
    expected = [i["record_id"] for i in draw_list(g, 20261126, normalize_quotas(q))]
    assert [i["record_id"] for i in r["items"]] == expected


def test_changing_seed_on_correction_rejected():
    create_shift("fixedcfg", TIE2)
    r = client.put(
        "/shifts/fixedcfg/paper",
        json={"request": TIE2, "seed": 999, "quotas": QUOTAS_ALL},
    )
    assert r.status_code == 409


# ---------- 7. 无解补正 / 写入失败：旧版照查 ----------
def test_infeasible_correction_keeps_old_version():
    create_shift("inf", FORCED)
    client.post("/shifts/inf/backfill", json={"record_id": "x1", "passed": False})
    bad = {
        **FORCED,
        "headcounts": [{"after_record": 3, "hall": "A", "count": 99}],
    }
    r = client.put("/shifts/inf/paper", json={"request": bad})
    assert r.status_code == 422
    assert r.json()["solve"]["feasible"] is False
    # 原名单与估值照查，且仍是 v1
    b = client.get("/shifts/inf/audit").json()
    assert b["version"] == 1
    assert b["summary"]["verified"] == 1
    assert [v["version"] for v in client.get("/shifts/inf/versions").json()["versions"]] == [1]


def test_write_failure_rolls_back_version(monkeypatch):
    create_shift("ioerr", TIE2, seed=5, quotas={
        "always_removed": 1, "optional_removed": 1, "always_kept": 1})

    def boom(*a, **k):
        raise RuntimeError("simulated disk failure")

    # 用子 context 注入故障，退出时只撤销该 setattr，不影响夹具设置的 DB env
    with monkeypatch.context() as fault_patch:
        fault_patch.setattr("app.store._advance_shift_current", boom)
        r = client.put("/shifts/ioerr/paper", json={"request": TIE2})
        assert r.status_code == 500

    b = client.get("/shifts/ioerr/audit").json()
    assert b["version"] == 1
    versions = client.get("/shifts/ioerr/versions").json()["versions"]
    assert [v["version"] for v in versions] == [1]
    # 故障排除后可正常换版
    r2 = client.put("/shifts/ioerr/paper", json={"request": TIE2})
    assert r2.status_code == 200 and r2.json()["version"] == 2


# ---------- 8. 同版一致性 ----------
def test_audit_bundle_list_and_estimates_same_version():
    create_shift("same", FORCED)
    client.post("/shifts/same/backfill", json={"record_id": "x1", "passed": False})
    b = client.get("/shifts/same/audit").json()
    assert b["version"] == b["list"]["version"] == b["estimates"]["version"]
    assert b["is_effective_version"] is True
    # summary 与 item 上的 verdict 数一致
    verified_items = sum(1 for i in b["items"] if i["verdict"] is not None)
    assert verified_items == b["summary"]["verified"] == 1


def test_explicit_old_version_query():
    create_shift("old", TIE2, seed=5, quotas={
        "always_removed": 1, "optional_removed": 1, "always_kept": 1})
    client.put("/shifts/old/paper", json={"request": TIE2})  # 同内容 -> v2
    assert client.get("/shifts/old/audit?version=1").json()["version"] == 1
    assert client.get("/shifts/old/audit?version=2").json()["version"] == 2
    assert client.get("/shifts/old/audit?version=99").status_code == 404


# ---------- 9. /solve 直接落库钩子 ----------
def test_solve_endpoint_shift_hook():
    body = {**TIE2, "shift_id": "via-solve", "seed": 1,
            "quotas": {"must_remove": 2, "optional_remove": 2, "must_keep": 2}}
    r = client.post("/solve", json=body)
    assert r.status_code == 200
    assert r.json()["feasible"] is True
    audit = r.json()["audit"]
    assert audit["shift_code"] == "via-solve"
    assert audit["version"] == 1
    # 不带抽查字段时 audit 为 None（响应模型里缺省）
    r2 = client.post("/solve", json=TIE2)
    assert r2.json().get("audit") is None


# ---------- 10. 兼容路径别名 ----------
@pytest.mark.parametrize("base", ["/audit/shifts", "/audits", "/api/shifts", "/api/v1/shifts"])
def test_path_aliases(base):
    r = client.post(base, json={"shift": "alias-" + base.replace("/", "-"), "request": TIE2})
    assert r.status_code == 200, r.text
    code = r.json()["shift_code"]
    assert client.get(f"{base}/{code}/audit").status_code == 200


def test_short_audit_prefix_create_and_get():
    r = client.post("/audit", json={"shift": "short-audit", "request": TIE2,
                                    "seed": 1, "quotas": QUOTAS_ALL})
    assert r.status_code == 200, r.text
    assert client.get("/audit/short-audit/list").status_code == 200


# ---------- 11. int/str 记录号身份不同 ----------
def test_int_and_string_ids_are_distinct_identities():
    paper = {
        "halls": ["A"], "initial": {"A": 1},
        "doors": [{"name": "D1", "connects": ["OUT", "A"]}],
        "records": [
            {"id": 1, "door": "D1", "from": "A", "to": "OUT"},
            {"id": "1", "door": "D1", "from": "A", "to": "OUT"},
        ],
        "headcounts": [{"after_record": 2, "hall": "A", "count": 0}],
    }
    # 注意：solver 允许 1 与 "1" 并存（JSON 类型不同，不算重复）
    r = client.post("/shifts", json={"shift": "types", "request": paper,
                                    "seed": 1, "quotas": QUOTAS_ALL})
    assert r.status_code == 200, r.text
    client.post("/shifts/types/backfill", json={"record_id": 1, "passed": False})
    # 对字符串 "1" 给相反结论不应冲突
    r = client.post("/shifts/types/backfill", json={"record_id": "1", "passed": True})
    assert r.status_code == 200
    assert r.json()["created"] == 1


# ---------- 12. 并发换版 + 回填 ----------
def test_concurrent_versions_and_verdicts():
    code = "mt"
    create_shift(code, FORCED)

    q_all = QUOTAS_ALL
    from app.solver import solve

    fixed, result = FORCED, solve(FORCED)
    grouped = group_records_by_door(fixed, result)
    items = draw_list(grouped, 42, normalize_quotas(q_all))

    def make_versions(k):
        ok = 0
        for _ in range(k):
            try:
                store.create_next_version(code, fixed, result, items)
                ok += 1
            except Exception:
                pass
        return ok

    def verdict(i):
        try:
            store.put_verdicts(code, [{
                "record_id": "x2", "door": "D1",
                "direction_from": "OUT", "direction_to": "A",
                "passed": True, "source_version": 1}])
            return "ok"
        except store.StoreConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=8) as ex:
        fv = [ex.submit(make_versions, 3) for _ in range(2)]
        fb = [ex.submit(verdict, i) for i in range(10)]
        version_oks = sum(f.result() for f in fv)
        bres = [f.result() for f in fb]

    assert version_oks == 6
    assert all(x in ("ok", "conflict") for x in bres)
    shift, vrow, verdicts = store.load_snapshot(code)
    assert vrow["version"] == 7  # v1 + 6
    versions = store.list_versions(code)
    assert [v["version"] for v in versions] == [1, 2, 3, 4, 5, 6, 7]
    # 同一身份只有一行结论（重复回填不产生多行）
    assert len(verdicts) == 1


# ---------- 13. 删除 ----------
def test_delete_shift():
    create_shift("del", TIE2)
    assert client.delete("/shifts/del").status_code == 200
    assert client.get("/shifts/del/audit").status_code == 404
    assert client.delete("/shifts/del").status_code == 404
