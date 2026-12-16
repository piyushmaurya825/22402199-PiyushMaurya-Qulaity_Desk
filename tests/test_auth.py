import time

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app import db as app_db
from app.auth import (create_token, decode_token, get_current_user,
                      get_scanner_user, require_roles)
from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_db, "DB_PATH", tmp_path / "auth_test.db")
    with TestClient(app) as c:
        yield c


def login(client, name, pin):
    r = client.post("/auth/login", json={"name": name, "pin": pin})
    return r


# ---------- PIN login ----------

def test_login_returns_token_with_role(client):
    r = login(client, "Deepa", "1111")
    assert r.status_code == 200
    body = r.json()
    assert body["user"]["role"] == "inspector"
    assert body["token"].count(".") == 1  # body.signature


def test_login_roles_per_user(client):
    assert login(client, "Sanjay", "2222").json()["user"]["role"] == "production_lead"
    assert login(client, "Vikram", "3333").json()["user"]["role"] == "quality_head"


def test_login_wrong_pin_rejected(client):
    assert login(client, "Deepa", "9999").status_code == 401


def test_login_unknown_user_rejected(client):
    assert login(client, "Mallory", "1111").status_code == 401


# ---------- token round-trip & fail-closed decode ----------

def test_token_round_trip_and_expiry(client):
    token = login(client, "Deepa", "1111").json()["token"]
    payload = decode_token(token)
    assert payload["role"] == "inspector" and payload["name"] == "Deepa"

    expired = create_token({"user_id": 1, "name": "Deepa", "role": "inspector"}, ttl_seconds=-1)
    assert decode_token(expired) is None


def test_tampered_token_rejected(client):
    token = login(client, "Deepa", "1111").json()["token"]
    body, sig = token.rsplit(".", 1)
    assert decode_token(f"{body}.{'0' if sig[0] != '0' else '1'}{sig[1:]}") is None
    assert decode_token(f"garbage.{sig}") is None


def test_me_endpoint_requires_token(client):
    token = login(client, "Deepa", "1111").json()["token"]
    assert client.get("/users/me").status_code == 401
    r = client.get("/users/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200 and r.json()["role"] == "inspector"


def test_garbage_token_is_401_on_protected_route(client):
    r = client.get("/users/me", headers={"Authorization": "Bearer not.a.token"})
    assert r.status_code == 401


# ---------- require_roles helper ----------

def _mini_app():
    mini = FastAPI()

    @mini.get("/head-only")
    def head_only(user=Depends(require_roles("quality_head"))):
        return {"role": user["role"]}

    @mini.get("/any-of")
    def any_of(user=Depends(require_roles("inspector", "quality_head"))):
        return {"role": user["role"]}

    return mini


def _fake_user(role):
    return {"user_id": 1, "name": "X", "role": role}


def test_require_roles_allows_listed_role():
    mini = _mini_app()
    mini.dependency_overrides[get_current_user] = lambda: _fake_user("quality_head")
    c = TestClient(mini)
    assert c.get("/head-only").status_code == 200


def test_require_roles_denies_unlisted_role():
    mini = _mini_app()
    mini.dependency_overrides[get_current_user] = lambda: _fake_user("inspector")
    c = TestClient(mini)
    assert c.get("/head-only").status_code == 403
    assert c.get("/any-of").status_code == 200  # inspector in (inspector, quality_head)


def test_require_roles_overrides_apply_to_real_tokens(client):
    # sanity: with no override on the real app, a Deepa token still passes /users/me
    token = login(client, "Deepa", "1111").json()["token"]
    assert client.get("/users/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200


# ---------- dispatch scanner API key ----------

def _scanner_app():
    mini = FastAPI()

    @mini.get("/scan")
    def scan(scanner=Depends(get_scanner_user)):
        return {"role": scanner["role"]}

    return mini


def test_scanner_valid_api_key(tmp_path, monkeypatch, client):
    monkeypatch.setattr(app_db, "DB_PATH", tmp_path / "auth_test.db")
    c = TestClient(_scanner_app())
    r = c.get("/scan", headers={"X-API-Key": "dispatch-scanner-local-key"})  # seeded default
    assert r.status_code == 200 and r.json()["role"] == "scanner"


def test_scanner_wrong_or_missing_key_denied(client):
    c = TestClient(_scanner_app())
    assert c.get("/scan").status_code == 401
    assert c.get("/scan", headers={"X-API-Key": "nope"}).status_code == 401


def test_scanner_key_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("QUALITY_DESK_SCANNER_KEY", "prod-key")
    monkeypatch.setattr(app_db, "DB_PATH", tmp_path / "env_test.db")
    from app import seed as seed_mod
    seed_mod.SCANNER_API_KEY = "prod-key"
    conn = app_db.get_conn(tmp_path / "env_test.db")
    app_db.init_db(conn)
    seed_mod.run(conn)
    conn.close()
    c = TestClient(_scanner_app())
    assert c.get("/scan", headers={"X-API-Key": "prod-key"}).status_code == 200
    assert c.get("/scan", headers={"X-API-Key": "dispatch-scanner-local-key"}).status_code == 401
