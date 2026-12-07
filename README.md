# 辩论赛导播 · 短队名表 + 票局口播稿服务（FastAPI + SQLite + Docker Compose）

辩论赛导播为每场画面配置短队名：受理**对阵 + 至多 16 支队伍（含候补）**，
每队可报**至多 3 个简称**；排出的队名表保证**同队跨场同一个简称、同场两队不重名**。
导播上屏前提交画面的对阵与简称，**与现用表相符才放行并锁定两队简称**；
临时换队可**一次调整多场未上屏对阵**，在保住锁定简称的前提下，
使“换队前后都参赛的队”改名数最少，并列出改名队与新简称；**排不出则整体退回**，
继续用原对阵和队名表。登记与换队并发时，各自按**入账（提交事务）时的状态**判断。

营收环节：**已上屏的场次可开一次票局**（评委席 3～15）；按票局与席位投票，
可改投或撤票，**每席只计当前一票**。把所有未交票都算给对手仍能领先，才可领取
**带编号、对阵和胜方简称的口播稿**；重复领取同一份有效稿沿用原号。
导播可按编号查稿能否播；票数一度不足以锁定稿上胜方时旧号作废，后来又能判胜时另发新号。
领稿与改票并发按入账顺序判断；重载/清空赛程后旧票局停收、旧稿作废。

- 交互文档：启动后打开 <http://localhost:8000/docs>（Swagger UI），另有 `/redoc` 与首页 `/`
- 持久化：SQLite（WAL），文件路径由 `DEBATE_DB` 指定，容器内为 `/data/debate.db`（命名卷）
- 内置 14 队 / 11 场演示赛程，启动容器且库为空时自动载入（`AUTO_SEED=1`）

## 一、Docker Compose 启动（交付方式）

```bash
docker compose up --build -d
# 或 docker-compose up --build
docker compose ps
curl http://localhost:8000/healthz
# 浏览器打开 http://localhost:8000/docs
```

- 端口：宿主 `8000 -> 容器 8000`
- 数据卷：`debate-data:/data`，数据库 `/data/debate.db`，重建容器不丢状态
- 首次启动自动播种演示赛程；想清空可 `POST /api/demo/reset`
- 停止：`docker compose down`（加 `-v` 会连数据卷一起删除）

> 本仓库开发环境无 Docker 守护进程，因此未在本机实际 `docker compose up`；
> 已用与 Dockerfile 完全相同的依赖钉版（见 `requirements.txt`）和同一条
> `python -m uvicorn app.main:app` 启动命令完成 HTTP 实测，详见 `REPORT.md`。

## 二、本地直接运行

需要 Python 3.11（`python:3.11-slim` 同版本线）：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export DEBATE_DB="$PWD/data/debate.db"   # 不设则默认仓库 data/debate.db
export AUTO_SEED=1                        # 可选：空库自动载入演示赛程
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

跑测试与端到端实测：

```bash
pip install pytest httpx        # httpx 已在 requirements 中（TestClient/实测脚本使用）
pytest -q                        # 38 个用例：求解器、API、票局/口播稿、真线程并发赛跑
python scripts/live_check.py     # 起真实 uvicorn 跑完整剧情，转录到 docs/live_check_transcript.txt
```

## 三、在 /docs 上的推荐演示路径

1. `GET /healthz` — 健康检查。
2. `POST /api/demo/seed`（body 选 `canonical`）— 一键载入 14 队 11 场剧情。
   - 关键伏笔：星火一队 `t_xf1`、星火二队 `t_xf2` 的首选简称都是“星火”，
     初始赛程两队从不同场，故现用表允许同简称共存。
3. `GET /api/table` — 查看队名表与每场画面简称（m1 = 清风 vs 明月）。
4. `POST /api/demo/cross-swap` — 一次调整 5 场（m2/m3/m4/m7/m8）：
   - m7 变成 星火一队 vs 星火二队，旧表下双双“星火”，必须有保留队改名；
   - 跨场连锁使贪心改第二简称“燎原”会在 m11 撞 `t_yh=燎原`，
     改“燧光/星”会分别在 m9/m10 撞 `t_zf=燧光`、`t_lx=星`；
   - 精确最优解（改名数=1，唯一）：**`t_xf2 星火二队：星火 → 火`**，
     且“火”在 m7（vs 星火）与 m11（vs 燎原）两场跨场共用。
5. `POST /api/register`（用 `GET /api/table` 中 m1 的现值填 body）— 相符放行，锁定 `t_qf/t_my`。
6. `POST /api/demo/race-swap` — 尝试把已上屏的 m1 换成 `t_qf vs t_bh`，
   返回 `409 SWAP_TARGET_SCREENED`，整批退回，m1 不变。
