# 验收报告：辩论赛导播短队名表 + 票局口播稿服务

日期：2026-12-07　工作区：`/workspace`（git 分支 `main`）
本次在基线（队名表服务）之上新增：**已上屏场次开票局、按席位投票/改投/撤票、
锁定胜方领编号口播稿、按编号查能否播、票不足自动作废旧稿、重载/清空归档**。

## 1. 本轮新增需求逐条落实

| 原题要求 | 落实位置与做法 |
|---|---|
| 已上屏场次可开一次票局，开局填评委席数（3～15） | `POST /api/ballots`：`BallotOpenIn.seats` 用 `ge=3/le=15` 校验（越界 422）；未上屏 `409 MATCH_NOT_SCREENED`；每场只允许一个 `status='open'` 票局，重复开 `409 BALLOT_ALREADY_OPEN`（`app/ballot.py:open_ballot`） |
| 按票局和席位给场上的一队投票，可改投或撤票 | `POST /api/ballots/{id}/votes` `{seat, team_id}`：`team_id` 必须是开局快照的场上两队之一（否则 `400 TEAM_NOT_ON_STAGE`），席位越界 `400 SEAT_OUT_OF_RANGE`；同席再投即改投（upsert）；`DELETE /api/ballots/{id}/votes/{seat}` 撤票且幂等 |
| 每席只计当前一票 | `ballots` 表主键 `(session_id, seat)`，`ON CONFLICT DO UPDATE`；计票按席遍历，改投覆盖旧票、撤票删行 |
| 未交票全算给对手还能领先，才可领稿 | `_tally`：`2 * 得票 > 席位总数` 即锁定（等价“对手+未交票仍少于该队”）；`claim_script` 未锁定返回 `409 WINNER_NOT_LOCKED`，details 回显 `winner_votes/cast/uncast/required_to_lock` |
| 稿件带编号、对阵和胜方简称 | `scripts` 表：`number`（自增，永不复用）、`match_id`、`home/away_team_id`、`home/away_short`（开局上屏快照）、`winner_team_id`、`winner_short`；`GET /api/scripts/{number}` 回全量 |
| 重复领取同一份有效稿沿用原号 | `claim_script` 先查 `(session_id, winner_team_id, status='valid')`，命中返回 `reused:true` 和原号，并记 `script_reused` 事件 |
| 导播可按编号查稿能否播 | `GET /api/scripts/{number}` 返回 `playable`（稿 valid + 票局 open + 当前计票仍锁定该稿胜方）；号码不存在 `404 SCRIPT_NOT_FOUND` |
| 票数一度不足锁定稿上胜方，旧号作废 | 每次投票/改投/撤票在**同一事务**内调用 `_void_unlocked_scripts`，把不再锁定其胜方的有效稿置 `voided` 并记 `script_voided` 事件；不依赖是否有人查稿 |
| 后来又能判胜时另发新号 | 作废号不再满足 `status='valid'` 查询，`claim_script` 走 INSERT 拿新自增号；实测旧号 1 → 新号 2 |
| 领稿和改票并发时按入账顺序判断 | 两者都用 `BEGIN IMMEDIATE` 同一 SQLite 写锁串行化；后入账者在锁内读取已提交计票再判断领稿/作废（`tests/test_ballot_concurrency.py` 真线程赛跑） |
| 重载或清空赛程后，旧票局停收、旧稿作废 | `setup_competition` / `reset_state` 在同一事务内调用 `ballot.archive_all`：开放票局置 `closed`、有效稿置 `voided`，行保留供按编号查；之后投票/撤票/领稿均 `409 BALLOT_CLOSED` |
| 用 SQLite 保存票局和稿件 | 表 `ballot_sessions` / `ballots` / `scripts`（`app/db.py` SCHEMA），WAL + 同一 `DEBATE_DB` 文件；跨 uvicorn 重启实测保留 |
| 沿用 Docker Compose 启动，从 /docs 演示 | `docker-compose.yml` 不变；新路由全部进 OpenAPI（`/docs` 可见），首页 `/` 增加票局投票/领稿按钮与稿件表；`POST /api/demo/ballot` 一键演示 |
| 完工前核对改动，实测票未收齐时领稿与两次改投之间无人查稿，写明实现/实测/未完成项 | 本节 + 第 3/4 节 + `docs/live_check_transcript.txt` 段落 [5b][5c]；未完成项见第 5 节 |

## 2. 做成的功能（含原有）

1. **队名表**：受理 ≤16 队（含候补）/ 每队 ≤3 简称；跨场同名、同场不重名；精确求解；上屏登记锁定；
   多场换队最小改名；不可行整批退回；登记/换队按入账状态线性化（沿用基线，测试继续通过）。
