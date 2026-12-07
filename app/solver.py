"""队名表精确求解器。

约束
----
* 每支队伍从其报名的至多 3 个简称中选择一个；
* 同一支队伍在所有比赛中使用同一个简称（变量按队伍建立，天然满足）；
* 每场对阵的两队简称不相等（每条比赛边是一条 ``!=`` 约束）；
* 已上屏登记的队伍简称被锁定，取值固定为锁定值。

换队重排的优化目标（字典序）
----------------------------
1. 主目标：换队前后都参赛的队伍中，新简称与旧表不同的队伍数最少；
2. 次目标：整张队名表中相对旧表发生变化的队伍数最少（稳定、确定性 tie-break）。

规模上限 16 队、每域至多 3 值。实现为位域 + 单值传播（``!=`` 约束的
弧一致性简化）+ MRV 选变量 + 偏好值序 + 分支限界的精确搜索，
保证返回的是全局最优而不是启发式近似。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence


class InfeasibleError(Exception):
    """排不出队名表。``reason`` 供 API 区分原因。"""

    def __init__(self, message: str, *, reason: str = "no_solution", conflicts: list | None = None):
        super().__init__(message)
        self.reason = reason
        self.conflicts = conflicts or []


@dataclass
class SolveOutcome:
    names: dict[str, str]
    renamed_retained: list[str]
    primary_cost: int
    secondary_cost: int
    explored_nodes: int


def _iter_bits(mask: int):
    while mask:
        bit = mask & -mask
        yield bit
        mask ^= bit


def solve_table(
    *,
    team_ids: Sequence[str],
    aliases: Mapping[str, Sequence[str]],
    edges: Sequence[tuple[str, str]],
    locked: Mapping[str, str] | None = None,
    current: Mapping[str, str] | None = None,
    counted: Sequence[str] | set[str] | None = None,
) -> SolveOutcome:
    """求解队名表。

    参数
    ----
    team_ids: 全部队伍（含候补），顺序即输出/列举顺序。
    aliases: 每队报名简称（1..3 个，按报名顺序）。
    edges: 新对阵中的比赛边 ``(team_a, team_b)``（重复边自动去重）。
    locked: 已锁定队伍 -> 锁定简称。
    current: 现用队名表 team -> short，用于改名计数与偏好。
    counted: 主目标统计集合（换队前后都参赛的队伍）。
    """
    locked = dict(locked or {})
    current = dict(current or {})
    counted_set = set(counted or ())
    ids = list(team_ids)
    id_set = set(ids)

    # ---- 全局值编号（所有简称字符串共享一个值域，位掩码即用） ----
    values: list[str] = []
    value_index: dict[str, int] = {}

    def add_value(v: str) -> int:
        if v not in value_index:
            value_index[v] = len(values)
            values.append(v)
        return value_index[v]

    for t in ids:
        for a in aliases.get(t, ()):  # type: ignore[arg-type]
            add_value(a)
    for v in locked.values():
        add_value(v)
    for v in current.values():
        add_value(v)

    # ---- 每队初始域掩码与分支值偏好顺序 ----
    domains0: dict[str, int] = {}
    branch_order: dict[str, list[int]] = {}

    for t in ids:
        raw = list(dict.fromkeys(a for a in aliases.get(t, ()) if a))  # 去重保序
        pos = [add_value(a) for a in raw]
        if t in locked:
            if locked[t] not in raw:
                raise InfeasibleError(
                    f"队伍 {t} 的锁定简称“{locked[t]}”不在其报名简称中，无法保住锁定",
                    reason="lock_not_in_aliases",
                )
            lp = add_value(locked[t])
            domains0[t] = 1 << lp
            branch_order[t] = [lp]
            continue
        if not pos:
            raise InfeasibleError(
                f"队伍 {t} 没有任何可用简称，无法排出队名表",
                reason="empty_alias",
                conflicts=[{"team_id": t, "issue": "no_alias"}],
            )
        domains0[t] = sum(1 << p for p in pos)
        # 优先沿用现用简称（零改名代价），其余按报名顺序
        pref: list[int] = []
        if t in current and current[t] in value_index:
            cp = value_index[current[t]]
            if domains0[t] & (1 << cp):
                pref.append(cp)
        pref.extend(p for p in pos if p not in pref)
        branch_order[t] = pref

    # ---- 约束边去重、规范化 ----
    adjacency: dict[str, set[str]] = {t: set() for t in ids}
    norm_edges: list[tuple[str, str]] = []
    seen_edges: set[tuple[str, str]] = set()
    for u, v in edges:
        if u == v:
            raise InfeasibleError(f"对阵 {u} vs {v} 是同一支队伍，不能成场", reason="self_match")
        if u not in id_set or v not in id_set:
            raise InfeasibleError("比赛引用了队伍名单之外的队伍", reason="unknown_team")
        key = (u, v) if u < v else (v, u)
        if key in seen_edges:
            continue
        seen_edges.add(key)
        norm_edges.append((u, v))
        adjacency[u].add(v)
        adjacency[v].add(u)

    degree = {t: len(adjacency[t]) for t in ids}

    def propagate(dom: dict[str, int]) -> bool:
        """对所有 != 边做单值传播至不动点。

        若一端域退化为单值 {x}，另一端必须剔除 x；
        任一端域清空即矛盾。
        """
        changed = True
        while changed:
            changed = False
            for u, v in norm_edges:
                mu, mv = dom[u], dom[v]
                if mu == 0 or mv == 0:
                    return False
                if mu & (mu - 1) == 0:  # u 为单值
                    bit = mu
                    if mv & bit:
                        dom[v] = mv & ~bit
                        changed = True
                        if dom[v] == 0:
                            return False
                if mv & (mv - 1) == 0:  # v 为单值
                    bit = mv
                    if dom[u] & bit:
                        dom[u] = dom[u] & ~bit
                        changed = True
                        if dom[u] == 0:
                            return False
        return True

    def delta(t: str, value_pos: int) -> tuple[int, int]:
        val = values[value_pos]
        d1 = 1 if (t in counted_set and current.get(t) is not None and current[t] != val) else 0
        d2 = 1 if (t in current and current[t] != val) else 0
        return d1, d2

    best_cost: tuple[int, int] | None = None
    best_names: dict[str, str] | None = None
    explored = 0

    def dfs(dom: dict[str, int]) -> None:
        nonlocal best_cost, best_names, explored
        explored += 1

        cur = dict(dom)
        if not propagate(cur):
            return

        # 已被传播确定的变量，其改名代价是“强制代价”，必须计入下界
        fc1 = fc2 = 0
        for t in ids:
            mask = cur[t]
            if mask and mask & (mask - 1) == 0:
                d1, d2 = delta(t, mask.bit_length() - 1)
                fc1 += d1
                fc2 += d2

        if best_cost is not None and (fc1, fc2) >= best_cost:
            return  # 不可能优于已找到的最优解

        undecided = [t for t in ids if cur[t].bit_count() > 1]
        if not undecided:
            names = {t: values[cur[t].bit_length() - 1] for t in ids}
            if best_cost is None or (fc1, fc2) < best_cost:
                best_cost = (fc1, fc2)
                best_names = names
            return

        # MRV：域最小；平手时约束最多；再平手按 id，保证确定性
        t = min(undecided, key=lambda x: (cur[x].bit_count(), -degree[x], x))

        for vp in branch_order[t]:
            bit = 1 << vp
            if not (cur[t] & bit):
                continue
            nxt = dict(cur)
            nxt[t] = bit
            dfs(nxt)

    dfs(domains0)

    if best_names is None or best_cost is None:
        raise InfeasibleError(
            "在现有简称与锁定条件下不存在满足“同场两队不同名”的队名表，退回原对阵与队名表",
            reason="no_solution",
            conflicts=[{"edges": [{"home": u, "away": v} for u, v in norm_edges]}],
        )

    renamed = [
        t for t in ids
        if t in counted_set and current.get(t) is not None and best_names[t] != current[t]
    ]
    return SolveOutcome(
        names=best_names,
        renamed_retained=renamed,
        primary_cost=best_cost[0],
        secondary_cost=best_cost[1],
        explored_nodes=explored,
    )
