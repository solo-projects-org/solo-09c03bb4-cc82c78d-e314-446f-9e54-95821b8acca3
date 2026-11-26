# 展馆门禁流水核对 + 抽查误刷率估计服务

在原有「最少剔除笔数求解」服务之上，新增了**抽查 API**：按班次在 SQLite 保存
带固定原记录号的 `/solve` 底稿，把每扇门的刷卡按求解结论分成**必剔 / 可选剔除 /
必留**三组，用固定种子和各组正整数名额做组内等概率无放回抽样；核查员按名单版本
回填每笔是否过门；补正底稿后沿用原种子和名额重抽产生新版本，旧结论按
`(原记录号, 门, 方向)` 身份规则跨版携带；最终给出每扇门的加权误刷率点估计与
上下限。

- `always_removed`：**所有**最优方案都要剔除的原记录号（必剔）；
- `optional_removed`：**仅部分**最优方案要剔除（可选剔除）；
- `always_kept`：所有最优方案都保留（必留）；
- `example_optimal_plan`：一份可直接核对的具体最优方案；
- 无解时返回从第几次人工点数起无法同时对上，并列出该边界上全部对不上的点数。

---

## 一、求解器规则（原有能力，保持不变）

- 展厅 1~3 个；刷卡记录最多 40 笔；室外统一记作 `OUT`，人数不受约束、不记账。
- 每条记录含 `door`、`from`、`to`，方向必须与该门的两端一致。
- 保留记录按**原方向、原次序**重放：出发点厅人数 -1、到达点厅人数 +1；
  任何展厅人数任何时刻不能跌到 0 以下。
- 人工点数用 `after_record` 注明在第几笔刷卡**之后**清点（`0` 为初始清点），
  每次点数都必须恰好对上。
- 记录号 `id` 可省略，缺省按输入次序取 `1..n`；显式记录号不得重复
  （`1` 与 `"1"` JSON 类型不同，视为不同记录号）。

算法为按刷卡次序分层的前向/后向 0/1 DP，逐笔判断能否在某个最优方案中保留/剔除，
据此三分类，再贪心构造最优方案并独立重放校验。详见 `app/solver.py` 顶部文档。

---

## 二、抽查与误刷率估计

### 1. 核心概念

| 概念 | 说明 |
| --- | --- |
| 班次 `shift` | 一个班次号对应一份当前底稿、一套不可变抽样参数和若干名单版本 |
| 底稿 | 一次 `/solve` 的完整请求体；保存时把省略的 `id` 固定为 `1..n` 并落库 |
| 名单版本 | 首次抽样为 v1；每次成功补正底稿并沿用原参数重抽，追加 v2、v3… |
| 身份四元组 | `(原记录号, 门, from, to)`，结论跨版携带与冲突判定的唯一键 |
| 结论 | `passed=true` 确实过门；`passed=false` 未过门＝误刷 |

SQLite 三张表（`app/store.py`）：

- `shifts`：班次号、固定 id 后的当前底稿、最近求解结论、seed/quotas、当前生效版本；
- `list_versions`：每个版本的底稿/求解结论/当版名单快照（不可变，旧版始终可查）；
- `verdicts`：班次级结论事实，主键即身份四元组，额外记录首次回填的名单版本。

### 2. 分组与抽样

- 用当版底稿的求解三分类，把**每扇门**的记录划成必剔 / 可选剔除 / 必留三组，
  门按 `doors` 声明顺序、组按固定顺序、组内按原刷卡次序遍历。
- 请求传一个整数（或稳定字符串）`seed` 和三组的**正整数**名额 `quotas`，键名兼容
  求解器字段名（`always_removed/optional_removed/always_kept`）与短名
  （`must_remove/optional_remove/must_keep`）。
- 每组用同一个 `random.Random(seed)` 顺序抽样，`rng.sample(range(N), k)`，
  **组内等概率、无放回**；`k >= N` 时全取（不足则全取，且不消耗随机流）。
  同 seed + 同名额 + 同底稿必然得到同一名单。

### 3. 跨版携带、迟到回填与冲突

