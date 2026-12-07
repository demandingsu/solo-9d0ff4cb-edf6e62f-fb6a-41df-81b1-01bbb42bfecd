"""pytest 公共夹具：每个测试用独立 SQLite 文件，关闭自动播种。"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

# 必须在导入 app.* 之前设置
os.environ.setdefault("AUTO_SEED", "0")
_TMP = Path(tempfile.mkdtemp(prefix="debate-pytest-"))
os.environ["DEBATE_DB"] = str(_TMP / "pytest.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = str(tmp_path / "api.db")
    monkeypatch.setattr("app.config.DB_PATH", db_path)
    monkeypatch.setattr("app.db.DB_PATH", db_path)
    monkeypatch.setattr("app.main.DB_PATH", db_path)
    db.init_db(db_path=db_path)
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def db_path(tmp_path):
    path = str(tmp_path / "concurrency.db")
    db.init_db(db_path=path)
    return path
