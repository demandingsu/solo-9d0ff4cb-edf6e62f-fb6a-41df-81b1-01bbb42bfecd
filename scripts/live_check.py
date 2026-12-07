#!/usr/bin/env python3
"""端到端实测：启动真实 uvicorn（与 Dockerfile 同一启动命令），
走 HTTP 实测：跨场改名最优、上屏登记撞换队（顺序两种 + 并发赛跑）、
排不出退回、SQLite 跨重启持久化。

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
    env["PYTHONPATH"] = str(ROOT)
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

        # 6. 持久化：重启进程，同一 SQLite 文件（换新端口避免 TIME_WAIT）
        log("\n[6] SQLite 持久化：重启 uvicorn（同一 DB 文件）")
        stop_server(proc)
        port2 = free_port()
        base2 = f"http://127.0.0.1:{port2}"
        proc = start_server(db_path, port2)
        with httpx.Client(base_url=base2, timeout=30) as cli:
            st = cli.get("/api/state").json()
            names = {t["team_id"]: t["short"] for t in st["teams"]}
            check("重启后 infeasible 演示赛状态仍在（t_y/t_z=同阈）",
                  names.get("t_y") == "同阈" and names.get("t_z") == "同阈")
            ev = cli.get("/api/events").json()["events"]
            check("审计事件跨重启保留", any(e["type"] == "swap_rejected" for e in ev))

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