- 结论存为班次级身份事实，不复制到版本。计算某版估值时，只与**该版名单中仍存在
  的同一身份**做 join —— 这一条同时实现了：
  - 旧名单已回填结论的跨版携带；
  - 换版后才提交到旧版本的“迟到结论”，只要身份相同且在新版仍入选，立即计入新版；
  - 未重抽中 / 被删除 / 改门 / 改方向的记录，其旧结论不计入新版（但仍可查旧版）。
- 同一身份重复回填相同结论：幂等，只计一次（响应 `status="duplicate"`）。
- 回填相反结论：**409 退回**；批量回填在单事务内校验，任一条冲突则整批回滚。
- 回填可用 `?version=N` 或 body 中的 `version` 指定核查员手里的名单版本，缺省为
  当前生效版；名单条目可用 `record_id` 或返回的 `item_id` 定位。

### 4. 误刷率公式

对门 `d`、组 `g`，用该版本底稿统计：

- `N_g` 该组在本门的总笔数（总体），`N_d = Σ_g N_g` 为本门流水；
- `n_g` 实际抽中笔数；`c_g` 已回填笔数；`f_g` 其中误刷数；`u_g = n_g - c_g`。

则：

- 组样本误刷率（点估计，仅按已核）：`r_g = f_g / c_g`（`c_g=0` 时为 `null`）；
- 组下界（未核全算过门）：`r^-_g = f_g / n_g`；
- 组上界（未核全算误刷）：`r^+_g = (f_g + u_g) / n_g`。

门估计按“组内总笔数占本门流水比重”加权：

```
w_g = N_g / N_d
点估计 = Σ w_g · r_g
下界   = Σ w_g · r^-_g
上界   = Σ w_g · r^+_g
```

- 只要存在 `N_g>0` 但 `c_g=0` 的组，严格点估计不可算，返回 `null`（上下限仍恒可算，
  且始终满足 下界 ≤ 点估计 ≤ 上界）；另给
  `checked_groups_renormalized_estimate`：仅在已有核查结论的组之间按总体权重重归一化
  的参考值。
- 流水为 0 的门，各率为 `null`、权重为 0。

### 5. 同版一致性与容灾

- `GET /shifts/{code}/audit` 在**同一个 SQLite 读事务/一致性快照**里取版本指针、
  版本快照和全部结论，再由同一份 `items + verdicts` 同时构造名单与估值，保证
  `version == list.version == estimates.version`，换版与回填交错也不会拼接错版。
- 补正底稿先在内存求解：**无解直接 422 退回，不执行任何写库**，原版本照常查询。
- 可行时“插新版本行 + 推进当前版本指针”在同一 SQLite 事务；写库异常整体回滚并
  返回 500，旧名单/估值不受影响（有自动化故障注入测试）。
- 进程内 `RLock` 串行化版本号 read-modify-write 与结论 check-then-insert，单副本
  Compose 部署下并发换版/回填不会产生重复版本号或重复结论行。

---

## 三、启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 服务监听 http://localhost:8000，命名卷 audit-data 挂到容器 /data
# SQLite 固定为 AUDIT_DB_PATH=/data/audit.db，重启容器数据不丢
# 交互文档：http://localhost:8000/docs
```

### 本地直接运行

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 可选：export AUDIT_DB_PATH=/path/to/audit.db
# 不设时用当前目录 audit.db；当前目录不可写则退回系统临时目录
```

SQLite 是标准库，无需新增依赖。

---

## 四、API 一览

主前缀 `/shifts`（进入 `/docs`）。同一套接口还兼容挂载在
`/audit/shifts`、`/audits`、`/audit`、`/spot-checks`、`/reviews`、
`/api/shifts`、`/api/v1/shifts` 下（别名前缀不在 `/docs` 重复展示）。

