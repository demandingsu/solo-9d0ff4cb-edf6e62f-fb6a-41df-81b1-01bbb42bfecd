"""内置演示赛程：14 支队伍（含 4 支候补，<=16）、8 场对阵。

剧情设计（供 /docs 与 scripts/live_check.py 实测）：
* 星火一队(t_xf1) 与 星火二队(t_xf2) 都把“星火”报为首选简称，
  初始赛程里两队从不同场，现用表允许同简称共存（同场不重名即可）；
* 跨场换队批次 CROSS_SWAP 一次调整 m2/m3/m4/m7/m8 五场未上屏对阵，
  其中 m7 被改成 星火一队 vs 星火二队 —— 旧表下这场两队都叫“星火”，
  必须有保留参赛队改名；
* 这是一条跨场连锁：星火二队的第二简称“燎原”恰好是其另一场 m11
  对手萤火队(t_yh) 的首选简称；星火一队的两个备选“燧光/星”分别被
  其跨场场次 m9 争锋队(t_zf=燧光)、m10 落霞队(t_lx=星) 占住。
  因而“只改 1 个保留队”的全局唯一最优解是把星火二队改为第三简称“火”，
  且“火”在 m7、m11 两场同时使用（同队跨场同名）；
* m1（清风 vs 明月）不被换队批次触及，用作上屏登记 / 撞队赛跑的场次；
  清风同时出现在 m1、m5，明月同时出现在 m1、m6，用于验证跨场同名。
"""
from __future__ import annotations

import copy
from typing import Any

CANONICAL_SETUP: dict[str, Any] = {
    "competition_name": "辩论赛导播队名演示赛",
    "teams": [
        {"id": "t_qf", "name": "清风辩论队", "aliases": ["清风", "清风队", "青"]},
        {"id": "t_my", "name": "明月辩论队", "aliases": ["明月", "月明", "月"]},
        {"id": "t_ch", "name": "长河辩论队", "aliases": ["长河", "川流", "河"]},
        {"id": "t_lx", "name": "落霞辩论队", "aliases": ["星", "霞光", "夕"]},
        {"id": "t_gc", "name": "古潮辩论队", "aliases": ["古潮", "潮声", "古"]},
        {"id": "t_hm", "name": "寒梅辩论队", "aliases": ["寒梅", "梅影", "雪"]},
        {"id": "t_xf1", "name": "星火一队", "aliases": ["星火", "燧光", "星"]},
        {"id": "t_xf2", "name": "星火二队", "aliases": ["星火", "燎原", "火"]},
        {"id": "t_zf", "name": "争锋辩论队", "aliases": ["燧光", "锋芒", "争"]},
        {"id": "t_yh", "name": "萤火辩论队", "aliases": ["燎原", "萤火", "火"]},
        {"id": "t_xb", "name": "候补·玄鸟队", "aliases": ["玄鸟", "玄", "乌"], "alternate": True},
        {"id": "t_bh", "name": "候补·白虎队", "aliases": ["白虎", "白", "虎"], "alternate": True},
        {"id": "t_ql", "name": "候补·青鸾队", "aliases": ["青鸾", "鸾", "青"], "alternate": True},
        {"id": "t_qz", "name": "候补·朱雀队", "aliases": ["朱雀", "朱", "雀"], "alternate": True},
    ],
    "matches": [
        {"id": "m1", "home_team_id": "t_qf", "away_team_id": "t_my"},
        {"id": "m2", "home_team_id": "t_ch", "away_team_id": "t_lx"},
        {"id": "m3", "home_team_id": "t_gc", "away_team_id": "t_hm"},
        {"id": "m4", "home_team_id": "t_zf", "away_team_id": "t_yh"},
        {"id": "m5", "home_team_id": "t_qf", "away_team_id": "t_ch"},
        {"id": "m6", "home_team_id": "t_my", "away_team_id": "t_lx"},
        {"id": "m7", "home_team_id": "t_xf1", "away_team_id": "t_zf"},
        {"id": "m8", "home_team_id": "t_xf2", "away_team_id": "t_hm"},
        {"id": "m9", "home_team_id": "t_xf1", "away_team_id": "t_zf"},
        {"id": "m10", "home_team_id": "t_xf1", "away_team_id": "t_lx"},
        {"id": "m11", "home_team_id": "t_xf2", "away_team_id": "t_yh"},
    ],
}

# 跨场换队批次：一次调整 5 场未上屏对阵（含候补上场与重新配对）
CROSS_SWAP: dict[str, Any] = {
    "reason": "临时候补换队 + 赛程重排（演示跨场改名最优）",
    "changes": [
        {"match_id": "m2", "home_team_id": "t_ch", "away_team_id": "t_xb"},
        {"match_id": "m3", "home_team_id": "t_ql", "away_team_id": "t_hm"},
        {"match_id": "m4", "home_team_id": "t_qz", "away_team_id": "t_zf"},
        {"match_id": "m7", "home_team_id": "t_xf1", "away_team_id": "t_xf2"},
        {"match_id": "m8", "home_team_id": "t_bh", "away_team_id": "t_hm"},
    ],
}

# 撞上登记的换队：把 m1 的明月换成候补白虎（用于赛跑 / 顺序演示）
RACE_SWAP: dict[str, Any] = {
    "reason": "m1 临阵换队（与上屏登记撞车的演示批次）",
    "changes": [
        {"match_id": "m1", "home_team_id": "t_qf", "away_team_id": "t_bh"},
    ],
}

# 锁保演示：m2 含已锁定的长河（m1 登记后长河并未被锁——
# 注意：登记 m1 锁的是 qf/my；这里改 m5 让 qf 的跨场对手变化，验证 qf 锁定简称不动）
LOCK_PRESERVE_SWAP: dict[str, Any] = {
    "reason": "上屏后调整含锁定队清风的其他未上屏场次",
    "changes": [
        {"match_id": "m5", "home_team_id": "t_qf", "away_team_id": "t_ql"},
    ],
}

# 排不出的换队：把两个只有同一个单简称“阈”的队伍配到一起
INFEASIBLE_SETUP: dict[str, Any] = {
    "competition_name": "排不出退回演示赛",
    "teams": [
        {"id": "t_x", "name": "甲队", "aliases": ["甲", "甲二"]},
        {"id": "t_y", "name": "乙队", "aliases": ["同阈"]},
        {"id": "t_z", "name": "丙队", "aliases": ["同阈"]},
    ],
    "matches": [
        {"id": "m1", "home_team_id": "t_x", "away_team_id": "t_y"},
        {"id": "m2", "home_team_id": "t_x", "away_team_id": "t_z"},
    ],
}

INFEASIBLE_SWAP: dict[str, Any] = {
    "reason": "把两个单简称同为“同阈”的队配成一场，必然排不出",
    "changes": [
        {"match_id": "m2", "home_team_id": "t_y", "away_team_id": "t_z"},
    ],
}


def canonical_setup() -> dict[str, Any]:
    return copy.deepcopy(CANONICAL_SETUP)


def cross_swap() -> dict[str, Any]:
    return copy.deepcopy(CROSS_SWAP)


def race_swap() -> dict[str, Any]:
    return copy.deepcopy(RACE_SWAP)


def lock_preserve_swap() -> dict[str, Any]:
    return copy.deepcopy(LOCK_PRESERVE_SWAP)
