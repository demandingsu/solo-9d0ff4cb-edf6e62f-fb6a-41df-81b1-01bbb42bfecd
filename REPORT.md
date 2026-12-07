# 验收报告：辩论赛导播短队名表服务

日期：2026-12-07　工作区：`/workspace`（git 分支 `main`，基线提交 `deac82b`）

## 1. 需求逐条落实

| 原题要求 | 落实位置与做法 |
|---|---|
| FastAPI 接收对阵和最多 16 支队伍（含候补），每队至多 3 个简称 | `app/models.py`：`SetupIn.teams` 1..16、`TeamIn.aliases` 1..3，Pydantic 校验 + 去重保序/非空/长度；`alternate` 标记候补；`POST /api/setup` |
| 排出队名表：同队跨场同一简称；同场两队不重名 | 求解器按“队伍”建变量，一名一值（跨场天然一致）；每条比赛边是 `!=` 约束；`app/solver.py` 精确 CSP |
| 上屏前提交画面的对阵和简称，与现用表相符才放行 | `POST /api/register`：严格比对场次双方 id 与两个简称（字段级 problems + expected 回显），不符 `409 REGISTRATION_MISMATCH`，零写入 |
| 放行并锁定两队简称 | 登记成功同事务置 `matches.registered_at/reg_payload` 与 `team_names.locked=1/locked_at`；求解器对锁定队固定取值，换队不可改 |
| 临时换队一次调整多场未上屏对阵 | `POST /api/swaps` 的 `changes` 可含多场；目标场任一已登记即 `409 SWAP_TARGET_SCREENED` 整批退回；新对阵 = 旧对阵叠加变更 |
| 保住锁定简称，使换队前后都参赛的队改名数最少，列出改名队和新简称 | 目标集合 `R = P_old ∩ P_new`；字典序优化 `(R 中改名数, 全表变动数)`；精确分支限界求全局最优；响应 `renamed=[{team_id,team_name,old_short,new_short}]` |
| 排不出就退回，继续用原对阵和队名表 | 求解失败抛 `InfeasibleError` → `409 SWAP_INFEASIBLE/SETUP_INFEASIBLE`；校验/求解/写入在同一 `BEGIN IMMEDIATE` 事务，异常 ROLLBACK；退回事件留 `swap_rejected` 审计 |
| 登记与换队同时提交，按各自入账时状态判断 | 每写请求独立连接 + `BEGIN IMMEDIATE` 写锁，SQLite 串行化；后入账事务在锁释放后读到先入账已提交状态；`events.seq` 单调记录入账顺序 |
| SQLite 保存状态 | 表 `teams/matches/team_names/events/meta`，WAL、外键、`busy_timeout=30s`；文件路径 `DEBATE_DB` |
| 可启动的 Docker Compose，在 /docs 演示 | `Dockerfile`（python:3.11-slim，钉版依赖，非 root，HEALTHCHECK）+ `docker-compose.yml`（端口 8000、命名卷 `debate-data:/data`、空库自动播种）；`/docs` Swagger + `/redoc` + 首页状态面板 + 5 个演示动作接口 |
| 收尾核对改动，实测跨场改名和登记撞换队，写明功能/结果/余项 | 本报告；`tests/` 21 用例；`scripts/live_check.py` 真实 uvicorn HTTP 实测，转录 `docs/live_check_transcript.txt` |

## 2. 做成的功能

1. **受理与初排**：整单提交队伍（≤16，含候补标记，每队 ≤3 简称）与场次；引用完整性、id 唯一、同队不成场等校验；初次排表取确定性最优可行解（偏好报名顺序）。
2. **现用队名表查询**：`GET /api/table`、`GET /api/state`（含锁定状态、登记时间、事件流）。
3. **上屏登记**：四项严格相符核验；通过后登记场次并锁定两队简称；同画面重复提交幂等；冲突返回字段级差异与期望值。
4. **多场换队 + 最小改名**：
   - 支持一个批次调整任意多场未上屏对阵（含候补上场、重新配对）；
   - 锁定队简称作为硬约束；
   - 精确求解最小化“换队前后都参赛队”的改名数，次目标最小化全表变动并保证确定性；
   - 返回改名队清单（旧→新）、最优值、搜索节点数与新全量快照；
   - 不可行/目标场已上屏/参数非法均整批退回，原表原样保留，且退回原因进审计事件。
5. **并发线性化**：SQLite 立即写锁 + 每请求事务，登记/换队赛跑的每种结局都满足线性化不变量（测试与 HTTP 实测双覆盖）。
6. **持久化与演示**：SQLite 文件 + Docker 命名卷；容器首启自动载入 14 队 11 场内置剧情；`/docs` 可一键播种、跨场换队、两种撞车路径、锁保换队；首页有实时表格。
7. **可观测**：`events` 审计流（setup/seed/register/swap/swap_rejected/reset + 完整 payload/result + 自增 seq + UTC 时间）。

