"""求解器精确性与跨场连锁场景的单元测试。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from app import seed
from app.solver import InfeasibleError, solve_table


def _canonical_problem():
    setup = seed.canonical_setup()
    teams = setup["teams"]
    tids = [t["id"] for t in teams]
    aliases = {t["id"]: t["aliases"] for t in teams}
    edges0 = [(m["home_team_id"], m["away_team_id"]) for m in setup["matches"]]

    initial = solve_table(team_ids=tids, aliases=aliases, edges=edges0)

    changes = {c["match_id"]: c for c in seed.cross_swap()["changes"]}
    new_edges = []
    for m in setup["matches"]:
        ch = changes.get(m["id"])
        if ch:
            new_edges.append((ch["home_team_id"], ch["away_team_id"]))
        else:
            new_edges.append((m["home_team_id"], m["away_team_id"]))

    old_sides = {m["id"]: (m["home_team_id"], m["away_team_id"]) for m in setup["matches"]}
    new_sides = {m["id"]: (m["home_team_id"], m["away_team_id"]) for m in setup["matches"]}
    new_sides.update({mid: (c["home_team_id"], c["away_team_id"]) for mid, c in changes.items()})
    p_old = {t for h, a in old_sides.values() for t in (h, a)}
    p_new = {t for h, a in new_sides.values() for t in (h, a)}
    counted = p_old & p_new
    return tids, aliases, edges0, new_edges, initial.names, counted


def test_initial_table_uses_first_alias_and_is_valid():
    tids, aliases, edges0, _, names, _ = _canonical_problem()
    assert names["t_qf"] == "清风"
    assert names["t_xf1"] == "星火"
    assert names["t_xf2"] == "星火"  # 未同场时允许同名
    for u, v in edges0:
        assert names[u] != names[v], f"初始边 {u}-{v} 重名"
    for tid in tids:
        assert names[tid] in aliases[tid]


def test_cross_swap_minimizes_retained_renames_to_one_and_picks_chain_answer():
    tids, aliases, _, new_edges, current, counted = _canonical_problem()
    out = solve_table(
        team_ids=tids, aliases=aliases, edges=new_edges,
        current=current, counted=counted,
    )
    # 全局最优：恰好 1 个保留参赛队改名；唯一可行的 1-改名解是 xf2 -> 火
    assert out.primary_cost == 1
    assert out.renamed_retained == ["t_xf2"]
    assert out.names["t_xf2"] == "火"
    assert out.names["t_xf1"] == "星火"  # 星火一队不动

    # 所有新边同场不重名
    for u, v in new_edges:
        assert out.names[u] != out.names[v]

    # 跨场一致性：xf2 在 m7、m11 两场都用新简称“火”
    edge_set = set(new_edges)
    assert ("t_xf1", "t_xf2") in edge_set
    assert ("t_xf2", "t_yh") in edge_set
    assert out.names["t_xf2"] == "火"
    assert out.names["t_yh"] == "燎原"  # m11 对手占住“燎原”，排除 xf2 第二简称


def test_greedy_second_alias_would_collide_cross_match():
    """直观验证：若贪心把 xf2 改成第二简称“燎原”，会与 m11 的 yh=燎原 撞名。"""
    _, _, _, new_edges, current, _ = _canonical_problem()
    greedy = dict(current)
    greedy["t_xf2"] = "燎原"
    for u, v in new_edges:
        if {u, v} == {"t_xf2", "t_yh"}:
            assert greedy[u] == greedy[v]  # 确实撞了
        if {u, v} == {"t_xf1", "t_xf2"}:
            assert greedy[u] != greedy[v]


def test_locked_short_is_never_changed():
    # 三角约束 + 锁定 a=X：b 必须从 X 改名到 B2，最优改名数 1
    out = solve_table(
        team_ids=["a", "b", "c"],
        aliases={"a": ["X", "A2"], "b": ["X", "B2"], "c": ["Y"]},
        edges=[("a", "b"), ("b", "c"), ("c", "a")],
        locked={"a": "X"},
        current={"a": "X", "b": "X", "c": "Y"},
        counted={"a", "b", "c"},
    )
    assert out.names["a"] == "X"
    assert out.names["b"] == "B2"
    assert out.names["c"] == "Y"
    assert out.renamed_retained == ["b"]
    assert out.primary_cost == 1


def test_locked_value_outside_aliases_is_infeasible():
    with pytest.raises(InfeasibleError) as ei:
        solve_table(
            team_ids=["a"],
            aliases={"a": ["甲"]},
            edges=[],
            locked={"a": "外部简称"},
        )
    assert ei.value.reason == "lock_not_in_aliases"


def test_singleton_duplicate_pair_is_infeasible():
    with pytest.raises(InfeasibleError) as ei:
        solve_table(
            team_ids=["y", "z"],
            aliases={"y": ["同阈"], "z": ["同阈"]},
            edges=[("y", "z")],
        )
    assert ei.value.reason == "no_solution"


def test_empty_alias_domain_rejected():
    with pytest.raises(InfeasibleError) as ei:
        solve_table(team_ids=["a"], aliases={"a": []}, edges=[])
    assert ei.value.reason == "empty_alias"


def test_search_is_exact_for_bruteforce_small_instance():
    """对随机小实例与暴力枚举比对最优 primary cost。"""
    import itertools
    import random

    rng = random.Random(20261207)
    for case in range(40):
        n = rng.randint(2, 6)
        tids = [f"t{i}" for i in range(n)]
        vocab = ["红", "蓝", "绿"]
        aliases = {t: rng.sample(vocab, rng.randint(1, 3)) for t in tids}
        edge_set = set()
        for _ in range(rng.randint(1, 8)):
            u, v = rng.sample(tids, 2)
            edge_set.add(tuple(sorted((u, v))))
        edges = list(edge_set)
        current = {t: rng.choice(aliases[t]) for t in tids}
        counted = set(tids)

        # 暴力枚举所有赋值，求最小改名数；无可行赋值则求解器必须报 InfeasibleError
        best = None
        domains = [aliases[t] for t in tids]
        for combo in itertools.product(*domains):
            assign = dict(zip(tids, combo))
            if any(assign[u] == assign[v] for u, v in edges):
                continue
            cost = sum(1 for t in tids if assign[t] != current[t])
            if best is None or cost < best:
                best = cost

        if best is None:
            with pytest.raises(InfeasibleError):
                solve_table(team_ids=tids, aliases=aliases, edges=edges,
                             current=current, counted=counted)
            continue

        out = solve_table(team_ids=tids, aliases=aliases, edges=edges,
                          current=current, counted=counted)
        assert out.primary_cost == best, f"case {case}: solver {out.primary_cost} vs brute {best}"
        for u, v in edges:
            assert out.names[u] != out.names[v]
