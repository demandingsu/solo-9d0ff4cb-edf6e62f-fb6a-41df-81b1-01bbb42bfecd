"""API 端到端流程测试（TestClient + 每用例独立 SQLite）。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import seed, service  # noqa: E402


def _register_payload(table: dict, match_id: str) -> dict:
    m = next(m for m in table["matches"] if m["match_id"] == match_id)
    return {
        "match_id": m["match_id"],
        "home_team_id": m["home_team_id"],
        "away_team_id": m["away_team_id"],
        "home_short": m["home_short"],
        "away_short": m["away_short"],
    }


def _assert_table_valid(state: dict) -> None:
    name = {t["team_id"]: t["short"] for t in state["teams"]}
    assert len(state["teams"]) <= 16
    for t in state["teams"]:
        assert 1 <= len(t["aliases"]) <= 3
        assert name[t["team_id"]] in t["aliases"]
    for m in state["matches"]:
        assert m["home_short"] and m["away_short"]
        assert m["home_short"] != m["away_short"]
        # 同队跨场同名由“每队一个 short”保证
        assert m["home_short"] == name[m["home_team_id"]]
        assert m["away_short"] == name[m["away_team_id"]]


def test_health_and_docs(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert client.get("/docs").status_code == 200
    assert client.get("/").status_code == 200


def test_setup_canonical_and_table_invariants(client):
    r = client.post("/api/setup", json=seed.canonical_setup())
    assert r.status_code == 200, r.text
    state = r.json()
    _assert_table_valid(state)
    assert state["teams"] and len(state["teams"]) == 14
    table = client.get("/api/table").json()
    _assert_table_valid(table)
    # 跨场同队同名：清风在 m1、m5 都是“清风”
    m1 = next(m for m in table["matches"] if m["match_id"] == "m1")
    m5 = next(m for m in table["matches"] if m["match_id"] == "m5")
    assert m1["home_short"] == m5["home_short"] == "清风"


def test_validation_limits(client):
    big_teams = [
        {"id": f"t{i}", "name": f"队{i}", "aliases": ["简称"]} for i in range(17)
    ]
    body = {"teams": big_teams, "matches": [
        {"id": "m1", "home_team_id": "t0", "away_team_id": "t1"}]}
    assert client.post("/api/setup", json=body).status_code == 422

    bad_alias = {"teams": [{"id": "a", "name": "A", "aliases": ["一", "二", "三", "四"]}],
                 "matches": []}
    assert client.post("/api/setup", json=bad_alias).status_code == 422

    bad_ref = {"teams": [{"id": "a", "name": "A", "aliases": ["甲"]},
                         {"id": "b", "name": "B", "aliases": ["乙"]}],
               "matches": [{"id": "m1", "home_team_id": "a", "away_team_id": "ghost"}]}
    r = client.post("/api/setup", json=bad_ref)
    assert r.status_code == 400 and r.json()["error"]["code"] == "TEAM_NOT_FOUND"

    dup = {"teams": [{"id": "a", "name": "A", "aliases": ["甲"]},
                     {"id": "a", "name": "A2", "aliases": ["乙"]}],
           "matches": [{"id": "m1", "home_team_id": "a", "away_team_id": "a"}]}
    assert client.post("/api/setup", json=dup).status_code == 400


def test_demo_seed_then_register_ok_and_locks(client):
    assert client.post("/api/demo/seed").status_code == 200
    table = client.get("/api/table").json()
    payload = _register_payload(table, "m1")

    r = client.post("/api/register", json=payload)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["approved"] is True and body["idempotent"] is False
    locked_ids = {t["team_id"] for t in body["locked_teams"]}
    assert locked_ids == {"t_qf", "t_my"}

    state = client.get("/api/state").json()
    m1 = next(m for m in state["matches"] if m["match_id"] == "m1")
    assert m1["registered"] is True and m1["registered_at"]
    locked = {t["team_id"]: t for t in state["teams"] if t["locked"]}
    assert set(locked) == {"t_qf", "t_my"}
    assert locked["t_qf"]["short"] == "清风"

    # 重复提交同一画面 -> 幂等放行
    r2 = client.post("/api/register", json=payload)
    assert r2.status_code == 200 and r2.json()["idempotent"] is True

    # 事件流包含 register 入账
    events = client.get("/api/events").json()["events"]
    assert any(e["type"] == "register" for e in events)


def test_register_mismatch_is_rejected_without_change(client):
    client.post("/api/demo/seed")
    bad = {
        "match_id": "m1", "home_team_id": "t_qf", "away_team_id": "t_my",
        "home_short": "清风", "away_short": "明月队",  # 现用表是“明月”
    }
    r = client.post("/api/register", json=bad)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "REGISTRATION_MISMATCH"
    details = r.json()["error"]["details"]
    assert any(p["field"] == "away_short" for p in details["problems"])

    state = client.get("/api/state").json()
    m1 = next(m for m in state["matches"] if m["match_id"] == "m1")
    assert m1["registered"] is False
    assert state["locked_teams"] == []


def test_register_then_swap_touching_screened_match_rejected(client):
    client.post("/api/demo/seed")
    table = client.get("/api/table").json()
    assert client.post("/api/register", json=_register_payload(table, "m1")).status_code == 200

    r = client.post("/api/swaps", json=seed.race_swap())
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "SWAP_TARGET_SCREENED"
    assert any(s["match_id"] == "m1" for s in r.json()["error"]["details"]["screened"])

    state = client.get("/api/state").json()
    m1 = next(m for m in state["matches"] if m["match_id"] == "m1")
    assert (m1["home_team_id"], m1["away_team_id"]) == ("t_qf", "t_my")
    assert m1["registered"] is True
    events = client.get("/api/events").json()["events"]
    assert any(e["type"] == "swap_rejected" and
               e["result"]["code"] == "SWAP_TARGET_SCREENED" for e in events)


def test_cross_swap_endpoint_returns_minimal_rename_and_valid_table(client):
    client.post("/api/demo/seed")
    r = client.post("/api/demo/cross-swap")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["accepted"] is True
    assert body["renamed_count"] == 1
    assert body["optimal_renamed_retained"] == 1
    assert body["renamed"] == [{
        "team_id": "t_xf2", "team_name": "星火二队",
        "old_short": "星火", "new_short": "火",
    }]
    assert set(body["changed_matches"]) == {"m2", "m3", "m4", "m7", "m8"}

    state = client.get("/api/state").json()
    _assert_table_valid(state)
    by_id = {t["team_id"]: t for t in state["teams"]}
    assert by_id["t_xf2"]["short"] == "火"
    m7 = next(m for m in state["matches"] if m["match_id"] == "m7")
    m11 = next(m for m in state["matches"] if m["match_id"] == "m11")
    assert (m7["home_short"], m7["away_short"]) == ("星火", "火")
    assert (m11["home_short"], m11["away_short"]) == ("火", "燎原")  # 跨场同名


def test_lock_preserved_during_later_swap(client):
    client.post("/api/demo/seed")
    table = client.get("/api/table").json()
    client.post("/api/register", json=_register_payload(table, "m1"))  # 锁 qf/my

    r = client.post("/api/demo/lock-preserve-swap")  # 改 m5：qf 仍在，对手换青鸾
    assert r.status_code == 200, r.text
    assert r.json()["renamed"] == []  # 全部沿用旧简称即可满足
    state = client.get("/api/state").json()
    qf = next(t for t in state["teams"] if t["team_id"] == "t_qf")
    my = next(t for t in state["teams"] if t["team_id"] == "t_my")
    assert qf["locked"] and qf["short"] == "清风"
    assert my["locked"] and my["short"] == "明月"
    m1 = next(m for m in state["matches"] if m["match_id"] == "m1")
    m5 = next(m for m in state["matches"] if m["match_id"] == "m5")
    assert (m1["home_short"], m1["away_short"]) == ("清风", "明月")
    assert (m5["home_short"], m5["away_short"]) == ("清风", "青鸾")


def test_swap_first_then_stale_register_rejected_then_new_register_ok(client):
    client.post("/api/demo/seed")
    r = client.post("/api/demo/race-swap")  # m1: qf/my -> qf/bh
    assert r.status_code == 200, r.text

    stale = {
        "match_id": "m1", "home_team_id": "t_qf", "away_team_id": "t_my",
        "home_short": "清风", "away_short": "明月",
    }
    r = client.post("/api/register", json=stale)
    assert r.status_code == 409 and r.json()["error"]["code"] == "REGISTRATION_MISMATCH"

    table = client.get("/api/table").json()
    fresh = _register_payload(table, "m1")
    assert fresh["away_team_id"] == "t_bh" and fresh["away_short"] == "白虎"
    r = client.post("/api/register", json=fresh)
    assert r.status_code == 200, r.text
    locked = {t["team_id"] for t in r.json()["locked_teams"]}
    assert locked == {"t_qf", "t_bh"}


def test_infeasible_swap_rolls_back_and_keeps_old_table(client):
    r = client.post("/api/demo/seed", json={"scenario": "infeasible"})
    assert r.status_code == 200, r.text
    before = client.get("/api/state").json()

    r = client.post("/api/swaps", json=seed.INFEASIBLE_SWAP)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "SWAP_INFEASIBLE"

    after = client.get("/api/state").json()
    # 原对阵与队名表原封不动
    assert [(m["match_id"], m["home_team_id"], m["away_team_id"]) for m in after["matches"]] == \
           [(m["match_id"], m["home_team_id"], m["away_team_id"]) for m in before["matches"]]
    assert {t["team_id"]: t["short"] for t in after["teams"]} == \
           {t["team_id"]: t["short"] for t in before["teams"]}
    events = client.get("/api/events").json()["events"]
    assert any(e["type"] == "swap_rejected" and
               e["result"]["code"] == "SWAP_INFEASIBLE" for e in events)


def test_infeasible_setup_returns_409_and_rolls_back(client):
    """首次受理就排不出：409 SETUP_INFEASIBLE，库保持为空（回归：曾误用 e.message）。"""
    bad = {
        "teams": [{"id": "a", "name": "A", "aliases": ["同"]},
                  {"id": "b", "name": "B", "aliases": ["同"]}],
        "matches": [{"id": "m1", "home_team_id": "a", "away_team_id": "b"}],
    }
    r = client.post("/api/setup", json=bad)
    assert r.status_code == 409, r.text
    body = r.json()["error"]
    assert body["code"] == "SETUP_INFEASIBLE" and body["message"]
    assert client.get("/api/state").json()["teams"] == []


def test_state_persists_in_sqlite_file(db_path):
    service.setup_competition(seed.canonical_setup(), db_path=db_path)
    again = service.get_state(db_path=db_path)
    assert len(again["teams"]) == 14
    assert len(again["matches"]) == 11
    assert any(e["type"] == "seed" or e["type"] == "setup" for e in again["events"])
