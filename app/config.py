"""运行配置：全部可由环境变量覆盖。"""
from __future__ import annotations

import os
from pathlib import Path


def _default_db_path() -> str:
    env = os.environ.get("DEBATE_DB")
    if env:
        return env
    # 本地直接运行时落在仓库 data/ 下；容器内由环境变量指向 /data
    return str(Path(__file__).resolve().parent.parent / "data" / "debate.db")


DB_PATH: str = _default_db_path()
AUTO_SEED: bool = os.environ.get("AUTO_SEED", "0") == "1"
MAX_TEAMS = 16
MAX_ALIASES_PER_TEAM = 3
