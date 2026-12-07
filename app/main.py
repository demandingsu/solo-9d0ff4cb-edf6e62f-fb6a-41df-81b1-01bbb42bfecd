"""FastAPI 应用：辩论赛导播短队名表。

启动：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
交互演示：http://localhost:8000/docs （Swagger UI）
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import ValidationError

from . import ballot, db, seed, service
from .config import AUTO_SEED, DB_PATH
from .errors import ApiError
from .models import (BallotOpenIn, DemoBallotIn, RegisterIn, ScriptClaimIn, SeedIn,
                     SetupIn, SwapIn, VoteIn)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db(db.connect(DB_PATH))
    if AUTO_SEED:
        conn = db.connect(DB_PATH)
        try:
            db.init_db(conn)
            count = conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0]
        finally:
            conn.close()
        if count == 0:
            service.seed_canonical(DB_PATH)
    yield


app = FastAPI(
    title="辩论赛导播 · 短队名表服务",
    description=(
        "接收对阵与至多 16 支队伍（含候补，每队至多 3 个简称），排出跨场一致、"
        "同场不重名的队名表；上屏登记核验相符后锁定两队简称；临时换队可一次调整"
        "多场未上屏对阵，在保住锁定简称前提下最小化保留队改名数，排不出则整体退回。"
        "已上屏场次可开票局（3..15 席），按票局与席位计票，每席只计当前一票，"
        "能锁定胜方时领取带编号的口播稿并按编号查能否口播；票数不足时旧稿自动作废，"
        "重载/清空赛程后旧票局停收、旧稿作废。"
        "状态持久化于 SQLite，写事务以 BEGIN IMMEDIATE 线性化并发请求。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


@app.exception_handler(ValidationError)
async def pydantic_error_handler(request: Request, exc: ValidationError):
    return JSONResponse(status_code=422, content={"error": {"code": "VALIDATION_ERROR",
                                                           "message": "请求参数校验失败",
                                                           "details": exc.errors()}})


@app.get("/healthz", tags=["运维"], summary="健康检查")
def healthz():
    ok = True
    try:
        conn = db.connect(DB_PATH)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
    except Exception:
        ok = False
    return {"status": "ok" if ok else "degraded", "db": DB_PATH, "auto_seed": AUTO_SEED}


@app.get("/api/state", tags=["队名表"], summary="获取完整赛况、现用队名表、锁定状态与审计事件")
def get_state():
    return service.get_state(DB_PATH)


@app.get("/api/table", tags=["队名表"], summary="只取队名表与每场画面简称")
def get_table():
    snap = service.get_state(DB_PATH)
    return {
        "competition_name": snap["competition_name"],
        "teams": [
            {"team_id": t["team_id"], "team_name": t["team_name"],
             "short": t["short"], "locked": t["locked"], "aliases": t["aliases"]}
            for t in snap["teams"]
        ],
        "matches": snap["matches"],
        "locked_teams": snap["locked_teams"],
    }


@app.get("/api/events", tags=["审计"], summary="入账事件流（seq 即提交入账顺序）")
def get_events(limit: int = 100):
    return {"events": service.list_events(limit=min(limit, 500), db_path=DB_PATH)}


@app.post("/api/setup", tags=["受理"], summary="提交对阵与队伍（≤16，每队≤3 简称）并排出队名表")
def setup(payload: SetupIn):
    return service.setup_competition(payload, db_path=DB_PATH)


@app.post("/api/register", tags=["上屏登记"], summary="导播提交画面对阵+简称；与现用表相符才放行并锁定两队")
def register(payload: RegisterIn):
    return service.register_match(payload, db_path=DB_PATH)


@app.post("/api/swaps", tags=["临时换队"], summary="一次调整多场未上屏对阵；最小化保留队改名并返回改名清单")
def swap(payload: SwapIn):
    return service.apply_swap(payload, db_path=DB_PATH)


# ---- 票局与口播稿 ----

@app.post("/api/ballots", tags=["票局"], summary="给一场已上屏场次开票局（席位 3..15）")
def open_ballot(payload: BallotOpenIn):
    return ballot.open_ballot(payload, db_path=DB_PATH)


@app.get("/api/ballots", tags=["票局"], summary="列出票局（可按 status=open/closed 过滤）")
def list_ballots(status: str | None = None):
    return ballot.list_sessions(db_path=DB_PATH, status=status)


@app.get("/api/ballots/{session_id}", tags=["票局"], summary="查看某票局计票、锁定胜方与稿件")
def get_ballot(session_id: int):
    return ballot.get_session(session_id, db_path=DB_PATH)


@app.post("/api/ballots/{session_id}/votes", tags=["票局"], summary="按席位投票（再投即改投）")
def cast_vote(session_id: int, payload: VoteIn):
    return ballot.cast_vote(session_id, payload, db_path=DB_PATH)


@app.delete("/api/ballots/{session_id}/votes/{seat}", tags=["票局"], summary="撤掉某席位当前票")
def withdraw_vote(session_id: int, seat: int):
    return ballot.withdraw_vote(session_id, seat, db_path=DB_PATH)


@app.post("/api/scripts", tags=["口播稿"], summary="票数能锁定胜方时领取口播稿（同稿沿用原号）")
def claim_script(payload: ScriptClaimIn):
    return ballot.claim_script(payload, db_path=DB_PATH)


@app.get("/api/scripts", tags=["口播稿"], summary="列出全部口播稿及其编号/状态")
def list_scripts(session_id: int | None = None):
    return ballot.list_scripts(db_path=DB_PATH, session_id=session_id)


@app.get("/api/scripts/{number}", tags=["口播稿"], summary="按编号查稿能否播（playable）")
def get_script(number: int):
    return ballot.get_script(number, db_path=DB_PATH)


@app.post("/api/demo/ballot", tags=["演示"], summary="一键演示：登记 m1 后开 5 席票局")
def demo_ballot(body: DemoBallotIn | None = None):
    seats = body.seats if body else 5
    if not service.get_state(db_path=DB_PATH)["matches"]:
        service.seed_canonical(DB_PATH)
    table = service.get_state(db_path=DB_PATH)
    m1 = next((m for m in table["matches"] if m["match_id"] == "m1"), None)
    if m1 is None:
        raise ApiError(404, "MATCH_NOT_FOUND", "演示赛程中没有 m1")
    if not m1["registered"]:
        service.register_match(
            {"match_id": "m1", "home_team_id": m1["home_team_id"],
             "away_team_id": m1["away_team_id"],
             "home_short": m1["home_short"], "away_short": m1["away_short"]},
            db_path=DB_PATH,
        )
    return ballot.open_ballot({"match_id": "m1", "seats": seats}, db_path=DB_PATH)


# ---- /docs 演示一键动作（等价于用固定剧情调用上面的通用接口） ----

@app.post("/api/demo/seed", tags=["演示"], summary="载入内置 14 队 11 场演示赛程（会重置当前数据）")
def demo_seed(body: SeedIn | None = None):
    scenario = body.scenario if body else "canonical"
    if scenario == "infeasible":
        return service.setup_competition(seed.INFEASIBLE_SETUP, db_path=DB_PATH, event_type="seed")
    return service.seed_canonical(DB_PATH)


@app.post("/api/demo/reset", tags=["演示"], summary="清空全部状态")
def demo_reset():
    return service.reset_state(DB_PATH)


@app.post("/api/demo/cross-swap", tags=["演示"], summary="执行跨场改名批次 CROSS_SWAP（5 场调整，唯一最优改 t_xf2→火）")
def demo_cross_swap():
    return service.apply_swap(seed.cross_swap(), db_path=DB_PATH)


@app.post("/api/demo/race-swap", tags=["演示"], summary="执行撞击登记的 m1 换队批次 RACE_SWAP")
def demo_race_swap():
    return service.apply_swap(seed.race_swap(), db_path=DB_PATH)


@app.post("/api/demo/lock-preserve-swap", tags=["演示"], summary="执行含锁定队清风的 m5 调整批次")
def demo_lock_preserve_swap():
    return service.apply_swap(seed.lock_preserve_swap(), db_path=DB_PATH)


_INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>辩论赛导播 · 短队名表</title>
<style>
  body{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#0f172a;color:#e2e8f0}
  header{padding:20px 28px;background:#1e293b;border-bottom:1px solid #334155}
  h1{font-size:20px;margin:0 0 6px}
  a{color:#7dd3fc;margin-right:16px}
  main{padding:20px 28px;max-width:1100px;margin:auto}
  .cards{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:18px}
  .card{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:12px 16px;min-width:150px}
  .card b{font-size:22px;display:block;color:#fbbf24}
  table{border-collapse:collapse;width:100%;background:#1e293b;border-radius:10px;overflow:hidden}
  th,td{border-bottom:1px solid #334155;padding:8px 10px;text-align:left;font-size:14px}
  th{background:#0f172a;color:#94a3b8;font-weight:600}
  .lock{color:#f87171;font-weight:700}
  .ok{color:#4ade80}.bad{color:#f87171}
  button{background:#2563eb;color:#fff;border:0;border-radius:8px;padding:8px 14px;margin:4px 8px 4px 0;cursor:pointer}
  button.sec{background:#475569}
  pre{background:#020617;padding:12px;border-radius:8px;overflow:auto;max-height:360px;font-size:12px}
</style></head>
<body>
<header><h1>辩论赛导播 · 短队名表服务</h1>
<div><a href="/docs">📘 Swagger /docs</a><a href="/redoc">📕 ReDoc</a><a href="/api/state">/api/state</a><a href="/api/events">/api/events</a></div></header>
<main>
  <div class="cards">
    <div class="card">队伍数<b id="n-teams">-</b></div>
    <div class="card">场次<b id="n-matches">-</b></div>
    <div class="card">已上屏<b id="n-reg">-</b></div>
    <div class="card">锁定简称<b id="n-locked">-</b></div>
  </div>
  <p>
    <button onclick="act('/api/demo/seed','POST')">① 载入演示赛程</button>
    <button onclick="act('/api/demo/cross-swap','POST')">② 跨场换队改名</button>
    <button class="sec" onclick="ballotDemo()">③ 登记 m1 并开 5 席票局</button>
    <button class="sec" onclick="load()">刷新</button>
  </p>
  <h3>票局与口播稿</h3>
  <div id="ballot-hint">点「③」后可用 /docs 或下方按钮投票、领稿；稿件编号与能否播见下表。</div>
  <p id="ballot-actions"></p>
  <table><thead><tr><th>编号</th><th>票局</th><th>对阵</th><th>胜方</th><th>状态</th><th>可播</th><th>作废原因</th></tr></thead>
  <tbody id="scripts"></tbody></table>
  <h3>现用对阵与画面简称</h3>
  <table><thead><tr><th>场次</th><th>主队</th><th>画面简称</th><th></th><th>画面简称</th><th>客队</th><th>上屏</th></tr></thead>
  <tbody id="rows"></tbody></table>
  <h3>队伍名表</h3>
  <table><thead><tr><th>队伍</th><th>全称</th><th>报名简称</th><th>现用</th><th>锁定</th></tr></thead>
  <tbody id="teams"></tbody></table>
  <h3>最近入账事件</h3><pre id="events">loading…</pre>
</main>
<script>
async function load(){
  const s = await (await fetch('/api/state')).json();
  document.getElementById('n-teams').textContent = s.teams.length;
  document.getElementById('n-matches').textContent = s.matches.length;
  document.getElementById('n-reg').textContent = s.matches.filter(m=>m.registered).length;
  document.getElementById('n-locked').textContent = s.locked_teams.length;
  document.getElementById('rows').innerHTML = s.matches.map(m=>`<tr>
    <td>${m.match_id}</td><td>${m.home_team_id}</td>
    <td>${m.home_short??'—'}</td><td>vs</td><td>${m.away_short??'—'}</td><td>${m.away_team_id}</td>
    <td class="${m.registered?'lock':'ok'}">${m.registered?'已上屏':'未上屏'}</td></tr>`).join('');
  document.getElementById('teams').innerHTML = s.teams.map(t=>`<tr>
    <td>${t.team_id}${t.alternate?' <span class="bad">候补</span>':''}</td><td>${t.team_name}</td>
    <td>${t.aliases.join(' / ')}</td><td><b>${t.short??'—'}</b></td>
    <td class="${t.locked?'lock':''}">${t.locked?'🔒 '+ (t.locked_at??''):''}</td></tr>`).join('');
  document.getElementById('events').textContent = JSON.stringify(s.events.slice(0,12), null, 2);
  const bs = await (await fetch('/api/ballots')).json();
  const open = bs.sessions.find(x=>x.status==='open');
  const scripts = await (await fetch('/api/scripts')).json();
  document.getElementById('scripts').innerHTML = scripts.scripts.length
    ? scripts.scripts.map(sc=>`<tr>
        <td>${sc.number}</td><td>${sc.session_id}</td>
        <td>${sc.home_short} vs ${sc.away_short}</td><td><b>${sc.winner_short}</b></td>
        <td>${sc.status}</td>
        <td class="${sc.playable?'ok':'bad'}">${sc.playable?'可播':'不可播'}</td>
        <td>${sc.voided_reason??''}</td></tr>`).join('')
    : '<tr><td colspan="7">暂无口播稿</td></tr>';
  if (open) {
    const t = open.tally;
    document.getElementById('ballot-hint').textContent =
      `票局 #${open.session_id}（${open.match_id}）${t.cast}/${t.seats} 票，未交 ${t.uncast}；`
      + `${open.home_short}=${t.home_votes}，${open.away_short}=${t.away_votes}；`
      + `锁定胜方：${t.locked_winner_short??'无'}`;
    document.getElementById('ballot-actions').innerHTML =
      `<button onclick="vote(${open.session_id},1,'${open.home_team_id}')">1席投${open.home_short}</button>`
      + `<button onclick="vote(${open.session_id},2,'${open.away_team_id}')">2席投${open.away_short}</button>`
      + `<button onclick="claim(${open.session_id})">领口播稿</button>`;
  } else {
    document.getElementById('ballot-actions').innerHTML = '';
  }
}
async function ballotDemo(){
  const r = await fetch('/api/demo/ballot',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  const j = await r.json().catch(()=>null);
  alert(r.ok ? '已开票局' : ('失败：'+JSON.stringify(j?.error??j)));
  await load();
}
async function vote(sid, seat, team){
  const r = await fetch(`/api/ballots/${sid}/votes`,{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({seat, team_id:team})});
  const j = await r.json().catch(()=>null);
  alert(r.ok ? `第${seat}席已投` : ('失败：'+JSON.stringify(j?.error??j)));
  await load();
}
async function claim(sid){
  const r = await fetch('/api/scripts',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({session_id:sid})});
  const j = await r.json().catch(()=>null);
  alert(r.ok ? `口播稿编号 ${j.number}` : ('不能领稿：'+JSON.stringify(j?.error??j)));
  await load();
}
async function act(url, method){
  const r = await fetch(url,{method});
  const j = await r.json().catch(()=>null);
  alert(r.ok ? ('操作成功：'+url) : ('被退回/冲突：'+JSON.stringify(j?.error??j)));
  await load();
}
load();
</script>
</body></html>"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index():
    return HTMLResponse(_INDEX_HTML)


# 便于 ``python -m app.main`` 直接启动
if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000)