## 3. 算法与关键剧情（已被实测锁定）

求解器不是贪心：16 变量 × 每域 ≤3 值，位掩码表示值域，`!=` 边做单值传播至不动点，
MRV + 度优先选变量，值序优先沿用现用简称，分支限界按 `(主改名数, 全表变动数)` 剪枝，
返回全局最优。40 个随机小实例与 `itertools.product` 暴力枚举比对最优值全部一致。

内置剧情故意构造了**跨场连锁**（见 `app/seed.py`）：

- `t_xf1 星火一队`、`t_xf2 星火二队` 首选简称都是“星火”，初始不同场 → 旧表允许同简称；
- 换队批次把 m7 改为 `t_xf1 vs t_xf2`，旧表下 m7 双双“星火”；
- 贪心改 `t_xf2` 第二简称“燎原”会与 m11 对手 `t_yh`（首选“燎原”）撞名；
  改 `t_xf1` 的“燧光/星”分别在 m9 撞 `t_zf=燧光`、m10 撞 `t_lx=星`；
- 全局唯一的“仅改 1 个保留队”最优解：**`t_xf2：星火 → 火`**；
  新简称“火”同时用于 m7（星火 vs 火）和 m11（火 vs 燎原），体现同队跨场同名。
- 求解仅探索 76 个搜索节点（初始排表 42）。

## 4. 实测结果（本环境真实执行）

环境：Python 3.11.2，依赖按 `requirements.txt` 钉版安装（fastapi 0.115.6 / pydantic 2.10.4 /
uvicorn 0.34.0 / httpx 0.28.1）；工作区 `/workspace`。

### 4.1 自动化测试 `pytest -q`

```
21 passed, 1 warning in 0.75s
```

覆盖：求解器约束/最优性/锁定/不可行/40 例暴力比对（`tests/test_solver.py`，8 例）；
API 全流程与各类 4xx/409、回滚、幂等、持久化（`tests/test_api.py`，11 例）；
真线程并发（`tests/test_concurrency.py`，2 例）。

并发赛跑（服务层真线程 + 同一 SQLite 文件，10 轮，屏障同时提交登记与 m1 换队）：

```
[race] register-first=4, swap-first=6
2 passed
```

- 登记先入账 4 轮：登记成功并锁 `t_qf/t_my`；换队得 `409 SWAP_TARGET_SCREENED`，m1 不变；
- 换队先入账 6 轮：换队成功（m1 → `t_qf/t_bh`）；旧画面登记得 `409 REGISTRATION_MISMATCH`；
- 每轮逐一对账最终状态与事件流，全部满足线性化不变量；另测 4 个相同登记并发：
  1 个成功 + 3 个幂等，最终 m1 已登记且仅锁 qf/my。

### 4.2 HTTP 端到端实测 `python scripts/live_check.py`

脚本以与 Dockerfile 相同的命令 `python -m uvicorn app.main:app --host 127.0.0.1 --port <随机端口>`
启动真实服务（独立临时 SQLite，`AUTO_SEED=0`），跑完 8 个段落，**退出码 0，全部断言 PASS**；
完整转录：`docs/live_check_transcript.txt`，服务日志 `docs/uvicorn_live.log`（运行时生成，无 ERROR/Traceback）。

关键实测输出（摘录）：

```
[2] POST /api/demo/cross-swap -> HTTP 200
  renamed = [{"team_id":"t_xf2","team_name":"星火二队","old_short":"星火","new_short":"火"}]
  renamed_count=1 optimal_renamed_retained=1 explored_nodes=76 event_seq=2
  [PASS] 改名清单恰为 t_xf2 星火→火
  [PASS] m7 画面 ('星火','火') 符合跨场结果 ('星火','火')
  [PASS] m11 画面 ('火','燎原') 符合跨场结果 ('火','燎原')
  [PASS] 全部 11 场同场不重名

[3] 顺序碰撞 A（登记先）：登记 m1 -> 200 锁定 [t_qf,t_my]
    race-swap -> 409 SWAP_TARGET_SCREENED（已上屏场次，整批退回）
    [PASS] 退回后 m1 原对阵不变且仍已上屏
    lock-preserve-swap(m5: qf vs 青鸾) -> 200 renamed=[]
    [PASS] 清风锁定简称仍为「清风」；m1/m5 跨场同为清风；m5 显示 清风 vs 青鸾

[4] 顺序碰撞 B（换队先）：race-swap -> 200（m1 = 清风 vs 白虎）
    旧画面登记 -> 409 REGISTRATION_MISMATCH（details.expected 回显 qf/bh、清风/白虎）
    按新表重提 -> 200，锁定 {t_qf,t_bh}

[5] 排不出：infeasible 种子 + 把单简称同为「同阈」的 t_y/t_z 配成 m2
    -> 409 SWAP_INFEASIBLE
    [PASS] 退回后原对阵完全不变 / 原队名表完全不变；events 留 swap_rejected

[6] 重启 uvicorn（同一 DB 文件、新端口）：
    [PASS] 状态仍在（t_y/t_z=同阈）；[PASS] 审计事件跨重启保留

[7] HTTP 并发赛跑 8 轮（屏障 + 每线程独立 httpx 客户端；存档转录为最终一次运行）：
    轮1、轮4：register=200 / swap=409 SWAP_TARGET_SCREENED（登记先，2 轮）
    轮2/3/5/6/7/8：register=409 REGISTRATION_MISMATCH / swap=200（换队先，6 轮）
    并发赛跑入账顺序分布: {'register_first': 2, 'swap_first': 6}
    [PASS] 8 轮全部满足线性化不变量
    （同一会话此前一次 HTTP 运行分布为 6:2；服务层 10 轮真线程测试为 4:6——
      先后比例随调度波动，但每轮结局都符合“后入账者按入账时状态判断”的不变量）
[8] /api/events 可见 seed/register/swap_rejected 与自增 seq
实测完成：全部断言通过（40 项 PASS，退出码 0）
```

