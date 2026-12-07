"""票局并发：领稿与改投按入账顺序判断；两席并发改投之间无人查稿也不会漏作废。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from app import ballot, seed, service
from app.errors import ApiError


def _screen_m1(db_path: str, seats: int = 5) -> int:
    service.setup_competition(seed.canonical_setup(), db_path=db_path)
    table = service.get_state(db_path=db_path)
    m1 = next(m for m in table["matches"] if m["match_id"] == "m1")
    service.register_match({"match_id": "m1", "home_team_id": m1["home_team_id"],
                            "away_team_id": m1["away_team_id"],
                            "home_short": m1["home_short"], "away_short": m1["away_short"]},
                           db_path=db_path)
    return ballot.open_ballot({"match_id": "m1", "seats": seats},
                              db_path=db_path)["session"]["session_id"]


def _vote(db_path: str, sid: int, seat: int, team: str) -> dict:
    try:
        r = ballot.cast_vote(sid, {"seat": seat, "team_id": team}, db_path=db_path)
        return {"ok": True, "voided": r["voided_scripts"], "seq": r["event_seq"],
                "previous": r["previous_team_id"]}
    except ApiError as e:
        return {"ok": False, "code": e.code}


def test_claim_and_vote_race_is_linearized(db_path):
    """同一时刻领稿(已锁定的清风)与一席投给明月；两种入账顺序都自洽。"""
    sid = _screen_m1(db_path)
    for seat in (1, 2, 3):
        _vote(db_path, sid, seat, "t_qf")
    n1 = ballot.claim_script({"session_id": sid}, db_path=db_path)["number"]

    barrier = threading.Barrier(2)
    box: dict[str, dict] = {}

    def do_claim():
        barrier.wait(timeout=10)
        try:
            r = ballot.claim_script({"session_id": sid}, db_path=db_path)
            box["claim"] = {"ok": True, "number": r["number"], "reused": r["reused"],
                            "seq": r["event_seq"]}
        except ApiError as e:
            box["claim"] = {"ok": False, "code": e.code}

    def do_vote():
        barrier.wait(timeout=10)
        # 第 4 席投明月：清风 3 / 明月 1 / 未交 1，清风仍锁定
        box["vote"] = _vote(db_path, sid, 4, "t_my")

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_claim)
        f2 = pool.submit(do_vote)
        f1.result(timeout=30)
        f2.result(timeout=30)

    # 这一票没有动摇胜方，所以无论谁先入账稿件都仍有效；重复领稿沿用原号
    assert box["vote"]["ok"] is True and box["claim"]["ok"] is True
    assert box["claim"]["number"] == n1 and box["claim"]["reused"] is True
    script = ballot.get_script(n1, db_path=db_path)
    assert script["status"] == "valid" and script["playable"] is True
    assert box["claim"]["seq"] != box["vote"]["seq"]


def test_claim_race_with_flipping_vote_obeys_commit_order(db_path):
    """同时领稿(清风) + 一席改投使明月锁定：按入账顺序，要么领稿成功，
    要么稿件被同一事务作废、领稿被拒。"""
    # 先让票况 2-2（5 席：无人锁定），然后并发 [领稿清风] 与 [第5席投清风]。
    # 若投票先入账 -> 清风 3 锁定，领稿成功；若领稿先入账 -> 未锁定，被拒。
    # 两种顺序都由入账时状态决定。
    sid = _screen_m1(db_path)
    for seat, team in ((1, "t_qf"), (2, "t_qf"), (3, "t_my"), (4, "t_my")):
        _vote(db_path, sid, seat, team)
    barrier = threading.Barrier(2)
    box: dict[str, dict] = {}

    def do_claim():
        barrier.wait(timeout=10)
        try:
            r = ballot.claim_script({"session_id": sid}, db_path=db_path)
            box["claim"] = {"ok": True, "number": r["number"], "seq": r["event_seq"]}
        except ApiError as e:
            box["claim"] = {"ok": False, "code": e.code}

    def do_vote():
        barrier.wait(timeout=10)
        box["vote"] = _vote(db_path, sid, 5, "t_qf")

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_claim)
        f2 = pool.submit(do_vote)
        f1.result(timeout=30)
        f2.result(timeout=30)

    assert box["vote"]["ok"] is True
    claim, vote = box["claim"], box["vote"]
    if claim["ok"]:
        # 投票先入账：领稿读到已锁定的清风
        assert vote["seq"] < claim["seq"]
        assert ballot.get_script(claim["number"], db_path=db_path)["playable"] is True
    else:
        # 领稿先入账（当时未锁定被拒，无事件）；随后那一票才入账
        assert claim["code"] == "WINNER_NOT_LOCKED"
        assert vote["seq"] is not None
        # 票收齐后此时再领即成功
        again = ballot.claim_script({"session_id": sid}, db_path=db_path)
        assert again["reused"] is False and again["number"] >= 1


def test_two_vote_changes_between_checks_void_script(db_path):
    """题面要求实测的场景：领稿后两次改投之间无人查稿，旧稿必须已作废。"""
    sid = _screen_m1(db_path)
    for seat in (1, 2, 3):
        _vote(db_path, sid, seat, "t_qf")
    n1 = ballot.claim_script({"session_id": sid}, db_path=db_path)["number"]
    assert ballot.get_script(n1, db_path=db_path)["playable"] is True

    # 两次改投（期间没有 GET /api/scripts）：seat1、seat2 清风 -> 明月
    r1 = _vote(db_path, sid, 1, "t_my")
    r2 = _vote(db_path, sid, 2, "t_my")
    # 清风 1 / 明月 2 / 未交 2：明月不锁定（2*2>5 不成立），第一投后旧稿即作废
    assert r1["voided"] == [n1]
    assert r2["voided"] == []
    chk = ballot.get_script(n1, db_path=db_path)
    assert chk["status"] == "voided" and chk["playable"] is False
    assert chk["tally"]["locked_winner_team_id"] is None

    # 再补一票给明月(3票)锁定，领新稿得新号
    assert _vote(db_path, sid, 3, "t_my")["ok"] is True
    claim = ballot.claim_script({"session_id": sid}, db_path=db_path)
    assert claim["number"] == n1 + 1 and claim["reused"] is False
    assert ballot.get_script(claim["number"], db_path=db_path)["playable"] is True


def test_concurrent_flip_votes_never_leave_stale_playable_script(db_path):
    """两席并发改投（翻盘）之间无人查稿：串行化后旧稿必须已被作废。"""
    sid = _screen_m1(db_path)
    for seat in (1, 2, 3):
        _vote(db_path, sid, seat, "t_qf")
    n1 = ballot.claim_script({"session_id": sid}, db_path=db_path)["number"]

    barrier = threading.Barrier(2)
    results: list[dict] = []
    lock = threading.Lock()

    def flip(seat: int):
        barrier.wait(timeout=10)
        r = _vote(db_path, sid, seat, "t_my")
        with lock:
            results.append(r)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(flip, 1)
        f2 = pool.submit(flip, 2)
        f1.result(timeout=30)
        f2.result(timeout=30)

    assert all(r["ok"] for r in results)
    # 两笔入账各自 seq 不同（写锁串行化）
    assert len({r["seq"] for r in results}) == 2
    chk = ballot.get_script(n1, db_path=db_path)
    assert chk["status"] == "voided" and chk["playable"] is False
    # 终局：清风 1 / 明月 2 / 未交 2，无锁定胜方
    assert chk["tally"]["locked_winner_team_id"] is None