| 方法 | 主路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 `{"status":"ok"}` |
| POST | `/solve` | 原求解；body 附带 `shift`/`seed`/`quotas` 时顺带按班次落库并回 `audit` |
| POST | `/shifts` | 建班次并保存底稿；可同时给 seed/quotas 直接出 v1 |
| PUT | `/shifts/{code}` | 用路径班次号创建（已存在返回 409，避免覆盖回填） |
| GET | `/shifts` | 班次列表 |
| GET | `/shifts/{code}` | 班次当前生效版的名单+估值联合视图 |
| DELETE | `/shifts/{code}` | 删除班次（演示重置用） |
| POST | `/shifts/{code}/sample` | 设置 seed/quotas 并抽 v1（支持 JSON 或 query 参数；参数不可变） |
| PUT/POST | `/shifts/{code}/paper`（别名 `/correct`、`/revise`） | 补正底稿，沿用原参数重抽出新版 |
| GET | `/shifts/{code}/audit`（别名 `/report`） | 同版名单+估值；`?version=N` 查旧版 |
| GET | `/shifts/{code}/list`（别名 `/items`、`/sample`） | 名单；`?version=N` |
| GET | `/shifts/{code}/estimates`（别名 `/estimate`、`/rates`） | 各门误刷率/上下限；`?version=N` |
| GET | `/shifts/{code}/versions` | 版本索引 |
| GET | `/shifts/{code}/versions/{n}` | 指定版本联合视图 |
| POST | `/shifts/{code}/backfill`（复数 `/backfills`，别名 `/verdict(s)`、`/verify`、`/check`、`/verifications`、`/reviews`） | 单条/批量回填，`?version=N` |

回填 body 支持的结论写法：`passed`（bool 或 `"过门"/"未过门"/"passed"/"false_swipe"`
等字符串）、反向字段 `false_swipe/fraud/is_fraud` 等。名额支持对象、三元数组
`[必剔,可选,必留]`、或 `quota_*` 平铺字段。

---

## 五、试跑请求

```bash
# 原有三个求解示例
bash examples/try_requests.sh

# 抽查全流程（默认 http://127.0.0.1:8000，可用 BASE 覆盖；VERBOSE=1 看完整 JSON）
bash examples/audit_demo.sh
```

`examples/audit/` 下是可直接重放的请求体：

1. `01_create_shift.json`：两门、14 笔，三组都有成员，seed `20261126`，
   名额 `{必剔1, 可选2, 必留2}`，抽出 10 笔；
2. `02_backfill_v1.json`：按 v1 回填 4 笔；
3. `03_correct_paper.json`：D2 追加 `b7/b8` 一进一出进行补正；
4. `04_late_backfill_on_v1.json`：换版后迟到地回填旧版 v1 的 `b5`；
5. `05_backfill_after_correction.json`：**底稿补正后**回填 v2 的 `b7/a8`，
   并重复提交 `a6` 验证幂等；
6. `06_conflict.json`：给 `a6` 提相反结论，验证 409；
7. `07_correction_infeasible.json`：无解补正，验证 422 且仍停留 v2。

这个例子天然演示了“仍入选才携带”：v1 中 D2 必留组抽中 `b4,b5`，补正后该组由
2 变 4、同种子重抽变为 `b5,b7` —— `b4` 落选，其“过门”结论不计入 v2；`b5` 仍入选，
迟到回填后计入 v2；D1 名单不变，`a6/a1` 的结论直接携带并标 `source_version=1`。

---

## 六、实测结果（本环境真实执行）

- 依赖：Python 3.11.2，安装 `requirements.txt`（fastapi 0.115.6 / pydantic 2.10.4 /
  uvicorn 0.34.0）+ pytest、httpx。
- **`python3 -m pytest tests/ -q`：53 项全部通过**。其中：
  - 原 `tests/test_solver.py` 20 项全过，含 1500 组随机用例与暴力枚举
    （2^n 全枚举）逐字段差分；
  - 新增 `tests/test_audit.py` 33 个用例：固定记录号落库、分组、抽样确定性/容量/
    600 种子均匀性、精确加权数值、上下限、幂等/冲突/批量原子性、跨版携带、
    落选不计、迟到回填、seed/quotas 沿用、无解补正保旧版、monkeypatch 注入换版
    写失败验证回滚、同版一致性、旧版查询、`/solve` 落库钩子、路径别名、
    int/str 身份区分、多线程并发换版+回填、删除、PUT 路径建班、query 抽样等。
