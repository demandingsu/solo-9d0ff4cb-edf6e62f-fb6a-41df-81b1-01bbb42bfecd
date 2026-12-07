"""票局与口播稿业务层。

语义
----
* 只有**已上屏登记**的场次可以开票局；每场同时最多一个**开放**票局，
  席位 3..15。重载/清空赛程会把旧票局置为 closed（停收），
  之后可在新赛程的同一场次另开新票局。
* 每席只计当前一票：投票即 upsert ``(session_id, seat)``，可改投；
  撤票删除该席记录。未投/已撤的席位都算“未交票”。
* 锁定胜方：把**所有未交票都算给对手**后仍然领先，即
  ``2 * 该队得票 > 席位总数``（等价于 ``得票 > 对手票 + 未交票``）。
* 领稿：只有锁定胜方才能领；同一票局、同一胜方已有**有效稿**时沿用原号；
  之前作废的号绝不复用，重新判胜后另发新号。
* 作废：每次改票/撤票都在**同一入账事务**内复算；不再满足锁定条件的
  有效稿立即置为 voided。因此“两次改投之间无人查稿”也不会漏作废。
* 重载（``setup_competition``）或清空（``reset_state``）在同一事务内
  关闭全部开放票局并作废全部有效稿。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from . import db
from .errors import ApiError
from .models import BallotOpenIn, ScriptClaimIn, VoteIn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=False)


# --------------------------------------------------------------------------- #
# 读模型
# --------------------------------------------------------------------------- #

def _session_row(conn, session_id: int):
    row = conn.execute("SELECT * FROM ballot_sessions WHERE id=?", (session_id,)).fetchone()
    if row is None:
        raise ApiError(404, "BALLOT_NOT_FOUND", f"票局 {session_id} 不存在")
    return row


def _ballots(conn, session_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT seat, team_id, updated_at FROM ballots WHERE session_id=? ORDER BY seat",
        (session_id,),
    ).fetchall()
    return [{"seat": r["seat"], "team_id": r["team_id"], "updated_at": r["updated_at"]}
            for r in rows]


def _tally(conn, session) -> dict[str, Any]:
    """当前计票。``uncast`` 包含未投与已撤票的席位。"""
    home, away, seats = session["home_team_id"], session["away_team_id"], session["seats"]
    per = {home: 0, away: 0}
    cast = 0
    for b in _ballots(conn, session["id"]):
        per[b["team_id"]] = per.get(b["team_id"], 0) + 1
        cast += 1
    uncast = seats - cast
    locked = None
    for tid in (home, away):
        # 2*得票 > 总席位  <=>  得票 > 对手票 + 未交票
        if per[tid] * 2 > seats:
            locked = tid
            break
    return {
        "seats": seats,
        "cast": cast,
        "uncast": uncast,
        "home_votes": per[home],
        "away_votes": per[away],
        "locked_winner_team_id": locked,
    }


def _script_view(row, session_row, conn=None) -> dict[str, Any]:
    """稿件视图。``playable`` 为当前能否口播：稿有效 + 票局仍开放 + 胜方仍锁定。"""
    tally = None
    if session_row is not None and conn is not None:
        tally = _tally(conn, session_row)
    playable = (
        row["status"] == "valid"
        and session_row is not None
        and session_row["status"] == "open"
        and tally is not None
        and tally["locked_winner_team_id"] == row["winner_team_id"]
    )
    return {
        "number": row["number"],
        "session_id": row["session_id"],
        "match_id": row["match_id"],
        "home_team_id": row["home_team_id"],
        "away_team_id": row["away_team_id"],
        "home_short": row["home_short"],
        "away_short": row["away_short"],
        "winner_team_id": row["winner_team_id"],
        "winner_short": row["winner_short"],
        "status": row["status"],
        "playable": bool(playable),
        "issued_at": row["issued_at"],
        "voided_at": row["voided_at"],
        "voided_reason": row["voided_reason"],
        "session_status": session_row["status"] if session_row is not None else None,
        "tally": _public_tally(tally) if tally else None,
    }


def _public_tally(tally: dict[str, Any]) -> dict[str, Any]:
    return {
        "seats": tally["seats"],
        "cast": tally["cast"],
        "uncast": tally["uncast"],
        "home_votes": tally["home_votes"],
        "away_votes": tally["away_votes"],
        "locked_winner_team_id": tally["locked_winner_team_id"],
    }


def _scripts_for_session(conn, session_id: int) -> list[dict[str, Any]]:
    session = conn.execute("SELECT * FROM ballot_sessions WHERE id=?", (session_id,)).fetchone()
    rows = conn.execute(
        "SELECT * FROM scripts WHERE session_id=? ORDER BY number", (session_id,)
    ).fetchall()
    return [_script_view(r, session, conn) for r in rows]


def session_view(conn, session_id: int, include_votes: bool = True) -> dict[str, Any]:
    s = _session_row(conn, session_id)
    tally = _tally(conn, s)
    locked_short = None
    if tally["locked_winner_team_id"] == s["home_team_id"]:
        locked_short = s["home_short"]
    elif tally["locked_winner_team_id"] == s["away_team_id"]:
        locked_short = s["away_short"]
    view = {
        "session_id": s["id"],
        "match_id": s["match_id"],
        "seats": s["seats"],
        "status": s["status"],
        "opened_at": s["opened_at"],
        "closed_at": s["closed_at"],
        "close_reason": s["close_reason"],
        "home_team_id": s["home_team_id"],
        "away_team_id": s["away_team_id"],
        "home_short": s["home_short"],
        "away_short": s["away_short"],
        "tally": {**_public_tally(tally), "locked_winner_short": locked_short},
        "scripts": _scripts_for_session(conn, s["id"]),
    }
    if include_votes:
        view["votes"] = _ballots(conn, s["id"])
    return view


def get_session(session_id: int, db_path: str | None = None) -> dict[str, Any]:
    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        return session_view(conn, session_id)
    finally:
        conn.close()


def list_sessions(db_path: str | None = None, status: str | None = None) -> dict[str, Any]:
    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        if status:
            rows = conn.execute(
                "SELECT id FROM ballot_sessions WHERE status=? ORDER BY id DESC", (status,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT id FROM ballot_sessions ORDER BY id DESC").fetchall()
        return {"sessions": [session_view(conn, r["id"], include_votes=False) for r in rows]}
    finally:
        conn.close()


def get_script(number: int, db_path: str | None = None) -> dict[str, Any]:
    """按编号查稿：``playable`` 即能否口播。"""
    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        row = conn.execute("SELECT * FROM scripts WHERE number=?", (number,)).fetchone()
        if row is None:
            raise ApiError(404, "SCRIPT_NOT_FOUND", f"口播稿编号 {number} 不存在")
        s = conn.execute(
            "SELECT * FROM ballot_sessions WHERE id=?", (row["session_id"],)
        ).fetchone()
        return _script_view(row, s, conn)
    finally:
        conn.close()


def list_scripts(db_path: str | None = None, session_id: int | None = None) -> dict[str, Any]:
    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        if session_id is not None:
            rows = conn.execute(
                "SELECT number FROM scripts WHERE session_id=? ORDER BY number", (session_id,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT number FROM scripts ORDER BY number").fetchall()
        out = []
        for r in rows:
            row = conn.execute("SELECT * FROM scripts WHERE number=?", (r["number"],)).fetchone()
            s = conn.execute(
                "SELECT * FROM ballot_sessions WHERE id=?", (row["session_id"],)
            ).fetchone()
            out.append(_script_view(row, s, conn))
        return {"scripts": out}
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 写操作（全部 BEGIN IMMEDIATE，按入账顺序线性化）
# --------------------------------------------------------------------------- #

def _insert_event(c, type_: str, payload: Any, result: Any) -> int:
    cur = c.execute(
        "INSERT INTO events(type, payload, result) VALUES(?,?,?)",
        (type_, _dumps(payload), _dumps(result)),
    )
    return int(cur.lastrowid)


def _void_unlocked_scripts(c, session, tally: dict[str, Any], reason: str) -> list[int]:
    """把该票局中不再满足锁定条件的有效稿作废，返回被作废的编号。"""
    rows = c.execute(
        "SELECT number, winner_team_id FROM scripts "
        "WHERE session_id=? AND status='valid' ORDER BY number",
        (session["id"],),
    ).fetchall()
    doomed = [r["number"] for r in rows if r["winner_team_id"] != tally["locked_winner_team_id"]]
    if doomed:
        ts = _now()
        for number in doomed:
            c.execute(
                "UPDATE scripts SET status='voided', voided_at=?, voided_reason=? WHERE number=?",
                (ts, reason, number),
            )
        _insert_event(c, "script_voided",
                      {"session_id": session["id"], "numbers": doomed},
                      {"reason": reason})
    return doomed


def open_ballot(payload: BallotOpenIn | dict, db_path: str | None = None) -> dict[str, Any]:
    if isinstance(payload, dict):
        payload = BallotOpenIn.model_validate(payload)

    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            m = c.execute("SELECT * FROM matches WHERE id=?", (payload.match_id,)).fetchone()
            if m is None:
                raise ApiError(404, "MATCH_NOT_FOUND", f"场次 {payload.match_id} 不存在")
            if m["registered_at"] is None:
                raise ApiError(
                    409, "MATCH_NOT_SCREENED",
                    "只有已上屏登记的场次才能开票局；请先完成 /api/register 上屏登记",
                    {"match_id": payload.match_id},
                )
            existing = c.execute(
                "SELECT id FROM ballot_sessions WHERE match_id=? AND status='open'",
                (payload.match_id,),
            ).fetchone()
            if existing is not None:
                raise ApiError(
                    409, "BALLOT_ALREADY_OPEN",
                    "该场次已有一个开放票局，不能重复开局；如需重开请重载/清空赛程",
                    {"match_id": payload.match_id, "session_id": existing["id"]},
                )

            # 以“已上屏”的画面快照开局：对阵与当时核验通过的简称
            home_short = m["reg_home_short"]
            away_short = m["reg_away_short"]
            if home_short is None or away_short is None:
                raise ApiError(409, "MATCH_NOT_SCREENED", "该场次缺少上屏登记的简称快照")
            ts = _now()
            cur = c.execute(
                "INSERT INTO ballot_sessions"
                "(match_id, seats, home_team_id, away_team_id, home_short, away_short, "
                " status, opened_at) VALUES(?,?,?,?,?,?, 'open', ?)",
                (payload.match_id, payload.seats, m["home_team_id"], m["away_team_id"],
                 home_short, away_short, ts),
            )
            sid = int(cur.lastrowid)
            seq = _insert_event(
                c, "ballot_open",
                {"match_id": payload.match_id, "seats": payload.seats},
                {"session_id": sid, "home_short": home_short, "away_short": away_short},
            )
            return {"opened": True, "event_seq": seq, "session": session_view(c, sid)}
    finally:
        conn.close()


def cast_vote(session_id: int, payload: VoteIn | dict,
              db_path: str | None = None) -> dict[str, Any]:
    if isinstance(payload, dict):
        payload = VoteIn.model_validate(payload)

    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            s = _session_row(c, session_id)
            if s["status"] != "open":
                raise ApiError(
                    409, "BALLOT_CLOSED",
                    "该票局已停收（赛程已重载或清空），不能再投票",
                    {"session_id": session_id, "close_reason": s["close_reason"]},
                )
            if not (1 <= payload.seat <= s["seats"]):
                raise ApiError(
                    400, "SEAT_OUT_OF_RANGE",
                    f"席位号必须在 1..{s['seats']} 之间",
                    {"seat": payload.seat, "seats": s["seats"]},
                )
            if payload.team_id not in (s["home_team_id"], s["away_team_id"]):
                raise ApiError(
                    400, "TEAM_NOT_ON_STAGE",
                    "只能投给该场次场上两队之一",
                    {"team_id": payload.team_id,
                     "home_team_id": s["home_team_id"], "away_team_id": s["away_team_id"]},
                )

            prev = c.execute(
                "SELECT team_id FROM ballots WHERE session_id=? AND seat=?",
                (session_id, payload.seat),
            ).fetchone()
            prev_team = prev["team_id"] if prev else None
            ts = _now()
            c.execute(
                "INSERT INTO ballots(session_id, seat, team_id, updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(session_id, seat) DO UPDATE SET team_id=excluded.team_id, "
                "updated_at=excluded.updated_at",
                (session_id, payload.seat, payload.team_id, ts),
            )
            tally = _tally(c, s)
            voided = _void_unlocked_scripts(
                c, s, tally, "改投后票数不足以锁定该稿胜方"
            )
            seq = _insert_event(
                c, "ballot_vote",
                {"session_id": session_id, "seat": payload.seat, "team_id": payload.team_id},
                {"previous_team_id": prev_team, "tally": _public_tally(tally),
                 "voided_scripts": voided},
            )
            return {
                "session_id": session_id,
                "seat": payload.seat,
                "team_id": payload.team_id,
                "previous_team_id": prev_team,
                "changed": prev_team != payload.team_id,
                "tally": _public_tally(tally),
                "voided_scripts": voided,
                "event_seq": seq,
                "session": session_view(c, session_id),
            }
    finally:
        conn.close()


def withdraw_vote(session_id: int, seat: int, db_path: str | None = None) -> dict[str, Any]:
    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            s = _session_row(c, session_id)
            if s["status"] != "open":
                raise ApiError(
                    409, "BALLOT_CLOSED",
                    "该票局已停收（赛程已重载或清空），不能再撤票",
                    {"session_id": session_id, "close_reason": s["close_reason"]},
                )
            if not (1 <= seat <= s["seats"]):
                raise ApiError(
                    400, "SEAT_OUT_OF_RANGE",
                    f"席位号必须在 1..{s['seats']} 之间",
                    {"seat": seat, "seats": s["seats"]},
                )
            prev = c.execute(
                "SELECT team_id FROM ballots WHERE session_id=? AND seat=?", (session_id, seat)
            ).fetchone()
            if prev is None:
                # 幂等：该席本来就没有票，状态不变
                tally = _tally(c, s)
                return {
                    "session_id": session_id, "seat": seat, "withdrawn": False,
                    "previous_team_id": None, "tally": _public_tally(tally),
                    "voided_scripts": [], "event_seq": None,
                    "session": session_view(c, session_id),
                }
            c.execute("DELETE FROM ballots WHERE session_id=? AND seat=?", (session_id, seat))
            tally = _tally(c, s)
            voided = _void_unlocked_scripts(
                c, s, tally, "撤票后票数不足以锁定该稿胜方"
            )
            seq = _insert_event(
                c, "ballot_withdraw",
                {"session_id": session_id, "seat": seat},
                {"previous_team_id": prev["team_id"], "tally": _public_tally(tally),
                 "voided_scripts": voided},
            )
            return {
                "session_id": session_id, "seat": seat, "withdrawn": True,
                "previous_team_id": prev["team_id"],
                "tally": _public_tally(tally), "voided_scripts": voided,
                "event_seq": seq, "session": session_view(c, session_id),
            }
    finally:
        conn.close()


def claim_script(payload: ScriptClaimIn | dict,
                 db_path: str | None = None) -> dict[str, Any]:
    if isinstance(payload, dict):
        payload = ScriptClaimIn.model_validate(payload)

    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            s = _session_row(c, payload.session_id)
            if s["status"] != "open":
                raise ApiError(
                    409, "BALLOT_CLOSED",
                    "该票局已停收（赛程已重载或清空），不能领取口播稿",
                    {"session_id": payload.session_id, "close_reason": s["close_reason"]},
                )
            tally = _tally(c, s)
            locked = tally["locked_winner_team_id"]
            winner = payload.winner_team_id or locked
            if winner is None:
                raise ApiError(
                    409, "WINNER_NOT_LOCKED",
                    "把全部未交票都算给对手后仍无队伍能领先，暂不能领取口播稿；"
                    "请继续投票或指定 winner_team_id",
                    {"session_id": payload.session_id, "seats": s["seats"],
                     "cast": tally["cast"], "uncast": tally["uncast"],
                     "required_to_lock": s["seats"] // 2 + 1,
                     "current_locked_winner_team_id": None,
                     "tally": _public_tally(tally)},
                )
            if winner not in (s["home_team_id"], s["away_team_id"]):
                raise ApiError(
                    400, "TEAM_NOT_ON_STAGE", "胜方必须是该场次场上两队之一",
                    {"winner_team_id": winner, "home_team_id": s["home_team_id"],
                     "away_team_id": s["away_team_id"]},
                )
            if locked is None or winner != locked:
                per_winner = tally["home_votes"] if winner == s["home_team_id"] \
                    else tally["away_votes"]
                raise ApiError(
                    409, "WINNER_NOT_LOCKED",
                    "把全部未交票都算给对手后该队仍不能领先，暂不能领取口播稿",
                    {"session_id": payload.session_id,
                     "requested_winner_team_id": winner,
                     "winner_votes": per_winner,
                     "seats": s["seats"], "cast": tally["cast"],
                     "uncast": tally["uncast"],
                     "required_to_lock": s["seats"] // 2 + 1,
                     "current_locked_winner_team_id": locked,
                     "tally": _public_tally(tally)},
                )

            existing = c.execute(
                "SELECT * FROM scripts WHERE session_id=? AND winner_team_id=? "
                "AND status='valid' ORDER BY number DESC LIMIT 1",
                (payload.session_id, winner),
            ).fetchone()
            if existing is not None:
                seq = _insert_event(
                    c, "script_reused",
                    {"session_id": payload.session_id, "winner_team_id": winner},
                    {"number": existing["number"]},
                )
                return {
                    "number": existing["number"],
                    "reused": True,
                    "event_seq": seq,
                    "tally": _public_tally(tally),
                    "script": _script_view(existing, s, c),
                }

            winner_short = s["home_short"] if winner == s["home_team_id"] else s["away_short"]
            ts = _now()
            cur = c.execute(
                "INSERT INTO scripts"
                "(session_id, match_id, home_team_id, away_team_id, home_short, away_short, "
                " winner_team_id, winner_short, status, issued_at) "
                "VALUES(?,?,?,?,?,?,?,?, 'valid', ?)",
                (payload.session_id, s["match_id"], s["home_team_id"], s["away_team_id"],
                 s["home_short"], s["away_short"], winner, winner_short, ts),
            )
            number = int(cur.lastrowid)
            seq = _insert_event(
                c, "script_issued",
                {"session_id": payload.session_id, "winner_team_id": winner},
                {"number": number, "match_id": s["match_id"],
                 "home_short": s["home_short"], "away_short": s["away_short"],
                 "winner_short": winner_short, "tally": _public_tally(tally)},
            )
            row = c.execute("SELECT * FROM scripts WHERE number=?", (number,)).fetchone()
            return {
                "number": number,
                "reused": False,
                "event_seq": seq,
                "tally": _public_tally(tally),
                "script": _script_view(row, s, c),
            }
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 赛程重载 / 清空时的归档（由 service 在同一事务内调用）
# --------------------------------------------------------------------------- #

def archive_all(c, reason: str) -> dict[str, int]:
    """关闭所有开放票局并作废所有有效稿；保留行以便按编号查“已作废”。"""
    ts = _now()
    open_sessions = c.execute(
        "SELECT id, match_id FROM ballot_sessions WHERE status='open'"
    ).fetchall()
    valid_scripts = c.execute(
        "SELECT number FROM scripts WHERE status='valid'"
    ).fetchall()
    c.execute(
        "UPDATE ballot_sessions SET status='closed', closed_at=?, close_reason=? "
        "WHERE status='open'",
        (ts, reason),
    )
    c.execute(
        "UPDATE scripts SET status='voided', voided_at=?, voided_reason=? WHERE status='valid'",
        (ts, reason),
    )
    return {
        "closed_sessions": len(open_sessions),
        "voided_scripts": len(valid_scripts),
    }
