import pytest
from fastapi.testclient import TestClient

from app import db as app_db
from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_db, "DB_PATH", tmp_path / "api_test.db")
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def tokens(client):
    def get(name, pin):
        r = client.post("/auth/login", json={"name": name, "pin": pin})
        assert r.status_code == 200, r.text
        return r.json()["token"]

    return {
        "inspector": get("Deepa", "1111"),
        "production_lead": get("Sanjay", "2222"),
        "quality_head": get("Vikram", "3333"),
    }


def post_reading(client, token, lot_id, sample_no, measured_mm):
    return client.post(
        f"/lots/{lot_id}/inspections",
        json={"sample_no": sample_no, "measured_mm": measured_mm},
        headers={"Authorization": f"Bearer {token}"},
    )