7. 想观察“换队先入账”的碰撞：再调一次 `POST /api/demo/seed` 重置，
   直接 `POST /api/demo/race-swap`（成功，m1 变为 清风 vs 白虎），
   然后用旧画面 `{m1, t_qf, t_my, 清风, 明月}` 调 `POST /api/register`
   → `409 REGISTRATION_MISMATCH` 并回显期望值；按新表重提即放行并锁 `t_qf/t_bh`。
8. `POST /api/demo/seed` body `{"scenario":"infeasible"}` 后，
   用 `POST /api/swaps` 提交 `scripts/live_check.py` 中 `infeasible_swap()` 的批次
   （把只有单简称“同阈”的 t_y/t_z 配成 m2）→ `409 SWAP_INFEASIBLE`，
   原对阵与队名表不变，`/api/events` 可见 `swap_rejected` 留痕。

### 票局 / 口播稿演示路径

9. 重新 `POST /api/demo/seed` + `POST /api/register`（m1 上屏）后，
   `POST /api/ballots` body `{"match_id":"m1","seats":5}` — 开 5 席票局。
   未上屏场次开局返回 `409 MATCH_NOT_SCREENED`；席位越界 422。
10. `POST /api/ballots/{id}/votes` body `{"seat":1,"team_id":"t_qf"}` — 第 1 席投清风；
    再投同一席即改投；`DELETE /api/ballots/{id}/votes/{seat}` 撤票。
    每席只计当前一票；`GET /api/ballots/{id}` 看计票与 `locked_winner_team_id`。
11. 5 席中给清风 3 票（2 席未交）时，对手即便拿完剩余 2 票也只有 2 票 → 已锁定；
    `POST /api/scripts` body `{"session_id": id}` 领取口播稿，得编号 1。
    票不够（如只有 2 票）时返回 `409 WINNER_NOT_LOCKED`。
12. `GET /api/scripts/1` — `playable:true` 即可口播。再领同一份返回 `reused:true` 沿用编号 1。
13. 改投两席清风→明月（例如席位 1、2 投 `t_my`）：清风只剩 1 票、不再锁定，
    改投事务内旧稿 1 立即 `voided`；`GET /api/scripts/1` 返回 `playable:false` 与作废原因。
    再给明月补到 3 票后领稿得**新号**（2），旧号永不复用。
14. `POST /api/demo/seed` 重载赛程：响应 `ballot_archive` 显示关闭票局数与作废稿数；
    旧票局投票返回 `409 BALLOT_CLOSED`，`GET /api/scripts/2` 仍可查但 `playable:false`。
    `POST /api/demo/reset` 清空同理。
15. `POST /api/demo/ballot`（body `{"seats":5}`）— 一键完成「登记 m1 + 开票局」，
    首页 `/` 也提供投票 / 领稿按钮与稿件表。

## 四、HTTP API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查 |
| GET | `/api/state` | 完整赛况：队伍/简称/锁定、场次画面、最近事件 |
| GET | `/api/table` | 队名表 + 每场简称（导播取数用） |
| GET | `/api/events?limit=` | 入账事件流（`seq` 为提交入账顺序） |
| POST | `/api/setup` | 受理对阵与队伍并初次排表（整单替换） |
| POST | `/api/register` | 上屏登记核验 + 锁定两队简称 |
| POST | `/api/swaps` | 临时换队批次：多场调整 + 最小改名最优重排 |
| POST | `/api/demo/seed` | 载入内置剧情（`canonical` / `infeasible`） |
| POST | `/api/demo/reset` | 清空状态 |
| POST | `/api/demo/cross-swap` / `race-swap` / `lock-preserve-swap` | 剧情快捷动作 |
| POST | `/api/demo/ballot` | 登记 m1 并开 5 席票局（演示一键） |
| POST | `/api/ballots` | 开票局：`{match_id, seats(3..15)}`，仅限已上屏场次、每场一个开放票局 |
| GET | `/api/ballots?status=` | 列出票局与计票/稿件 |
| GET | `/api/ballots/{session_id}` | 票局详情：每席当前票、计票、锁定胜方、稿件 |
| POST | `/api/ballots/{session_id}/votes` | 投票/改投：`{seat, team_id}`（team 只能在场两队） |
| DELETE | `/api/ballots/{session_id}/votes/{seat}` | 撤票（幂等） |
| POST | `/api/scripts` | 领口播稿：`{session_id, winner_team_id?}`；同稿沿用原号 |
| GET | `/api/scripts?session_id=` | 列出稿件（含 `playable`） |
| GET | `/api/scripts/{number}` | 按编号查稿能否口播 |

### `POST /api/setup` 示例

