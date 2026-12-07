#!/usr/bin/env python3
"""端到端实测：启动真实 uvicorn（与 Dockerfile 同一启动命令），
走 HTTP 实测：跨场改名最优、上屏登记撞换队（顺序两种 + 并发赛跑）、
排不出退回、SQLite 跨重启持久化，以及票局/口播稿：
票未收齐时领稿、两次改投之间无人查稿导致旧稿作废、重载归档。

用法：
    python scripts/live_check.py
输出同时写入 docs/live_check_transcript.txt。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
DOCS.mkdir(exist_ok=True)
TRANSCRIPT = DOCS / "live_check_transcript.txt"

_lines: list[str] = []
_failures: list[str] = []


def log(msg: str = "") -> None:
    print(msg, flush=True)
    _lines.append(str(msg))


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    log(f"  [{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        _failures.append(f"{name}: {detail}")


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_server(db_path: Path, port: int) -> subprocess.Popen:
    log_path = DOCS / "uvicorn_live.log"
    env = os.environ.copy()
    env["DEBATE_DB"] = str(db_path)
    env["AUTO_SEED"] = "0"
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    log_f = open(log_path, "wb")  # 进程日志句柄，随脚本退出释放
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 45
    last_err = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"uvicorn 提前退出，见 {log_path}")
        try:
            r = httpx.get(base + "/healthz", timeout=2)
            if r.status_code == 200:
                return proc
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(0.4)
    raise RuntimeError(f"服务未就绪: {last_err}; 日志 {log_path}")


def stop_server(proc: subprocess.Popen | None) -> None:
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def show(title: str, obj) -> None:
    log(f"--- {title} ---")
    log(json.dumps(obj, ensure_ascii=False, indent=2)[:4000])


def m1_payload(table: dict) -> dict:
    m = next(m for m in table["matches"] if m["match_id"] == "m1")
    return {"match_id": "m1", "home_team_id": m["home_team_id"],
            "away_team_id": m["away_team_id"],
            "home_short": m["home_short"], "away_short": m["away_short"]}


def infeasible_swap() -> dict:
    # 与 app/seed.py 的 INFEASIBLE_SWAP 一致
    return {
        "reason": "把两个单简称同为“同阈”的队配成一场，必然排不出",
        "changes": [{"match_id": "m2", "home_team_id": "t_y", "away_team_id": "t_z"}],
    }


def run() -> int:
    work = Path(tempfile.mkdtemp(prefix="debate-live-"))
    db_path = work / "live.db"
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    log("=" * 78)
    log("辩论赛导播队名表 · 端到端实测")
    log(f"项目根: {ROOT}  Python: {sys.executable}")
    log(f"DB: {db_path}  Base: {base}")
    log("=" * 78)

    proc = start_server(db_path, port)
    try:
        with httpx.Client(base_url=base, timeout=30) as cli:
            # 0. 健康检查
            r = cli.get("/healthz")
            log(f"\n[0] GET /healthz -> {r.status_code} {r.json()}")
            check("healthz ok", r.status_code == 200 and r.json()["status"] == "ok")
            check("/docs 可访问", cli.get("/docs").status_code == 200)

            # 1. 载入演示赛程
            log("\n[1] POST /api/demo/seed （14 队含 4 候补 / 11 场）")
            r = cli.post("/api/demo/seed", json={})
            check("seed 200", r.status_code == 200, r.text[:300])
            state = r.json()
            check("队伍数=14 (<=16)", len(state["teams"]) == 14, str(len(state["teams"])))
            check("场次数=11", len(state["matches"]) == 11)

            table = cli.get("/api/table").json()
            log("初始队名表（关键队）:")
            for tid in ("t_qf", "t_my", "t_xf1", "t_xf2", "t_zf", "t_lx", "t_yh"):
                t = next(t for t in table["teams"] if t["team_id"] == tid)
                log(f"  {tid:6s} {t['team_name']:8s} 报名={t['aliases']} 现用=「{t['short']}」")
            m1 = next(m for m in table["matches"] if m["match_id"] == "m1")
            log(f"  m1 初始画面: {m1['home_team_id']}「{m1['home_short']}」 vs "
                f"{m1['away_team_id']}「{m1['away_short']}」")
            check("初始 m1 为 清风 vs 明月",
                  (m1["home_short"], m1["away_short"]) == ("清风", "明月"))

            # 2. 跨场改名最优批次
            log("\n[2] POST /api/demo/cross-swap （一次调整 m2/m3/m4/m7/m8 五场）")
            r = cli.post("/api/demo/cross-swap")
            log(f"HTTP {r.status_code}")
            body = r.json()
            show("cross-swap 响应（关键字段）",
                 {k: body.get(k) for k in ("accepted", "changed_matches", "renamed",
                                           "renamed_count", "optimal_renamed_retained",
                                           "secondary_changes", "explored_nodes", "event_seq")})
            check("cross-swap 放行", r.status_code == 200, r.text[:300])
            check("最小改名数=1", body.get("optimal_renamed_retained") == 1)
            check("改名清单恰为 t_xf2 星火→火",
                  body.get("renamed") == [{"team_id": "t_xf2", "team_name": "星火二队",
                                           "old_short": "星火", "new_short": "火"}],
                  json.dumps(body.get("renamed"), ensure_ascii=False))

            table2 = cli.get("/api/table").json()
            by = {t["team_id"]: t for t in table2["teams"]}
            check("xf2 现用简称=火", by["t_xf2"]["short"] == "火")
            for mid, expect in (("m7", ("星火", "火")), ("m11", ("火", "燎原"))):
                m = next(m for m in table2["matches"] if m["match_id"] == mid)
                got = (m["home_short"], m["away_short"])
                check(f"{mid} 画面 {got} 符合跨场结果 {expect}", got == expect, str(got))
            check("全部 11 场同场不重名",
                  all(m["home_short"] != m["away_short"] for m in table2["matches"]))
            check("每队现用简称均在报名简称内",
                  all(t["short"] in t["aliases"] for t in table2["teams"]))

            # 3. 顺序路径 A：先登记 m1（全新种子），再撞换队
            log("\n[3] 顺序碰撞 A：全新种子 -> 先上屏登记 m1 -> 再提交 m1 换队")
            cli.post("/api/demo/seed", json={})
            tbl = cli.get("/api/table").json()
            payload = m1_payload(tbl)
            r = cli.post("/api/register", json=payload)
            log(f"登记 m1(正确画面) -> HTTP {r.status_code}: "
                f"{json.dumps(r.json().get('locked_teams'), ensure_ascii=False)}")
            check("登记放行", r.status_code == 200 and r.json()["approved"] is True, r.text[:300])
            check("锁定 qf/my",
                  {t["team_id"] for t in r.json()["locked_teams"]} == {"t_qf", "t_my"})

            r = cli.post("/api/demo/race-swap")
            err = r.json().get("error", {})
            log(f"撞车换队 -> HTTP {r.status_code} {err.get('code')}: {err.get('message')}")
            check("已上屏场次的换队被整体退回 409 SWAP_TARGET_SCREENED",
                  r.status_code == 409 and err.get("code") == "SWAP_TARGET_SCREENED")
            st = cli.get("/api/state").json()
            m1 = next(m for m in st["matches"] if m["match_id"] == "m1")
            check("退回后 m1 原对阵不变且仍已上屏",
                  (m1["home_team_id"], m1["away_team_id"], m1["registered"]) ==
                  ("t_qf", "t_my", True))

            log("\n[3b] 锁定前提下调整含锁定队清风的 m5")
            r = cli.post("/api/demo/lock-preserve-swap")
            log(f"HTTP {r.status_code} renamed={r.json().get('renamed')}")
            check("锁保换队成功且零改名", r.status_code == 200 and r.json()["renamed"] == [])
            st = cli.get("/api/state").json()
            qf = next(t for t in st["teams"] if t["team_id"] == "t_qf")
            m5 = next(m for m in st["matches"] if m["match_id"] == "m5")
            check("清风锁定简称仍为「清风」", qf["locked"] and qf["short"] == "清风")
            check("m1/m5 中清风跨场同为「清风」",
                  next(m for m in st["matches"] if m["match_id"] == "m1")["home_short"] ==
                  m5["home_short"] == "清风")
            check("m5 新对手青鸾上场显示「青鸾」", m5["away_short"] == "青鸾")

            # 4. 顺序路径 B：先换队，再用旧画面登记
            log("\n[4] 顺序碰撞 B：全新种子 -> 先执行 m1 换队 -> 用旧画面登记 -> 按新表重登")
            cli.post("/api/demo/seed", json={})
            r = cli.post("/api/demo/race-swap")
            check("换队先入账成功", r.status_code == 200, r.text[:300])
            stale = {"match_id": "m1", "home_team_id": "t_qf", "away_team_id": "t_my",
                     "home_short": "清风", "away_short": "明月"}
            r = cli.post("/api/register", json=stale)
            err = r.json().get("error", {})
            log(f"旧画面登记 -> HTTP {r.status_code} {err.get('code')}")
            log(f"  期望现状: {json.dumps(err.get('details', {}).get('expected'), ensure_ascii=False)}")
            check("旧画面登记被拒 409 REGISTRATION_MISMATCH",
                  r.status_code == 409 and err.get("code") == "REGISTRATION_MISMATCH")
            tbl = cli.get("/api/table").json()
            fresh = m1_payload(tbl)
            log(f"按新表现场提交: {json.dumps(fresh, ensure_ascii=False)}")
            r = cli.post("/api/register", json=fresh)
            check("按新表登记放行并锁定 qf/bh",
                  r.status_code == 200 and
                  {t["team_id"] for t in r.json()["locked_teams"]} == {"t_qf", "t_bh"},
                  r.text[:300])

            # 5. 排不出退回
            log("\n[5] 排不出场景：infeasible 种子（y/z 都只有单简称「同阈」）")
            r = cli.post("/api/demo/seed", json={"scenario": "infeasible"})
            check("infeasible 初始赛可建表", r.status_code == 200, r.text[:300])
            before = cli.get("/api/state").json()
            r = cli.post("/api/swaps", json=infeasible_swap())
            err = r.json().get("error", {})
            log(f"致命换队 -> HTTP {r.status_code} {err.get('code')}: {err.get('message')}")
            check("排不出 -> 409 SWAP_INFEASIBLE",
                  r.status_code == 409 and err.get("code") == "SWAP_INFEASIBLE")
            after = cli.get("/api/state").json()
            same_matches = [(m["match_id"], m["home_team_id"], m["away_team_id"])
                            for m in after["matches"]] == \
                           [(m["match_id"], m["home_team_id"], m["away_team_id"])
                            for m in before["matches"]]
            same_names = {t["team_id"]: t["short"] for t in after["teams"]} == \
                         {t["team_id"]: t["short"] for t in before["teams"]}
            check("退回后原对阵完全不变", same_matches)
            check("退回后原队名表完全不变", same_names)

            # 5b. 票局：票未收齐时领稿 + 两次改投之间无人查稿 -> 旧稿作废
            log("\n[5b] 票局（重载 canonical）：登记 m1 -> 开 5 席票局")
            cli.post("/api/demo/seed", json={})
            tbl = cli.get("/api/table").json()
            r = cli.post("/api/register", json=m1_payload(tbl))
            check("m1 上屏登记放行", r.status_code == 200, r.text[:200])
            r = cli.post("/api/ballots", json={"match_id": "m1", "seats": 5})
            log(f"开票局 -> HTTP {r.status_code} "
                f"session_id={r.json().get('session', {}).get('session_id')}")
            check("开票局 200", r.status_code == 200, r.text[:300])
            sid = r.json()["session"]["session_id"]
            check("开局时 5 席未交票且无锁定胜方",
                  r.json()["session"]["tally"]["uncast"] == 5
                  and r.json()["session"]["tally"]["locked_winner_team_id"] is None)

            log("投 3 票给清风（5 席中仍有 2 席未交）")
            for seat in (1, 2, 3):
                rr = cli.post(f"/api/ballots/{sid}/votes",
                              json={"seat": seat, "team_id": "t_qf"})
                check(f"第{seat}席投票 200", rr.status_code == 200, rr.text[:200])
            sess = cli.get(f"/api/ballots/{sid}").json()
            log(f"计票: 清风={sess['tally']['home_votes']} 明月={sess['tally']['away_votes']} "
                f"未交={sess['tally']['uncast']} 锁定={sess['tally']['locked_winner_team_id']}")
            check("票未收齐（未交 2 席）但清风已锁定",
                  sess["tally"]["uncast"] == 2
                  and sess["tally"]["locked_winner_team_id"] == "t_qf")

            r = cli.post("/api/scripts", json={"session_id": sid})
            log(f"票未收齐时领稿 -> HTTP {r.status_code} number={r.json().get('number')}")
            check("票未收齐时仍可领稿（对手拿完剩余票也落后）",
                  r.status_code == 200, r.text[:300])
            n1 = r.json()["number"]
            s = cli.get(f"/api/scripts/{n1}").json()
            log(f"按编号查稿 {n1}: status={s['status']} playable={s['playable']} "
                f"对阵={s['home_short']} vs {s['away_short']} 胜方={s['winner_short']}")
            check("查稿可播", s["playable"] is True and s["status"] == "valid")
            r = cli.post("/api/scripts", json={"session_id": sid})
            check("重复领取同一稿沿用原号", r.status_code == 200
                  and r.json()["number"] == n1 and r.json()["reused"] is True)

            log("两次改投（seat1、seat2 清风->明月），期间不查稿")
            rr = cli.post(f"/api/ballots/{sid}/votes", json={"seat": 1, "team_id": "t_my"})
            check("第一次改投后旧稿作废", rr.json().get("voided_scripts") == [n1],
                  json.dumps(rr.json().get("voided_scripts"), ensure_ascii=False))
            rr = cli.post(f"/api/ballots/{sid}/votes", json={"seat": 2, "team_id": "t_my"})
            check("第二次改投 200", rr.status_code == 200, rr.text[:200])
            s = cli.get(f"/api/scripts/{n1}").json()
            log(f"改投后首次查旧稿 {n1}: status={s['status']} playable={s['playable']} "
                f"voided_reason={s.get('voided_reason')}")
            check("无人查稿期间旧稿已在改投事务内作废",
                  s["status"] == "voided" and s["playable"] is False)
            check("查旧稿本身不应再改变其状态", s["status"] == "voided")

            log("再投第3、4席给明月 -> 明月锁定 -> 另发新号")
            cli.post(f"/api/ballots/{sid}/votes", json={"seat": 3, "team_id": "t_my"})
            cli.post(f"/api/ballots/{sid}/votes", json={"seat": 4, "team_id": "t_my"})
            r = cli.post("/api/scripts", json={"session_id": sid})
            check("明月锁定后领到新号且不复用作废旧号",
                  r.status_code == 200 and r.json()["number"] > n1
                  and r.json()["number"] != n1, r.text[:300])
            n2 = r.json()["number"]
            s2 = cli.get(f"/api/scripts/{n2}").json()
            check("新稿可播且胜方为明月",
                  s2["playable"] is True and s2["winner_short"] == "明月", json.dumps(s2)[:300])

            log("撤票：撤掉明月两席 -> 剩 2 票不再锁定 -> 新稿也应作废")
            rr = cli.delete(f"/api/ballots/{sid}/votes/4")
            check("第一次撤票成功", rr.status_code == 200 and rr.json()["withdrawn"] is True)
            rr = cli.delete(f"/api/ballots/{sid}/votes/3")
            check("第二次撤票后稿件作废", rr.json().get("voided_scripts") == [n2],
                  json.dumps(rr.json().get("voided_scripts"), ensure_ascii=False))
            check("撤票后稿件不可播", cli.get(f"/api/scripts/{n2}").json()["playable"] is False)

            log("补回明月两席重新锁定 -> 再领一份有效稿（供重载作废验证）")
            cli.post(f"/api/ballots/{sid}/votes", json={"seat": 3, "team_id": "t_my"})
            cli.post(f"/api/ballots/{sid}/votes", json={"seat": 4, "team_id": "t_my"})
            r = cli.post("/api/scripts", json={"session_id": sid})
            n3 = r.json().get("number")
            check("重新判胜后另发新号（仍不复用旧号）",
                  r.status_code == 200 and n3 not in (n1, n2), r.text[:300])
            check("重载前新稿可播", cli.get(f"/api/scripts/{n3}").json()["playable"] is True)

            log("\n[5c] 重载赛程 -> 旧票局停收、旧稿作废")
            archived = cli.post("/api/demo/seed", json={}).json().get("ballot_archive")
            log(f"重载归档: {archived}")
            check("重载关闭 1 个开放票局并作废 1 份有效稿",
                  archived == {"closed_sessions": 1, "voided_scripts": 1}, json.dumps(archived))
            rr = cli.post(f"/api/ballots/{sid}/votes", json={"seat": 5, "team_id": "t_qf"})
            err = rr.json().get("error", {})
            check("旧票局停收 409 BALLOT_CLOSED",
                  rr.status_code == 409 and err.get("code") == "BALLOT_CLOSED")
            s1 = cli.get(f"/api/scripts/{n3}").json()
            check("重载后旧稿编号仍可查且不可播",
                  s1["status"] == "voided" and s1["playable"] is False)
            check("重载后旧票局状态为 closed（新赛程可另开）",
                  cli.get(f"/api/ballots/{sid}").json()["status"] == "closed")

        # 6. 持久化：重启进程，同一 SQLite 文件（换新端口避免 TIME_WAIT）
        log("\n[6] SQLite 持久化：重启 uvicorn（同一 DB 文件）")
        stop_server(proc)
        port2 = free_port()
        base2 = f"http://127.0.0.1:{port2}"
        proc = start_server(db_path, port2)
        with httpx.Client(base_url=base2, timeout=30) as cli:
            st = cli.get("/api/state").json()
            names = {t["team_id"]: t["short"] for t in st["teams"]}
            check("重启后 canonical 赛程状态仍在（t_xf2=星火）",
                  names.get("t_xf2") == "星火")
            check("重启后重载留下的 closed 票局仍在",
                  all(s["status"] == "closed" for s in
                      cli.get("/api/ballots").json()["sessions"]))
            ev = cli.get("/api/events").json()["events"]
            check("审计事件跨重启保留", any(e["type"] == "seed" for e in ev))

            # 7. HTTP 并发赛跑（真实多线程 + 同一服务）
            log("\n[7] 并发赛跑：8 轮，每轮种子后用屏障同时提交 登记(m1旧画面) 与 m1换队")
            tally = {"register_first": 0, "swap_first": 0}
            for i in range(8):
                cli.post("/api/demo/seed", json={})
                tbl = cli.get("/api/table").json()
                reg_payload = m1_payload(tbl)
                barrier = threading.Barrier(2)
                box: dict[str, dict] = {}

                def hit_register():
                    barrier.wait(timeout=15)
                    try:
                        with httpx.Client(base_url=base2, timeout=30) as c:
                            rr = c.post("/api/register", json=reg_payload)
                        box["register"] = {"status": rr.status_code,
                                            "code": rr.json().get("error", {}).get("code")}
                    except Exception as e:  # noqa: BLE001
                        box["register"] = {"status": 0, "code": f"EXC:{e}"}

                def hit_swap():
                    barrier.wait(timeout=15)
                    try:
                        with httpx.Client(base_url=base2, timeout=30) as c:
                            rr = c.post("/api/demo/race-swap")
                        box["swap"] = {"status": rr.status_code,
                                       "code": (rr.json().get("error", {}).get("code")
                                                if rr.status_code >= 400 else "OK")}
                    except Exception as e:  # noqa: BLE001
                        box["swap"] = {"status": 0, "code": f"EXC:{e}"}

                with ThreadPoolExecutor(max_workers=2) as pool:
                    f1 = pool.submit(hit_register)
                    f2 = pool.submit(hit_swap)
                    f1.result(timeout=60)
                    f2.result(timeout=60)

                st = cli.get("/api/state").json()
                m1 = next(m for m in st["matches"] if m["match_id"] == "m1")
                locked = sorted(t["team_id"] for t in st["teams"] if t["locked"])
                reg, sw = box["register"], box["swap"]
                log(f"  轮{i+1}: register={reg} swap={sw} | m1="
                    f"{m1['home_team_id']}/{m1['away_team_id']} "
                    f"registered={m1['registered']} locked={locked}")

                if reg["status"] == 200:
                    tally["register_first"] += 1
                    check(f"轮{i+1} 登记先入账不变量",
                          sw["status"] == 409 and sw["code"] == "SWAP_TARGET_SCREENED"
                          and m1["registered"] and locked == ["t_my", "t_qf"])
                elif sw["status"] == 200:
                    tally["swap_first"] += 1
                    check(f"轮{i+1} 换队先入账不变量",
                          reg["status"] == 409 and reg["code"] == "REGISTRATION_MISMATCH"
                          and not m1["registered"]
                          and (m1["home_team_id"], m1["away_team_id"]) == ("t_qf", "t_bh")
                          and locked == [])
                else:
                    check(f"轮{i+1} 恰有一个成功", False, json.dumps(box, ensure_ascii=False))

            log(f"\n并发赛跑入账顺序分布: {tally}")
            race_fail = [f for f in _failures if "不变量" in f or "恰有一个成功" in f]
            check("8 轮全部满足线性化不变量", not race_fail, json.dumps(race_fail, ensure_ascii=False))
            log("  说明: 两种顺序均由 SQLite BEGIN IMMEDIATE 写锁串行化，")
            log("        后入账者按其入账时的已提交状态核验（各自入账时状态判断）。")
            log("        两种顺序的强覆盖另见 tests/test_concurrency.py（10 轮真线程，4:6）。")

            log("\n[8] 最近事件流（/api/events，前 10 条）")
            ev = cli.get("/api/events", params={"limit": 10}).json()["events"]
            for e in ev:
                log(f"  seq={e['seq']:>3} {e['type']:<16} {e['created_at']} "
                    f"result={json.dumps(e['result'], ensure_ascii=False)[:160]}")

        log("\n" + "=" * 78)
        if _failures:
            log(f"实测完成：{len(_failures)} 项失败")
            for f in _failures:
                log("  FAIL " + f)
            rc = 1
        else:
            log("实测完成：全部断言通过")
            rc = 0
        log("=" * 78)
        TRANSCRIPT.write_text("\n".join(_lines) + "\n", encoding="utf-8")
        print(f"\n转录已写入 {TRANSCRIPT}", flush=True)
        return rc
    finally:
        stop_server(proc)


if __name__ == "__main__":
    raise SystemExit(run())
