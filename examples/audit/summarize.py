#!/usr/bin/env python3
"""audit_demo.sh 的紧凑输出工具：把抽查 API 的 JSON 响应打印成中文摘要。

只使用标准库；用法：python3 summarize.py <response.json>
"""

from __future__ import annotations

import json
import sys

GROUP_CN = {
    "always_removed": "必剔",
    "optional_removed": "可选剔除",
    "always_kept": "必留",
}


def fmt(x):
    if x is None:
        return "  -  "
    return f"{x:.3f}"


def print_items(items):
    print("  名单（原记录号 | 门 | 方向 | 组 | 核查结论）:")
    for it in items:
        v = it.get("verdict")
        if not v:
            verdict = "未核"
        elif v["passed"]:
            verdict = "过门"
        else:
            verdict = "误刷(未过门)"
        carry = f" [来自v{v['source_version']}]" if v and v.get("source_version") else ""
        print(
            f"    {str(it['record_id']):>6} | {it['door']} | "
            f"{it['from']}->{it['to']} | {GROUP_CN.get(it['solver_group'], it['group'])} | "
            f"{verdict}{carry}"
        )


def print_doors(doors):
    for d in doors:
        print(
            f"  门 {d['door']}: 流水 {d['flow_total']} 笔 | "
            f"点估计 {fmt(d['false_rate_estimate'])} | "
            f"下界 {fmt(d['lower_bound'])} | 上界 {fmt(d['upper_bound'])}"
        )
        for g in ("always_removed", "optional_removed", "always_kept"):
            s = d["groups"][g]
            print(
                f"      {GROUP_CN[g]:<4} 总体 N={s['population']:<2} "
                f"抽 n={s['sampled']:<2} 已核 c={s['verified']:<2} "
                f"误刷 f={s['false_swipe']:<2} 权重 w={s['weight']:.3f} "
                f"组率={fmt(s['sample_false_rate'])} "
                f"区间=[{fmt(s['lower_rate'])},{fmt(s['upper_rate'])}]"
            )


def main(path: str) -> int:
    with open(path, "r", encoding="utf-8") as fh:
        d = json.load(fh)

    if "detail" in d:
        # 错误响应（404/409/422/500）
        print("  已退回/失败：", d.get("detail"))
        if isinstance(d.get("solve"), dict):
            s = d["solve"]
            print(f"  solver: feasible={s.get('feasible')} message={s.get('message')}")
        if "effective_version" in d:
            print("  当前生效版本仍为 v%s" % d["effective_version"])
        return 0

    if {"created", "duplicate"} <= set(d):
        print(
            f"  回填 {d['count']} 笔：新增 {d['created']}，"
            f"幂等重复 {d['duplicate']}；目标版本 v{d['target_version']}，"
            f"生效版本 v{d['effective_version']}"
        )
        for r in d.get("results", []):
            state = "过门" if r["passed"] else "误刷"
            print(
                f"    {r['status']:<9} {r['record_id']} ({r['door']} "
                f"{r['direction']['from']}->{r['direction']['to']}) -> {state}"
            )
        if d.get("effective_audit"):
            ea = d["effective_audit"]
            print(f"  当前生效版 v{ea['version']} 进度: {ea['summary']}")
        return 0

    if "items" in d and "doors" in d:
        print(
            f"  班次 {d['shift_code']} | 版本 v{d['version']} "
            f"(生效 v{d['effective_version']}, effective={d['is_effective_version']}) "
            f"| seed={d['seed']} quotas={d['quotas']}"
        )
        print("  进度:", d["summary"])
        print_items(d["items"])
        print_doors(d["doors"])
        return 0

    if "doors" in d:
        print(f"  版本 v{d.get('version')} 估计；进度 {d.get('summary')}")
        print_doors(d["doors"])
        return 0

    print(json.dumps(d, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
