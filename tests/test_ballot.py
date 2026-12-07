"""票局 / 口播稿 API 测试：席位计票、锁定胜方、改投撤票、稿件编号与作废、
并发领取与改投、重载/清空归档。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import service  # noqa: E402


def _screen_m1(client) -> dict:
    """种子 + 登记 m1（清风 vs 明月），返回票局开局响应。"""
    client.post("/api/demo/seed")
    table = client.get("/api/table").json()
    m1 = next(m for m in table["matches"] if m["match_id"] == "m1")
    payload = {
        "match_id": "m1", "home_team_id": m1["home_team_id"],
        "away_team_id": m1["away_team_id"],
        "home_short": m1["home_short"], "away_short": m1["away_short"],
    }
    assert client.post("/api/register", json=payload).status_code == 200
    r = client.post("/api/ballots", json={"match_id": "m1", "seats": 5})
    assert r.status_code == 200, r.text
    return r.json()


def _vote(client, sid: int, seat: int, team: str):
    return client.post(f"/api/ballots/{sid}/votes", json={"seat": seat, "team_id": team})


def test_open_ballot_requires_screened_match_and_seat_range(client):
    client.post("/api/demo/seed")
    # 未上屏 -> 409
    r = client.post("/api/ballots", json={"match_id": "m1", "seats": 5})
    assert r.status_code == 409 and r.json()["error"]["code"] == "MATCH_NOT_SCREENED"
    # 不存在的场次 -> 404
    assert client.post("/api/ballots", json={"match_id": "ghost", "seats": 5}).status_code == 404
    # 席位越界 -> 422（Pydantic）
    assert client.post("/api/ballots", json={"match_id": "m1", "seats": 2}).status_code == 422
    assert client.post("/api/ballots", json={"match_id": "m1", "seats": 16}).status_code == 422

    opened = _screen_m1(client)
    s = opened["session"]
    assert s["seats"] == 5 and s["status"] == "open"
    assert (s["home_short"], s["away_short"]) == ("清风", "明月")
    assert s["tally"]["uncast"] == 5 and s["tally"]["locked_winner_team_id"] is None
    # 同场再开 -> 409 已开
    r = client.post("/api/ballots", json={"match_id": "m1", "seats": 5})
    assert r.status_code == 409 and r.json()["error"]["code"] == "BALLOT_ALREADY_OPEN"


def test_each_seat_counts_only_current_ballot_and_withdraw(client):
    sid = _screen_m1(client)["session"]["session_id"]
    assert _vote(client, sid, 1, "t_qf").status_code == 200
    assert _vote(client, sid, 1, "t_my").json()["previous_team_id"] == "t_qf"  # 改投
    r = _vote(client, sid, 1, "t_my").json()
    assert r["tally"]["home_votes"] == 0 and r["tally"]["away_votes"] == 1
    assert _vote(client, sid, 2, "t_qf").status_code == 200
    sess = client.get(f"/api/ballots/{sid}").json()
    assert sess["tally"]["cast"] == 2 and sess["tally"]["uncast"] == 3
    # 每席只有当前一票
    assert sorted((v["seat"] for v in sess["votes"])) == [1, 2]
    # 撤票
    r = client.delete(f"/api/ballots/{sid}/votes/2").json()
    assert r["withdrawn"] is True and r["tally"]["cast"] == 1
    # 撤空席幂等
    r = client.delete(f"/api/ballots/{sid}/votes/2").json()
    assert r["withdrawn"] is False
    # 越界席位与场外球队
    assert _vote(client, sid, 6, "t_qf").status_code == 400
    r = _vote(client, sid, 3, "t_bh")
    assert r.status_code == 400 and r.json()["error"]["code"] == "TEAM_NOT_ON_STAGE"


def test_claim_requires_uncast_all_to_opponent_still_leads(client):
    sid = _screen_m1(client)["session"]["session_id"]
    # 5 席：需要 3 票才锁定（2*3>5）
    for seat in (1, 2):
        assert _vote(client, sid, seat, "t_qf").status_code == 200
    r = client.post("/api/scripts", json={"session_id": sid})
    assert r.status_code == 409 and r.json()["error"]["code"] == "WINNER_NOT_LOCKED"
    assert r.json()["error"]["details"]["required_to_lock"] == 3
    # 第 3 票：对手即便拿走全部未交票也只有 2 票 -> 锁定
    assert _vote(client, sid, 3, "t_qf").status_code == 200
    r = client.post("/api/scripts", json={"session_id": sid})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["number"] == 1 and body["reused"] is False
    script = body["script"]
    assert script["playable"] is True and script["status"] == "valid"
    assert (script["home_short"], script["away_short"], script["winner_short"]) == \
           ("清风", "明月", "清风")
    assert script["tally"]["uncast"] == 2  # 剩下 2 票都算给明月也不够

    # 重复领取同一份有效稿 -> 沿用原号
    r2 = client.post("/api/scripts", json={"session_id": sid}).json()
    assert r2["number"] == 1 and r2["reused"] is True
    # 显式指定同一胜方也沿用
    r3 = client.post("/api/scripts", json={"session_id": sid, "winner_team_id": "t_qf"}).json()
    assert r3["number"] == 1 and r3["reused"] is True


def test_vote_change_voids_old_script_and_new_claim_gets_new_number(client):
    sid = _screen_m1(client)["session"]["session_id"]
    for seat in (1, 2, 3):
        _vote(client, sid, seat, "t_qf")
    n1 = client.post("/api/scripts", json={"session_id": sid}).json()["number"]

    # 改投 2 票给明月：清风 1 / 明月 2 / 未交 2，明月未锁定（2*2>5 不成立）
    assert _vote(client, sid, 2, "t_my").json()["voided_scripts"] == [n1]
    assert _vote(client, sid, 3, "t_my").json()["voided_scripts"] == []
    chk = client.get(f"/api/scripts/{n1}").json()
    assert chk["status"] == "voided" and chk["playable"] is False
    assert "改投" in chk["voided_reason"]

    # 明月 3 票 -> 锁定，另发新号（不复用旧号）
    assert _vote(client, sid, 4, "t_my").status_code == 200
    r = client.post("/api/scripts", json={"session_id": sid})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["number"] == n1 + 1 and body["reused"] is False
    assert body["script"]["winner_team_id"] == "t_my"
    assert client.get(f"/api/scripts/{body['number']}").json()["playable"] is True
    assert client.get(f"/api/scripts/{n1}").json()["playable"] is False


def test_withdraw_can_void_script_too(client):
    sid = _screen_m1(client)["session"]["session_id"]
    for seat in (1, 2, 3):
        _vote(client, sid, seat, "t_qf")
    n1 = client.post("/api/scripts", json={"session_id": sid}).json()["number"]
    r = client.delete(f"/api/ballots/{sid}/votes/3").json()
    assert r["voided_scripts"] == [n1]
    assert client.get(f"/api/scripts/{n1}").json()["status"] == "voided"


def test_script_claim_rejects_stage_outsider_and_unknown(client):
    sid = _screen_m1(client)["session"]["session_id"]
    for seat in (1, 2, 3):
        _vote(client, sid, seat, "t_qf")
    r = client.post("/api/scripts", json={"session_id": sid, "winner_team_id": "t_bh"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "TEAM_NOT_ON_STAGE"
    assert client.post("/api/scripts", json={"session_id": 999}).status_code == 404
    assert client.get("/api/scripts/999").status_code == 404


def test_reload_closes_ballots_and_voids_scripts(client):
    sid = _screen_m1(client)["session"]["session_id"]
    for seat in (1, 2, 3):
        _vote(client, sid, seat, "t_qf")
    n1 = client.post("/api/scripts", json={"session_id": sid}).json()["number"]

    r = client.post("/api/demo/seed")  # 重载赛程
    assert r.status_code == 200
    assert r.json()["ballot_archive"] == {"closed_sessions": 1, "voided_scripts": 1}
    # 旧票局停收
    assert _vote(client, sid, 4, "t_qf").status_code == 409
    r = client.delete(f"/api/ballots/{sid}/votes/1")
    assert r.status_code == 409 and r.json()["error"]["code"] == "BALLOT_CLOSED"
    # 旧稿作废，编号仍可查
    chk = client.get(f"/api/scripts/{n1}").json()
    assert chk["status"] == "voided" and chk["playable"] is False
    assert "重载" in chk["voided_reason"]
    # 不能对已停收票局领稿
    r = client.post("/api/scripts", json={"session_id": sid})
    assert r.status_code == 409 and r.json()["error"]["code"] == "BALLOT_CLOSED"

    # 新赛程同一场次可以另开新票局，新稿用新号
    table = client.get("/api/table").json()
    m1 = next(m for m in table["matches"] if m["match_id"] == "m1")
    assert client.post("/api/register", json={
        "match_id": "m1", "home_team_id": m1["home_team_id"],
        "away_team_id": m1["away_team_id"],
        "home_short": m1["home_short"], "away_short": m1["away_short"],
    }).status_code == 200
    sid2 = client.post("/api/ballots", json={"match_id": "m1", "seats": 3}).json()["session"]["session_id"]
    assert sid2 != sid
    for seat in (1, 2):
        _vote(client, sid2, seat, "t_qf")
    n2 = client.post("/api/scripts", json={"session_id": sid2}).json()["number"]
    assert n2 == n1 + 1


def test_reset_closes_ballots_and_voids_scripts(client):
    sid = _screen_m1(client)["session"]["session_id"]
    for seat in (1, 2, 3):
        _vote(client, sid, seat, "t_qf")
    n1 = client.post("/api/scripts", json={"session_id": sid}).json()["number"]
    r = client.post("/api/demo/reset").json()
    assert r["ballot_archive"] == {"closed_sessions": 1, "voided_scripts": 1}
    assert client.get(f"/api/scripts/{n1}").json()["playable"] is False
    assert _vote(client, sid, 4, "t_qf").status_code == 409


def test_multiple_valid_scripts_per_session_only_current_winner_playable(client):
    """先给清风发稿，再改投到明月发新稿：旧稿作废，仅新稿可播。"""
    sid = _screen_m1(client)["session"]["session_id"]
    for seat in (1, 2, 3):
        _vote(client, sid, seat, "t_qf")
    n1 = client.post("/api/scripts", json={"session_id": sid}).json()["number"]
    for seat in (1, 2, 3):
        _vote(client, sid, seat, "t_my")
    assert client.get(f"/api/scripts/{n1}").json()["status"] == "voided"
    n2 = client.post("/api/scripts", json={"session_id": sid}).json()["number"]
    listing = client.get("/api/scripts", params={"session_id": sid}).json()["scripts"]
    assert [s["number"] for s in listing] == [n1, n2]
    assert [s["playable"] for s in listing] == [False, True]


def test_claim_before_all_votes_cast_but_still_locked(client):
    """题面要求的实测点：票未收齐时领稿（只要对手拿完剩余票仍落后即可）。"""
    sid = _screen_m1(client)["session"]["session_id"]
    for seat in (1, 2, 3, 4):
        _vote(client, sid, seat, "t_qf")  # 4/5 票，仍未收齐
    r = client.post("/api/scripts", json={"session_id": sid})
    assert r.status_code == 200, r.text
    s = r.json()["script"]
    assert s["tally"]["cast"] == 4 and s["tally"]["uncast"] == 1
    assert s["playable"] is True


def test_failed_reload_rolls_back_ballot_archive(client):
    """重载排不出时整事务回滚：票局仍开放、票仍在、赛程不变。"""
    sid = _screen_m1(client)["session"]["session_id"]
    _vote(client, sid, 1, "t_qf")
    bad = {
        "teams": [{"id": "a", "name": "A", "aliases": ["同"]},
                  {"id": "b", "name": "B", "aliases": ["同"]}],
        "matches": [{"id": "m1", "home_team_id": "a", "away_team_id": "b"}],
    }
    r = client.post("/api/setup", json=bad)
    assert r.status_code == 409 and r.json()["error"]["code"] == "SETUP_INFEASIBLE"
    sess = client.get(f"/api/ballots/{sid}").json()
    assert sess["status"] == "open" and sess["tally"]["cast"] == 1
    assert _vote(client, sid, 2, "t_qf").status_code == 200
    assert len(client.get("/api/state").json()["teams"]) == 14


def test_seat_boundaries_3_and_15_thresholds(client):
    """3 席需 2 票锁定；15 席需 8 票锁定（2*票 > 席）。"""
    client.post("/api/demo/seed")
    table = client.get("/api/table").json()
    m1 = next(m for m in table["matches"] if m["match_id"] == "m1")
    client.post("/api/register", json={
        "match_id": "m1", "home_team_id": m1["home_team_id"],
        "away_team_id": m1["away_team_id"],
        "home_short": m1["home_short"], "away_short": m1["away_short"],
    })
    sid3 = client.post("/api/ballots", json={"match_id": "m1", "seats": 3}).json()["session"]["session_id"]
    _vote(client, sid3, 1, "t_qf")
    assert client.post("/api/scripts", json={"session_id": sid3}).status_code == 409
    _vote(client, sid3, 2, "t_qf")
    assert client.post("/api/scripts", json={"session_id": sid3}).status_code == 200

    # 换一场（m5 未上屏不可开；用 m1 换新种子重新上屏开 15 席）
    client.post("/api/demo/seed")
    table = client.get("/api/table").json()
    m1 = next(m for m in table["matches"] if m["match_id"] == "m1")
    client.post("/api/register", json={
        "match_id": "m1", "home_team_id": m1["home_team_id"],
        "away_team_id": m1["away_team_id"],
        "home_short": m1["home_short"], "away_short": m1["away_short"],
    })
    sid15 = client.post("/api/ballots", json={"match_id": "m1", "seats": 15}).json()["session"]["session_id"]
    for seat in range(1, 8):
        _vote(client, sid15, seat, "t_qf")
    assert client.post("/api/scripts", json={"session_id": sid15}).status_code == 409  # 7 票不够
    _vote(client, sid15, 8, "t_qf")
    r = client.post("/api/scripts", json={"session_id": sid15})
    assert r.status_code == 200 and r.json()["script"]["tally"]["uncast"] == 7
