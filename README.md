# 展馆门禁流水核对服务

刷卡过门但未实际通过的记录会让门禁流水与人工点数对不上。本服务接收各厅起始
人数、每扇门连接的两处位置（展厅或室外 `OUT`）、按先后排列的刷卡记录与人工
点数，计算**最少须剔除多少笔记录**才能让流水与全部点数同时对上，并给出：

- `always_removed`：**所有**最优方案都要剔除的原记录号；
- `optional_removed`：**仅部分**最优方案要剔除的原记录号；
- `always_kept`：所有最优方案都保留的记录（辅助信息）；
- `example_optimal_plan`：一份可直接核对的具体最优方案。
- 若不存在任何可行方案，返回从**第几次人工点数**起无法同时对上，并列出该失败
  边界上全部对不上的点数。

## 约束与规则

- 展厅 1~3 个；刷卡记录最多 40 笔；室外统一记作 `OUT`，人数不受约束、不记账。
- 每条记录含 `door`、`from`、`to`，方向必须与该门的两端一致。
- 保留的记录按**原方向、原次序**重放：出发点厅人数 -1、到达点厅人数 +1；
  任何展厅人数在任何时刻都不能跌到 0 以下。
- 人工点数可只清点一个厅，用 `after_record` 注明在第几笔刷卡**之后**清点
  （`0` 表示开门前的初始清点）。每次点数都必须恰好对上。
- 记录号 `id` 可省略，缺省按输入次序取 `1..n`；显式给出的记录号不得重复。

## 算法

按刷卡次序分层的 0/1 动态规划，状态为各厅当前人数（人数偏移有界，n≤40、
厅数≤3 时状态空间完全可控）：

- 前向 `F[i][state]`：处理完前 i 笔后处于 state 时最多保留几笔；
- 后向 `B[i][state]`：处理完前 i 笔后处于 state 时，到末尾最多还能保留几笔
  （含全部点数约束）；
- 对第 i+1 笔分别判断它能否被某个最优方案**保留**或**剔除**
  （保留走 `F[i]+1+B[i+1]`，剔除走 `F[i]+B[i+1]`，两条路径都要满足非负与
  边界点数），据此把记录划入必剔 / 可选剔除 / 必留三类；
- 再贪心构造一份具体最优方案，并在返回前独立重放校验（非负 + 全部点数）。

不可行时，前向 DP 第一个被清空的边界就是最早无法对上的点数位置。

## 目录结构

```
app/
  main.py      FastAPI 路由、请求/响应模型、输入校验
  solver.py    输入规整 + 前后向 DP 求解 + 方案独立校验
tests/
  brute.py     暴力枚举参照实现（2^n 全枚举）
  test_solver.py  场景测试 + 1500 组随机差分测试 + API 端到端测试
examples/      可直接试跑的请求与脚本
Dockerfile
docker-compose.yml
```

## 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 服务监听 http://localhost:8000
# 交互式文档：http://localhost:8000/docs
```

### 本地直接运行

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 试跑请求

服务启动后：

```bash
bash examples/try_requests.sh
```

或手动调用：

```bash
curl -X POST http://127.0.0.1:8000/solve \
  -H "Content-Type: application/json" \
  --data @examples/02_tie_optimal.json
```

请求体示例：

```json
{
  "halls": ["A"],
  "initial": {"A": 1},
  "doors": [{"name": "D1", "connects": ["OUT", "A"]}],
  "records": [
    {"id": 1, "door": "D1", "from": "A", "to": "OUT"},
    {"id": 2, "door": "D1", "from": "A", "to": "OUT"}
  ],
  "headcounts": [{"after_record": 2, "hall": "A", "count": 0}]
}
```

该例两笔记录只能留一笔（留任意一笔后 A 都为 0），最少剔除 1 笔，且两笔都只
在部分最优方案中被剔除：

```json
{
  "feasible": true,
  "total_records": 2,
  "max_kept": 1,
  "min_removed": 1,
  "always_removed": [],
  "optional_removed": [1, 2],
  "always_kept": [],
  "example_optimal_plan": {"kept": [1], "removed": [2]}
}
```

无解时（`examples/03_infeasible.json`）：

```json
{
  "feasible": false,
  "failed_headcount": {"ordinal": 2, "after_record": 3, "hall": "A", "count": 99},
  "failed_headcounts_at_boundary": [
    {"ordinal": 2, "after_record": 3, "hall": "A", "count": 99}
  ],
  "message": "第 2 次人工点数起无法同时对上（第 3 笔刷卡后的清点：第 2 次 A=99）"
}
```

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/solve` | 求解最小剔除方案；输入结构不合法返回 422 |

完整字段见 `/docs`（Swagger）或 `/openapi.json`。

## 实测结果

- 单元/场景/API 测试：`pytest tests/` 共 20 项全部通过；其中含 1500 组随机
  用例与暴力枚举（2^n 全枚举）的逐字段差分对账，可行/不可行两类情形均覆盖。
- 真实 uvicorn 进程下用 `examples/` 三个请求实测：可行零剔除、多最优方案
  分类、不可行定位均符合预期；`/docs`、`/openapi.json`、422 校验正常。
- 规模冒烟：3 厅 40 笔 + 3 次点数，求解耗时约 60 ms（点数边界会大幅裁剪
  可达状态，实际状态数很小）。

## 待办 / 后续可扩展

- 当前环境无 Docker daemon，`docker compose build` 未在本机实跑；Dockerfile
  与 compose 已按标准 python:3.11-slim 镜像编写并通过 YAML 解析校验，需在有
  Docker 的环境确认一次构建。
- 暂未做鉴权与限流；若对公网暴露，应加 API Key / 网关层限流。
- 记录号按 JSON 原值回显（整数或字符串均可），未限制其类型。
- 如未来厅数或记录数显著增大，可改用带计数的稀疏状态结构；当前规模无需优化。
