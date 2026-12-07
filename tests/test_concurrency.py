"""登记与换队并发提交：真线程 + 同一 SQLite 文件，验证按入账状态线性化。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import seed, service
from app.models import RegisterIn


def _m1_register_payload() -> RegisterIn:
    # 规范赛程中 m1 的初始画面（与 seed.CANONICAL_SETUP 一致）
    return RegisterIn(
        match_id="m1",
        home_team_id="t_qf",
        away_team_id="t_my",
        home_short="清风",
        away_short="明月",
    )


def _race_once(db_path: str, round_no: int) -> dict:
    service.setup_competition(seed.canonical_setup(), db_path=db_path)
    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def do_register():
        barrier.wait(timeout=10)
        try:
            res = service.register_match(_m1_register_payload(), db_path=db_path)
            outcomes["register"] = {"ok": True, "idempotent": res.get("idempotent", False),
                                    "seq": res.get("event_seq")}
        except service.ApiError as e:
            outcomes["register"] = {"ok": False, "code": e.code, "status": e.status_code}

    def do_swap():
        barrier.wait(timeout=10)
        try:
            res = service.apply_swap(seed.race_swap(), db_path=db_path)
            outcomes["swap"] = {"ok": True, "renamed": res["renamed_count"],
                                "seq": res.get("event_seq")}
        except service.ApiError as e:
            outcomes["swap"] = {"ok": False, "code": e.code, "status": e.status_code}

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_r = pool.submit(do_register)
        fut_s = pool.submit(do_swap)
        fut_r.result(timeout=60)
        fut_s.result(timeout=60)

    state = service.get_state(db_path=db_path)
    m1 = next(m for m in state["matches"] if m["match_id"] == "m1")
    events = service.list_events(limit=50, db_path=db_path)
    return {"round": round_no, "outcomes": outcomes, "m1": m1,
            "locked": sorted(t["team_id"] for t in state["teams"] if t["locked"]),
            "events": events}


def test_register_and_swap_race_is_linearizable(db_path):
    results = [_race_once(db_path, i) for i in range(10)]

    register_wins = swap_wins = 0
    for r in results:
        reg = r["outcomes"]["register"]
        swp = r["outcomes"]["swap"]
        # 每次赛跑必须恰好一个写操作成功、另一个被明确拒绝
        assert reg["ok"] != swp["ok"], f"round {r['round']}: {r['outcomes']}"

        if reg["ok"]:
            register_wins += 1
            # 登记先入账：m1 保持原对阵且已上屏，qf/my 被锁；换队因目标已上屏被退回
            assert r["m1"]["registered"] is True
            assert (r["m1"]["home_team_id"], r["m1"]["away_team_id"]) == ("t_qf", "t_my")
            assert set(r["locked"]) == {"t_qf", "t_my"}
            assert swp["ok"] is False and swp["code"] == "SWAP_TARGET_SCREENED"
            # 入账留痕：register 成功事件 + swap_rejected(SCREENED)
            assert any(e["type"] == "register" for e in r["events"])
            assert any(e["type"] == "swap_rejected" and
                       e["result"]["code"] == "SWAP_TARGET_SCREENED" for e in r["events"])
        else:
            swap_wins += 1
            # 换队先入账：m1 已换成 qf/bh 且未上屏；旧画面登记按新状态核验被拒
            assert r["m1"]["registered"] is False
            assert (r["m1"]["home_team_id"], r["m1"]["away_team_id"]) == ("t_qf", "t_bh")
            assert r["locked"] == []
            assert reg["ok"] is False and reg["code"] == "REGISTRATION_MISMATCH"
            # 入账留痕：swap 成功事件（登记核验失败不落事件、状态不变）
            assert any(e["type"] == "swap" for e in r["events"])

    # 10 轮并发下两种入账顺序都应出现（调度 + 写锁等待）；
    # 即使极端调度只出现单一顺序，上面的逐轮线性化不变量仍然成立。
    assert register_wins + swap_wins == 10
    print(f"\n[race] register-first={register_wins}, swap-first={swap_wins}")
    # 强校验：本轮调度环境下两种顺序至少各出现一次（若环境极端偏斜可放宽）
    assert register_wins >= 1 and swap_wins >= 1, "并发赛跑未覆盖两种入账顺序"


def test_concurrent_registrations_same_match_are_idempotent_or_conflict(db_path):
    service.setup_competition(seed.canonical_setup(), db_path=db_path)
    payload = _m1_register_payload()
    barrier = threading.Barrier(4)
    results = []
    lock = threading.Lock()

    def one():
        barrier.wait(timeout=10)
        try:
            res = service.register_match(payload, db_path=db_path)
            with lock:
                results.append(("ok", res.get("idempotent", False)))
        except service.ApiError as e:
            with lock:
                results.append(("err", e.code))

    threads = [threading.Thread(target=one) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    oks = [r for r in results if r[0] == "ok"]
    assert len(oks) == 4  # 首个登记 + 其余幂等
    state = service.get_state(db_path=db_path)
    m1 = next(m for m in state["matches"] if m["match_id"] == "m1")
    assert m1["registered"] is True
    assert sorted(t["team_id"] for t in state["teams"] if t["locked"]) == ["t_my", "t_qf"]