```json
{
  "competition_name": "示例赛",
  "teams": [
    {"id": "t_a", "name": "甲队", "aliases": ["甲", "甲甲"], "alternate": false},
    {"id": "t_b", "name": "乙队", "aliases": ["乙"]},
    {"id": "t_s1", "name": "候补一队", "aliases": ["候补甲"], "alternate": true}
  ],
  "matches": [
    {"id": "m1", "home_team_id": "t_a", "away_team_id": "t_b"}
  ]
}
```

约束：`teams` 1..16；每队 `aliases` 1..3 个非空字符串（自动去重保序，≤20 字）；
队伍/场次 id 唯一；比赛引用的队伍必须存在且双方不同。排不出返回 `409 SETUP_INFEASIBLE` 并回滚。

### `POST /api/register` 示例

```json
{
  "match_id": "m1",
  "home_team_id": "t_qf", "away_team_id": "t_my",
  "home_short": "清风", "away_short": "明月"
}
```

四项（对阵双方 id + 两个简称）与现用表完全一致才 `approved:true`，
并把两队 `team_names.locked=1`；重复提交同一画面幂等返回；不符返回
`409 REGISTRATION_MISMATCH`（`details.expected` 为现用表期望值，`problems` 列出字段级差异）。

### `POST /api/swaps` 示例

```json
{
  "reason": "临时候补换队",
  "changes": [
    {"match_id": "m2", "home_team_id": "t_ch", "away_team_id": "t_xb"},
    {"match_id": "m7", "home_team_id": "t_xf1", "away_team_id": "t_xf2"}
  ]
}
```

响应关键字段：`accepted`、`changed_matches`、`renamed=[{team_id,team_name,old_short,new_short}]`、
`renamed_count`、`optimal_renamed_retained`（主目标最优值）、`state`（新全量快照）。
错误码：`409 SWAP_TARGET_SCREENED`（批次含已上屏场，整批退回）、
`409 SWAP_INFEASIBLE`（排不出，整批回滚，原表不动）、`400 DUPLICATE_CHANGE/TEAM_NOT_FOUND/SELF_MATCH`、
`404 MATCH_NOT_FOUND`。

## 五、一致性与并发模型

- 每个写请求一个 SQLite 连接，事务以 `BEGIN IMMEDIATE` 开始：立即取写锁，
  并发的登记/换队/投票/领稿在数据库层串行化；后入账事务读到的一定是先入账事务已提交的状态，
  即“按各自入账时的状态判断”。`busy_timeout=30s`，WAL 模式。
- 校验、求解、写入在同一事务；失败即 `ROLLBACK`，业务状态不变；
  被退回的换队另写 `swap_rejected` 审计事件（同事务留痕后提交）。
- 求解器（`app/solver.py`）是**精确**算法而非贪心：位域 + `!=` 单值传播 +
  MRV 变量序 + 偏好值序 + 分支限界，规模 ≤16 队 / 每域 ≤3 值，实测节点数十至数百。
  目标字典序：① 换队前后都参赛的队中改名数最少；② 全表相对旧表变动队数最少（稳定 tie-break）。
  已用 40 个随机小实例与暴力枚举比对最优值（`tests/test_solver.py`）。
- **票局锁定判定**：`2 * 该队得票 > 席位总数`（等价于“对手拿完剩余未交票仍落后”）。
- **稿件作废不依赖查稿**：每次投票/改投/撤票都在**同一入账事务**内复算并立即作废
  不再锁定的有效稿；因此两次改投之间没有人查稿也不会漏作废。
- **重载/清空归档在同一事务**：`setup` / `seed` / `reset` 关闭所有开放票局并作废所有有效稿，
  行保留（`status=closed/voided`）以支持按编号查“已作废”。

## 六、目录

```
app/
  config.py    环境配置（DEBATE_DB / AUTO_SEED / 上限）
  db.py        SQLite 连接、schema（含票局/稿件表）、write_tx
  errors.py    业务异常 ApiError
  models.py    Pydantic v2 请求模型与校验
  solver.py    精确 CSP 求解 + 最小改名优化
  seed.py      内置演示剧情（canonical / infeasible 与各批次）
  service.py   事务业务层：setup/register/swap/state/events
  ballot.py    票局计票、锁定胜方、口播稿编号/作废/归档
  main.py      FastAPI 路由、异常处理、首页、lifespan 自动播种
scripts/
  live_check.py            真实 uvicorn HTTP 端到端实测
  docs/live_check_transcript.txt  最近一次实测完整转录
tests/         38 个 pytest 用例（求解器、API、票局/口播稿、真线程并发赛跑）
Dockerfile / docker-compose.yml / requirements.txt / .dockerignore
REPORT.md      功能清单、实测结果、余项
```
