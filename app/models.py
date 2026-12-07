"""请求 / 响应 Pydantic 模型。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .config import MAX_ALIASES_PER_TEAM, MAX_TEAMS


class TeamIn(BaseModel):
    id: str = Field(min_length=1, max_length=64, description="队伍稳定标识，如 t_qingfeng")
    name: str = Field(min_length=1, max_length=100, description="队伍全称")
    aliases: list[str] = Field(
        min_length=1,
        max_length=MAX_ALIASES_PER_TEAM,
        description="报名简称，至多 3 个，按偏好顺序",
    )
    alternate: bool = Field(default=False, description="是否为候补队伍（含在 16 队名额内）")

    @field_validator("id", "name")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("不能为空字符串")
        return v

    @field_validator("aliases")
    @classmethod
    def _clean_aliases(cls, v: list[str]) -> list[str]:
        cleaned: list[str] = []
        for a in v:
            if not isinstance(a, str):
                raise ValueError("简称必须是字符串")
            a = a.strip()
            if not a:
                raise ValueError("简称不能为空")
            if len(a) > 20:
                raise ValueError("单个简称最长 20 个字符")
            if a not in cleaned:  # 去重保序
                cleaned.append(a)
        if not cleaned:
            raise ValueError("每队至少报 1 个简称")
        if len(cleaned) > MAX_ALIASES_PER_TEAM:
            raise ValueError(f"每队至多 {MAX_ALIASES_PER_TEAM} 个简称")
        return cleaned


class MatchIn(BaseModel):
    id: str = Field(min_length=1, max_length=64, description="场次标识，如 m1")
    home_team_id: str = Field(min_length=1, max_length=64)
    away_team_id: str = Field(min_length=1, max_length=64)


class SetupIn(BaseModel):
    competition_name: str | None = Field(default=None, max_length=120)
    teams: list[TeamIn] = Field(min_length=1, max_length=MAX_TEAMS)
    matches: list[MatchIn] = Field(min_length=1, max_length=1000)

    @field_validator("competition_name")
    @classmethod
    def _strip_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None


class RegisterIn(BaseModel):
    """导播上屏前提交的画面对阵 + 简称。必须与现用表完全相符才放行。"""

    match_id: str = Field(min_length=1, max_length=64)
    home_team_id: str = Field(min_length=1, max_length=64)
    away_team_id: str = Field(min_length=1, max_length=64)
    home_short: str = Field(min_length=1, max_length=20)
    away_short: str = Field(min_length=1, max_length=20)

    @field_validator("home_short", "away_short")
    @classmethod
    def _strip_short(cls, v: str) -> str:
        return v.strip()


class SwapChangeIn(BaseModel):
    """一次换队调整中，某场未上屏对阵的新双方。"""

    match_id: str = Field(min_length=1, max_length=64)
    home_team_id: str = Field(min_length=1, max_length=64)
    away_team_id: str = Field(min_length=1, max_length=64)


class SwapIn(BaseModel):
    changes: list[SwapChangeIn] = Field(min_length=1, max_length=100)
    reason: str | None = Field(default=None, max_length=200)

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict | list | None = None


class SeedIn(BaseModel):
    scenario: Literal["canonical", "infeasible"] = "canonical"


# --------------------------------------------------------------------------- #
# 票局 / 口播稿
# --------------------------------------------------------------------------- #

class BallotOpenIn(BaseModel):
    """给一场已上屏的场次开票局。"""

    match_id: str = Field(min_length=1, max_length=64, description="已上屏场次 id，如 m1")
    seats: int = Field(ge=3, le=15, description="评委席数 3..15")


class VoteIn(BaseModel):
    """某席位投给场上的一队；同一席位再投即改投。"""

    seat: int = Field(ge=1, le=15, description="席位号 1..席位总数")
    team_id: str = Field(min_length=1, max_length=64, description="只能投给场上两队之一")


class ScriptClaimIn(BaseModel):
    """领取口播稿。winner_team_id 可省略（由当前唯一锁定胜方推断）。"""

    session_id: int = Field(ge=1)
    winner_team_id: str | None = Field(
        default=None, min_length=1, max_length=64,
        description="希望口播的胜方；省略则取当前唯一可锁定胜方",
    )


class DemoBallotIn(BaseModel):
    seats: int = Field(default=5, ge=3, le=15, description="演示票局的评委席数")
