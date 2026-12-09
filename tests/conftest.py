import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app as app_module


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "crm.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    session = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    monkeypatch.setattr(app_module, "engine", eng)
    monkeypatch.setattr(app_module, "SessionLocal", session)
    monkeypatch.setattr(app_module, "DB_PATH", str(db_file))
    app_module.seed()
    with TestClient(app_module.app) as test_client:
        yield test_client
    eng.dispose()