另核验：`/openapi.json` 200，12 个路径全部注册；`/docs` 200 且引用 openapi；
`python -m compileall app scripts tests` 通过；`docker-compose.yml` 经 YAML 解析合法。

## 5. 改动清单（相对基线 `deac82b`，工作区新增，尚未 commit）

```
Dockerfile                  容器镜像（python:3.11-slim、钉版依赖、nobody、HEALTHCHECK、CMD uvicorn）
docker-compose.yml          Compose：8000 端口、DEBATE_DB=/data/debate.db、命名卷、AUTO_SEED=1
requirements.txt            fastapi/uvicorn/pydantic/httpx 钉版
.dockerignore .gitignore    构建/仓库忽略（缓存、data、db、日志等）
README.md                   启动、/docs 演示路径、API 与并发模型说明
REPORT.md                   本报告
app/config.py               环境配置与上限
app/db.py                   SQLite schema/连接/写事务
app/models.py               Pydantic 模型与校验
app/solver.py               精确 CSP 求解 + 最小改名优化
app/seed.py                 内置剧情与各演示批次
app/service.py              事务业务层与审计
app/main.py                 FastAPI 路由/异常处理/首页/lifespan 播种
scripts/live_check.py        HTTP 端到端实测脚本
docs/live_check_transcript.txt  实测完整转录（证据）
tests/conftest.py tests/test_solver.py tests/test_api.py tests/test_concurrency.py
```

`git status` 中上述均为未跟踪新文件（`.gitignore` 已排除 `__pycache__/`、`.pytest_cache/`、`data/*.db`）。

## 6. 余项与已知限制

1. **未在本机实际 `docker compose up`**：该沙箱无 docker/podman/nerdctl 等运行时、
   无 `/var/run/docker.sock`、当前用户无免密 sudo，无法构建/启动镜像。
   已做的等价验证：宿主机 Python 3.11.2 + 与 `requirements.txt` 一致的钉版依赖，
   用 Dockerfile 中同一 uvicorn 启动命令完成全部 HTTP 实测；Compose YAML 已解析校验。
   在有 Docker 的环境执行 `docker compose up --build` 即可做最终镜像级确认
   （镜像内 `pip install` 需要可访问 PyPI 或镜像源）。
2. 服务定位为单赛事导播工具：单 SQLite 文件、单进程 uvicorn；已用 WAL + IMMEDIATE
   事务保证并发正确性，未做多实例/多 worker 共享同一 SQLite 的部署建议（多 worker 下
   SQLite 写锁仍串行，但建议 `uvicorn --workers 1` 或换 Postgres；Compose 当前未开多 worker）。
3. 鉴权/多用户/操作权限未在原题范围内，未实现；`/api/demo/*` 含重置/播种动作，
   生产部署应关闭 `AUTO_SEED` 并按需加网关鉴权（演示镜像默认开启仅为 /docs 即开即用）。
4. 比赛场次数只设了宽松上限 1000；队伍数严格 ≤16 是核心规模，求解器针对 16×3 设计，
   随机暴力比对与剧情实测性能均为毫秒级（搜索节点 < 数百）；若未来放开队伍数需换更强求解器。
5. 并发赛跑的**先后分布受调度影响**（服务层 10 轮为 4:6；两次 HTTP 8 轮实测分别为 6:2 与存档的 2:6），
   产品保证的是“无论谁先入账，结果都按入账时状态正确且不变量成立”，而非固定某一方获胜；
   两种顺序的确定性路径已分别由 API 测试与实测段落 [3]/[4] 顺序覆盖。
6. 题目未要求提交 git commit，故改动保留在工作区未提交；如需我可按分支提交并附 Co-Authored-By 署名。