2. **票局**：仅已上屏场次、每场一个开放票局、席位 3..15；开局快照场上对阵与上屏简称
   （即使之后赛程表被改动，票局仍按开局画面计票与出稿）。
3. **投票**：按席位投票/改投/撤票；每席一票；场上队伍校验；撤空席幂等。
4. **锁定胜方**：`2*票 > 席`；计票实时回显 `home_votes/away_votes/cast/uncast/locked_winner_team_id`。
5. **口播稿**：编号单调递增且不复用；同票局同胜方有效稿沿用原号；稿件含对阵与胜方简称快照。
6. **自动作废**：改投、撤票在同一事务里复算并作废不再锁定的稿件；事件流记录 `script_voided`。
7. **按号查稿**：`GET /api/scripts/{number}` 的 `playable` 直接回答导播“能否口播”。
8. **归档**：重载/清空时关闭票局、作废稿件，并返回 `ballot_archive` 计数；旧号仍可查（显示停收/作废原因）。
9. **审计**：新增事件 `ballot_open / ballot_vote / ballot_withdraw / script_issued / script_reused / script_voided`，沿用自增 `seq`。

## 3. 关键实现点

- **锁定判定**：未交票 = 席位总数 − 已投席数（撤掉的席也算未交）；“全算给对手仍领先”
  化简为 `得票 > 对手票 + 未交票` ⇔ `2*得票 > 席位总数`。5 席需 3 票，3 席需 2 票，15 席需 8 票。
- **作废时机**：每次写票事务内立即执行，不放在读路径；因此“两次改投之间无人查稿”时旧稿已落库为
  `voided`，事后查稿看到的就是作废状态（实测段落 [5b] 相应用例）。
- **编号不复用**：`scripts.number` 是 `INTEGER PRIMARY KEY AUTOINCREMENT`；作废行保留，
  新胜方领稿必得更大编号；同一有效稿重复领则命中 `status='valid'` 原行返回 `reused:true`。
- **并发**：领稿与改票都走 `BEGIN IMMEDIATE`，`busy_timeout=30s`；抢到锁的一方先入账，
  另一方在锁内读到已提交计票再做判断。`events.seq` 即入账顺序，可用于核验。

## 4. 实测结果（本环境真实执行）

环境：Python 3.11.2；依赖按 `requirements.txt` 钉版（fastapi 0.115.6 / pydantic 2.10.4 /
uvicorn 0.34.0 / httpx 0.28.1）。

### 4.1 自动化测试 `pytest -q`

```
38 passed, 1 warning in 2.72s
```

新增覆盖（`tests/test_ballot.py` 12 例、`tests/test_ballot_concurrency.py` 4 例）：
未上屏开局 409 / 席位越界 422、每席仅当前一票与改投撤票、锁定阈值（5 席 3 票）、
未锁定领稿 409、重复领取沿用原号、改投作废旧稿、撤票作废旧稿、场外球队 400、
重载/清空归档与旧号可查、新胜方另发新号、3/15 席边界、**票未收齐时领稿**、
**两次改投之间无人查稿旧稿已作废**、**两席并发改投翻盘不留可播旧稿**、
**领稿与投票并发按入账顺序**、**重载失败整事务回滚（票局保持开放、票数不丢）**。
另修正一处基线遗留缺陷（`SETUP_INFEASIBLE` 路径误用不存在的 `InfeasibleError.message`，
导致 500 而非 409），并加回归用例 `test_infeasible_setup_returns_409_and_rolls_back`；
原有 21 例（求解器/API/并发）全部继续通过。

### 4.2 HTTP 端到端实测 `python scripts/live_check.py`

真实 uvicorn（Dockerfile 同一启动命令，独立临时 SQLite，`AUTO_SEED=0`），**退出码 0，
66 项断言全部 PASS**；完整转录 `docs/live_check_transcript.txt`。新增段落关键输出：

