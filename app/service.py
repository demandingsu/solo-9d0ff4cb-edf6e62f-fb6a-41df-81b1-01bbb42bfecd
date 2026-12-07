"""业务事务层：建表排名、上屏登记锁定、临时换队最优重排、审计事件。

所有写操作都在 ``BEGIN IMMEDIATE`` 事务内读取“入账时”的已提交状态并完成
校验/求解/写入，SQLite 写锁将并发请求线性化；任何不可行或校验失败都回滚，
原对阵与队名表保持不变（“排不出就退回”）。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from . import ballot, db
from .errors import ApiError
from .models import RegisterIn, SetupIn, SwapIn
from .solver import InfeasibleError, solve_table


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=False)


def _json_loads(s: str | None, default: Any = None) -> Any:
    if not s:
        return default
    return json.loads(s)


# --------------------------------------------------------------------------- #
# 快照读取
# --------------------------------------------------------------------------- #

def load_snapshot(conn) -> dict[str, Any]:
    teams = [dict(r) for r in conn.execute("SELECT * FROM teams ORDER BY rowid")]
    for t in teams:
        t["aliases"] = _json_loads(t["aliases"], [])
        t["alternate"] = bool(t["alternate"])
    matches = [dict(r) for r in conn.execute("SELECT * FROM matches ORDER BY rowid")]
    names_rows = [dict(r) for r in conn.execute("SELECT * FROM team_names ORDER BY rowid")]
    name_by_team = {r["team_id"]: r for r in names_rows}
    meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}

    table = []
    for t in teams:
        nr = name_by_team.get(t["id"])
        table.append({
            "team_id": t["id"],
            "team_name": t["name"],
            "aliases": t["aliases"],
            "alternate": t["alternate"],
            "short": nr["short"] if nr else None,
            "locked": bool(nr["locked"]) if nr else False,
            "locked_at": nr["locked_at"] if nr else None,
        })

    match_view = []
    for m in matches:
        home = name_by_team.get(m["home_team_id"])
        away = name_by_team.get(m["away_team_id"])
        match_view.append({
            "match_id": m["id"],
            "home_team_id": m["home_team_id"],
            "away_team_id": m["away_team_id"],
            "home_short": home["short"] if home else None,
            "away_short": away["short"] if away else None,
            "registered": m["registered_at"] is not None,
            "registered_at": m["registered_at"],
        })

    locked_teams = [
        {"team_id": tid, "short": r["short"], "locked_at": r["locked_at"]}
        for tid, r in name_by_team.items() if r["locked"]
    ]
    return {
        "competition_name": meta.get("competition_name"),
        "teams": table,
        "matches": match_view,
        "locked_teams": locked_teams,
    }


def get_state(db_path: str | None = None) -> dict[str, Any]:
    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        snap = load_snapshot(conn)
        snap["events"] = list_events(conn, limit=20)
        return snap
    finally:
        conn.close()


def list_events(conn=None, limit: int = 100, db_path: str | None = None) -> list[dict[str, Any]]:
    own = conn is None
    conn = conn or db.connect(db_path)
    try:
        db.init_db(conn)
        rows = conn.execute(
            "SELECT seq, type, created_at, payload, result FROM events ORDER BY seq DESC LIMIT ?",
            (limit,),
        ).fetchall()
        out = []
        for r in rows:
            out.append({
                "seq": r["seq"],
                "type": r["type"],
                "created_at": r["created_at"],
                "payload": _json_loads(r["payload"], {}),
                "result": _json_loads(r["result"], None),
            })
        return out
    finally:
        if own:
            conn.close()


def _record_event(type_: str, payload: Any, result: Any, db_path: str | None = None) -> int:
    """独立事务写审计事件（用于被退回的操作也留痕）。"""
    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            cur = c.execute(
                "INSERT INTO events(type, payload, result) VALUES (?,?,?)",
                (type_, _json_dumps(payload), _json_dumps(result)),
            )
            return int(cur.lastrowid)
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 建表 / 初始排名
# --------------------------------------------------------------------------- #

def setup_competition(payload: SetupIn | dict, db_path: str | None = None,
                      event_type: str = "setup") -> dict[str, Any]:
    if isinstance(payload, dict):
        payload = SetupIn.model_validate(payload)

    team_ids = [t.id for t in payload.teams]
    if len(set(team_ids)) != len(team_ids):
        raise ApiError(400, "DUPLICATE_TEAM", "队伍 id 重复", {"team_ids": team_ids})
    match_ids = [m.id for m in payload.matches]
    if len(set(match_ids)) != len(match_ids):
        raise ApiError(400, "DUPLICATE_MATCH", "场次 id 重复", {"match_ids": match_ids})
    team_set = set(team_ids)
    for m in payload.matches:
        if m.home_team_id not in team_set or m.away_team_id not in team_set:
            raise ApiError(400, "TEAM_NOT_FOUND", f"场次 {m.id} 引用了名单外队伍",
                           {"match_id": m.id})
        if m.home_team_id == m.away_team_id:
            raise ApiError(400, "SELF_MATCH", f"场次 {m.id} 双方是同一支队伍")

    aliases = {t.id: t.aliases for t in payload.teams}
    edges = [(m.home_team_id, m.away_team_id) for m in payload.matches]

    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            # 重载赛程：旧票局停收、旧口播稿作废（随后赛程表整单替换）
            archived = ballot.archive_all(c, "赛程重载（setup/seed），旧票局停收、旧稿作废")
            # 新的受理整单替换旧赛况；删除与写入在同一事务，求解失败即整体回滚
            c.execute("DELETE FROM events")
            c.execute("DELETE FROM team_names")
            c.execute("DELETE FROM matches")
            c.execute("DELETE FROM teams")
            c.execute("DELETE FROM meta")
            c.execute("DELETE FROM sqlite_sequence WHERE name IN ('events')")

            c.execute("INSERT INTO meta(key, value) VALUES('competition_name', ?)",
                      (payload.competition_name or "未命名演示赛",))
            for t in payload.teams:
                c.execute(
                    "INSERT INTO teams(id, name, aliases, alternate) VALUES(?,?,?,?)",
                    (t.id, t.name, _json_dumps(t.aliases), 1 if t.alternate else 0),
                )
            for m in payload.matches:
                c.execute(
                    "INSERT INTO matches(id, home_team_id, away_team_id) VALUES(?,?,?)",
                    (m.id, m.home_team_id, m.away_team_id),
                )

            try:
                outcome = solve_table(
                    team_ids=team_ids, aliases=aliases, edges=edges,
                )
            except InfeasibleError as e:
                # 记录退回原因到独立事务会更清晰，但当前事务即将回滚；
                # 这里直接抛出，由路由层返回 409，库保持旧表（首次受理则为空）。
                raise ApiError(409, "SETUP_INFEASIBLE", str(e),
                               {"reason": e.reason, "conflicts": e.conflicts}) from e

            for tid in team_ids:
                c.execute("INSERT INTO team_names(team_id, short, locked) VALUES(?,?,0)",
                          (tid, outcome.names[tid]))

            cur = c.execute(
                "INSERT INTO events(type, payload, result) VALUES(?,?,?)",
                (event_type,
                 _json_dumps({"competition_name": payload.competition_name,
                              "team_count": len(team_ids),
                              "match_count": len(payload.matches)}),
                 _json_dumps({"table": outcome.names,
                              "explored_nodes": outcome.explored_nodes})),
            )
            seq = int(cur.lastrowid)
            snap = load_snapshot(c)
            snap["event_seq"] = seq
            snap["solve"] = {"explored_nodes": outcome.explored_nodes}
            snap["ballot_archive"] = archived
            return snap
    finally:
        conn.close()


def seed_canonical(db_path: str | None = None) -> dict[str, Any]:
    from . import seed
    return setup_competition(seed.canonical_setup(), db_path=db_path, event_type="seed")


def reset_state(db_path: str | None = None) -> dict[str, Any]:
    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            archived = ballot.archive_all(c, "赛程清空（reset），旧票局停收、旧稿作废")
            for table in ("events", "team_names", "matches", "teams", "meta"):
                c.execute(f"DELETE FROM {table}")
            c.execute("DELETE FROM sqlite_sequence WHERE name='events'")
        return {"ok": True, "message": "已清空全部赛况与队名表", "ballot_archive": archived}
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 上屏登记 + 锁定
# --------------------------------------------------------------------------- #

def register_match(payload: RegisterIn | dict, db_path: str | None = None) -> dict[str, Any]:
    if isinstance(payload, dict):
        payload = RegisterIn.model_validate(payload)

    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            mrow = c.execute("SELECT * FROM matches WHERE id=?", (payload.match_id,)).fetchone()
            if mrow is None:
                raise ApiError(404, "MATCH_NOT_FOUND", f"场次 {payload.match_id} 不存在")

            name_rows = c.execute("SELECT * FROM team_names").fetchall()
            current = {r["team_id"]: r["short"] for r in name_rows}
            locked = {r["team_id"]: r["short"] for r in name_rows if r["locked"]}

            submitted = payload.model_dump()
            stored_payload = _json_loads(mrow["reg_payload"], None)

            # 幂等：同一画面重复提交且已登记 -> 直接放行
            if mrow["registered_at"] is not None:
                if stored_payload == submitted:
                    snap = load_snapshot(c)
                    return {
                        "approved": True,
                        "idempotent": True,
                        "match_id": payload.match_id,
                        "locked_teams": snap["locked_teams"],
                        "state": snap,
                    }
                raise ApiError(
                    409, "MATCH_ALREADY_REGISTERED",
                    f"场次 {payload.match_id} 已上屏登记并锁定，不能重复提交不同画面",
                    {"registered_at": mrow["registered_at"],
                     "submitted": submitted, "stored": stored_payload},
                )

            problems: list[dict[str, str]] = []
            if payload.home_team_id != mrow["home_team_id"]:
                problems.append({"field": "home_team_id", "submitted": payload.home_team_id,
                                 "expected": mrow["home_team_id"]})
            if payload.away_team_id != mrow["away_team_id"]:
                problems.append({"field": "away_team_id", "submitted": payload.away_team_id,
                                 "expected": mrow["away_team_id"]})
            if payload.home_short != current.get(mrow["home_team_id"]):
                problems.append({"field": "home_short", "submitted": payload.home_short,
                                 "expected": current.get(mrow["home_team_id"])})
            if payload.away_short != current.get(mrow["away_team_id"]):
                problems.append({"field": "away_short", "submitted": payload.away_short,
                                 "expected": current.get(mrow["away_team_id"])})
            if payload.home_short == payload.away_short:
                problems.append({"field": "short", "submitted": payload.home_short,
                                 "expected": "两队简称必须不同"})

            if problems:
                expected_view = {
                    "match_id": mrow["id"],
                    "home_team_id": mrow["home_team_id"],
                    "away_team_id": mrow["away_team_id"],
                    "home_short": current.get(mrow["home_team_id"]),
                    "away_short": current.get(mrow["away_team_id"]),
                }
                raise ApiError(
                    409, "REGISTRATION_MISMATCH",
                    "提交的画面对阵/简称与现用队名表不符，不予放行（状态未改动）",
                    {"problems": problems, "expected": expected_view},
                )

            ts = _now()
            c.execute(
                "UPDATE matches SET registered_at=?, reg_home_short=?, reg_away_short=?, "
                "reg_payload=? WHERE id=?",
                (ts, payload.home_short, payload.away_short,
                 _json_dumps(submitted), payload.match_id),
            )
            for tid, short in ((payload.home_team_id, payload.home_short),
                                (payload.away_team_id, payload.away_short)):
                c.execute(
                    "UPDATE team_names SET locked=1, locked_at=? WHERE team_id=?",
                    (ts, tid),
                )
                # 防御：锁定值必须等于现用表（上面已核验）
                if locked.get(tid) not in (None, short):
                    raise ApiError(500, "LOCK_CONFLICT", f"队伍 {tid} 锁定简称冲突")

            cur = c.execute(
                "INSERT INTO events(type, payload, result) VALUES(?,?,?)",
                ("register", _json_dumps(submitted),
                 _json_dumps({"approved": True, "locked_team_ids":
                              [payload.home_team_id, payload.away_team_id]})),
            )
            seq = int(cur.lastrowid)
            snap = load_snapshot(c)
            return {
                "approved": True,
                "idempotent": False,
                "event_seq": seq,
                "match_id": payload.match_id,
                "locked_teams": [
                    {"team_id": payload.home_team_id, "short": payload.home_short, "locked_at": ts},
                    {"team_id": payload.away_team_id, "short": payload.away_short, "locked_at": ts},
                ],
                "state": snap,
            }
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 临时换队（多场未上屏对阵一次调整 + 最小改名）
# --------------------------------------------------------------------------- #

def apply_swap(payload: SwapIn | dict, db_path: str | None = None) -> dict[str, Any]:
    if isinstance(payload, dict):
        payload = SwapIn.model_validate(payload)

    change_map: dict[str, tuple[str, str]] = {}
    for ch in payload.changes:
        if ch.match_id in change_map:
            raise ApiError(400, "DUPLICATE_CHANGE", f"批次中场次 {ch.match_id} 重复调整")
        change_map[ch.match_id] = (ch.home_team_id, ch.away_team_id)

    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            matches = {r["id"]: r for r in c.execute("SELECT * FROM matches").fetchall()}
            teams = {r["id"]: dict(r) for r in c.execute("SELECT * FROM teams").fetchall()}
            name_rows = c.execute("SELECT * FROM team_names").fetchall()
            current = {r["team_id"]: r["short"] for r in name_rows}
            locked = {r["team_id"]: r["short"] for r in name_rows if r["locked"]}
            aliases = {tid: _json_loads(t["aliases"], []) for tid, t in teams.items()}
            team_order = [r["id"] for r in c.execute("SELECT id FROM teams ORDER BY rowid")]

            # ---- 校验：场次/队伍存在、同队不成场、目标场必须未上屏 ----
            screened = []
            for mid, (h, a) in change_map.items():
                mrow = matches.get(mid)
                if mrow is None:
                    raise ApiError(404, "MATCH_NOT_FOUND", f"换队调整的场次 {mid} 不存在")
                if h not in teams or a not in teams:
                    raise ApiError(400, "TEAM_NOT_FOUND", f"场次 {mid} 引用了名单外队伍")
                if h == a:
                    raise ApiError(400, "SELF_MATCH", f"场次 {mid} 调整后双方是同一支队伍")
                if mrow["registered_at"] is not None:
                    screened.append({"match_id": mid, "registered_at": mrow["registered_at"]})
            if screened:
                # 在当前事务内留痕并提交；随后抛出的 ApiError 触发的 ROLLBACK
                # 会因事务已结束而被 write_tx 忽略，退回事件因此保留。
                c.execute(
                    "INSERT INTO events(type, payload, result) VALUES(?,?,?)",
                    ("swap_rejected", _json_dumps(payload.model_dump()),
                     _json_dumps({"code": "SWAP_TARGET_SCREENED", "screened": screened})),
                )
                c.execute("COMMIT")
                raise ApiError(
                    409, "SWAP_TARGET_SCREENED",
                    "换队只能调整未上屏的对阵；以下场次已登记上屏，本批次整体退回，原对阵与队名表不变",
                    {"screened": screened},
                )

            # ---- 候选新对阵 ----
            old_sides = {mid: (m["home_team_id"], m["away_team_id"]) for mid, m in matches.items()}
            new_sides = dict(old_sides)
            new_sides.update(change_map)

            p_old = {t for h, a in old_sides.values() for t in (h, a)}
            p_new = {t for h, a in new_sides.values() for t in (h, a)}
            counted = p_old & p_new  # 换队前后都参赛的队

            edges = list(new_sides.values())
            try:
                outcome = solve_table(
                    team_ids=team_order,
                    aliases=aliases,
                    edges=edges,
                    locked=locked,
                    current=current,
                    counted=counted,
                )
            except InfeasibleError as e:
                c.execute(
                    "INSERT INTO events(type, payload, result) VALUES(?,?,?)",
                    ("swap_rejected", _json_dumps(payload.model_dump()),
                     _json_dumps({"code": "SWAP_INFEASIBLE", "reason": e.reason,
                                 "conflicts": e.conflicts})),
                )
                c.execute("COMMIT")
                raise ApiError(
                    409, "SWAP_INFEASIBLE",
                    "按锁定简称与报名简称排不出满足同场不重名的队名表，换队退回，继续使用原对阵和队名表",
                    {"reason": e.reason, "conflicts": e.conflicts},
                ) from e

            # ---- 入账：更新对阵与整表简称（锁定队保持原值） ----
            for mid, (h, a) in change_map.items():
                c.execute("UPDATE matches SET home_team_id=?, away_team_id=? WHERE id=?",
                          (h, a, mid))
            for tid in team_order:
                c.execute("UPDATE team_names SET short=? WHERE team_id=?",
                          (outcome.names[tid], tid))

            renamed = []
            for tid in outcome.renamed_retained:
                renamed.append({
                    "team_id": tid,
                    "team_name": teams[tid]["name"],
                    "old_short": current.get(tid),
                    "new_short": outcome.names[tid],
                })

            result_summary = {
                "accepted": True,
                "changed_matches": sorted(change_map),
                "renamed": renamed,
                "renamed_count": len(renamed),
                "optimal_renamed_retained": outcome.primary_cost,
                "secondary_changes": outcome.secondary_cost,
                "explored_nodes": outcome.explored_nodes,
                "locked_preserved": locked,
            }
            cur = c.execute(
                "INSERT INTO events(type, payload, result) VALUES(?,?,?)",
                ("swap", _json_dumps(payload.model_dump()), _json_dumps(result_summary)),
            )
            seq = int(cur.lastrowid)
            snap = load_snapshot(c)
            return {
                **result_summary,
                "event_seq": seq,
                "state": snap,
            }
    finally:
        conn.close()