- **真实 uvicorn 进程 + curl 跑 `examples/audit_demo.sh` 全流程通过，无 traceback**。
  关键实测数值（最终生效 v2）：
  - 进度 `verified=6, false_swipe=4, passed=2`；
  - D1 流水 8：点估计 **0.750**、下界 **0.500**、上界 **0.875**
    （必剔 N2/n1/f1，可选 N2/n2/f0，必留 N4/n2/f1）；
  - D2 流水 8：因可选剔除组抽中的 `b1/b3` 零回填，严格点估计为 `null`，
    上下界 **[0.375, 0.750]**，已核组重归一化参考估计 **0.600**；
  - 冲突请求实测 `HTTP 409`；无解补正实测 `HTTP 422` 且随后 `/audit` 仍是 v2；
  - 重复回填返回 `created=0, duplicate=1`。
- **持久化**：用同一 SQLite 文件重启新 uvicorn 进程后，演示班次 v2、6 笔结论完整
  可查；删除/重建、版本快照均正常。
- 原有 `examples/try_requests.sh` 对最新服务实测通过（01 零剔除、02 min_removed=1、
  03 feasible=false 且 ordinal=2）。
- `/docs` HTTP 200，`/openapi.json` 正常；主前缀 + 兼容别名合计约 200+ 条路由，
  operationId 无重复（别名前缀已从 schema 隐藏，文档只展示 `/shifts` 主面）。
- `docker-compose.yml` 通过 PyYAML 解析校验（服务、端口、环境变量、命名卷齐全）；
  Dockerfile 的等价启动命令 `uvicorn app.main:app --host 0.0.0.0 --port 8000`
  已在本机多次实跑，健康检查路径 `/health` 实测 200。

---

## 七、目录结构

```
app/
  main.py        FastAPI 入口、/solve、异常处理、路由挂载、建表
  schemas.py     /solve 的 Pydantic 模型（main 重新导出旧名字）
  solver.py      输入规整 + 前后向 DP + 方案校验（未改算法）
  audit.py       分组 / 确定性抽样 / 身份 join / 加权误刷率纯领域逻辑
  store.py       SQLite 三表、事务、快照读、并发写锁
  audit_api.py   抽查路由工厂（多前缀兼容）与编排
tests/
  conftest.py    导入 app 前把 AUDIT_DB_PATH 指到临时会话库（不做全局清表）
  brute.py       暴力枚举参照
  test_solver.py 原 20 项测试
  test_audit.py  抽查 33 项测试（模块内专用 DB + autouse 清表，不影响其它模块）
examples/
  audit_demo.sh       抽查端到端演示（紧凑输出，VERBOSE=1 出全量 JSON）
  audit/summarize.py  演示输出的中文摘要器
  audit/01..07*.json  可直接重放的 API 请求体
Dockerfile / docker-compose.yml  增加 AUDIT_DB_PATH=/data/audit.db 与 audit-data 卷
```

---

## 八、未完成项 / 已知限制

- **本环境没有 Docker daemon / podman / buildah**，因此 `docker compose up --build`
  未能在这里真实构建镜像；已做的替代验证是：compose YAML 解析通过、依赖按
  `requirements.txt` 实装、Docker `CMD` 等价的 uvicorn 命令多次实跑、健康检查 200。
  需在有 Docker 的环境补一次真实 `--build`。
- 写一致性用进程内 `RLock` 保证，适配 Compose 的**单副本**服务；若将来多副本水平
  扩展，需要改成数据库序列/`BEGIN IMMEDIATE` + 重试，或集中写串行化。
- 暂无鉴权、限流与操作人审计字段；对公网暴露前应加 API Key/网关限流。
- 严格点估计在“某非空组零核查”时返回 `null`，同时提供上下限与已核组重归一化值；
  如果业务上希望此时强行给数，可改用 `checked_groups_renormalized_estimate`。
- 跨补正底稿的稳定携带依赖稳定的显式原记录号；省略 id 时按次序补 `1..n`，若补正
  在中间增删记录导致次序 id 变化，按身份规则会被视为不同记录（符合“原记录号相同”
  的要求），生产数据建议始终带源系统 id。