```
[5b] 票局（重载 canonical）：登记 m1 -> 开 5 席票局
  [PASS] 开局时 5 席未交票且无锁定胜方
投 3 票给清风（5 席中仍有 2 席未交）
计票: 清风=3 明月=0 未交=2 锁定=t_qf
  [PASS] 票未收齐（未交 2 席）但清风已锁定
票未收齐时领稿 -> HTTP 200 number=1
  [PASS] 票未收齐时仍可领稿（对手拿完剩余票也落后）
按编号查稿 1: status=valid playable=True 对阵=清风 vs 明月 胜方=清风
  [PASS] 重复领取同一稿沿用原号
两次改投（seat1、seat2 清风->明月），期间不查稿
  [PASS] 第一次改投后旧稿作废
  [PASS] 第二次改投 200
改投后首次查旧稿 1: status=voided playable=False voided_reason=改投后票数不足以锁定该稿胜方
  [PASS] 无人查稿期间旧稿已在改投事务内作废
  [PASS] 查旧稿本身不应再改变其状态
再投第3、4席给明月 -> 明月锁定 -> 另发新号
  [PASS] 明月锁定后领到新号且不复用作废旧号
撤票：撤掉明月两席 -> 剩 2 票不再锁定 -> 新稿也应作废
  [PASS] 第二次撤票后稿件作废
补回明月两席重新锁定 -> 再领一份有效稿
  [PASS] 重新判胜后另发新号（仍不复用旧号）

[5c] 重载赛程 -> 旧票局停收、旧稿作废
重载归档: {'closed_sessions': 1, 'voided_scripts': 1}
  [PASS] 旧票局停收 409 BALLOT_CLOSED
  [PASS] 重载后旧稿编号仍可查且不可播
  [PASS] 重载后旧票局状态为 closed（新赛程可另开）
```

原有段落 [0]–[8]（跨场改名、两种撞车顺序、排不出退回、重启持久化、
8 轮 HTTP 并发赛跑）继续全部 PASS；本轮并发分布 `register_first: 2, swap_first: 6`。

另核验：`python -m compileall app scripts tests` 通过；`/openapi.json` 含新增 9 个票局/稿件路径；
`/docs` 200。

## 5. 余项与已知限制

1. **未在本机实际 `docker compose up`**：该沙箱无 docker/podman 运行时、无 docker.sock。
   已用与 Dockerfile 相同的依赖钉版和同一 `python -m uvicorn app.main:app` 命令完成全部 HTTP 实测；
   Compose YAML 未改（新增路由无需改 Compose）。在有 Docker 的环境执行
   `docker compose up --build -d` 后从 `/docs` 走第三节路径即可做镜像级确认
   （`pip install` 需可访问 PyPI）。
2. **票局与赛程的关系**：票局只允许在**已上屏**场次开局；若该场已被登记后又有换队尝试，
   会因已上屏被拒（沿用基线），所以票局对阵快照不会漂移。重载/清空后旧票局停收，
   新赛程需重新登记后再开新票局（同一场次可再开，旧局保持 closed 可查）。
3. **同票局多胜方历史稿**：改投导致胜方翻转时，旧稿作废后可为新胜方领新稿；
   `GET /api/scripts?session_id=` 会同时列出具历史（`playable` 仅对当前锁定胜方的有效稿为 true）。
   未实现“人工强制宣布胜方”或平票裁决——题面要求是“未交票全算对手仍领先才可领稿”，
   故平票/未锁定一律拒绝领稿。
4. **单赛事单进程**：SQLite + `BEGIN IMMEDIATE` 保证并发正确性；多 worker 共享同一 SQLite
   仍会串行写，建议 `--workers 1` 或换 Postgres（沿用基线说明）。
5. **未提交 git**：题目未要求 commit，改动保留在工作区；如需我可按分支提交并附署名。
6. **并发先后分布受调度影响**：产品保证“按入账顺序自洽”，而非固定方向；两种顺序的结果
   分别由确定性 API 测试与并发赛跑覆盖（`test_claim_race_with_flipping_vote_obeys_commit_order`）。

## 6. 改动清单（本机工作区，相对基线）

新增：
```
app/ballot.py             票局/稿件业务层（开局、投票、撤票、锁定、领稿、作废、归档）
app/errors.py             ApiError 独立模块（避免 service/ballot 循环导入）
tests/test_ballot.py      票局与稿件 API 测试（12 例）
tests/test_ballot_concurrency.py  票局并发（4 例）
```
修改：
```
app/db.py                 SCHEMA 增加 ballot_sessions/ballots/scripts 及索引
app/models.py             增加 BallotOpenIn / VoteIn / ScriptClaimIn / DemoBallotIn
app/service.py            ApiError 改从 errors 导入；setup/reset 事务内调用 ballot.archive_all；
                          修正 SETUP_INFEASIBLE 误用 e.message（500 -> 409）
app/main.py               新增票局/稿件路由与 /api/demo/ballot；首页票局面板；版本 1.1.0
scripts/live_check.py     新增 [5b] 票局/[5c] 重载归档；PYTHONPATH 改为追加（兼容外部依赖路径）
README.md                 需求、/docs 演示路径、API 表、并发模型、目录更新
docs/live_check_transcript.txt   最新一次实测转录（66 PASS / 0 FAIL）
REPORT.md                 本报告
```

`git status` 显示原文件为“已暂存删除 + 未跟踪”状态（基线快照的暂存差异），
本报告与 README 以当前工作区内容为准。
