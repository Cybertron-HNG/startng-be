"""Maintenance mode (app/maintenance.py): a super admin closes start.ng; everyone else gets 503 from the API until it's off,
while admins, signing in and the admin page keep working."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import flags, maintenance
from app.config import settings
from app.db import Base, get_db
from app.live import create_ticket
from app.main import app
from app.models import FeatureSwitch, User
from app.security import create_token


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(settings, "super_admin_emails", "boss@example.com")
    monkeypatch.setattr(settings, "features", "*")  # even "everything on" never turns maintenance on
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)

    def override_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(maintenance, "SessionLocal", Session)
    monkeypatch.setattr("app.db.SessionLocal", Session)  # flags.py reads the switches through it
    maintenance._forget()
    maintenance._admins.clear()
    flags._cache["at"] = -1e9
    with Session() as db:
        users = {k: User(email=f"{k}@example.com", name=k.title(), google_sub=f"g-{k}") for k in ("boss", "ada")}
        db.add_all(users.values())
        db.commit()
        tokens = {k: {"Authorization": f"Bearer {create_token(u.id)}"} for k, u in users.items()}
        ids = {k: u.id for k, u in users.items()}
    yield TestClient(app), tokens, ids, Session
    app.dependency_overrides.clear()
    maintenance._forget()
    flags._cache["at"] = -1e9


def turn(client, tokens, on: bool):
    r = client.put("/admin/maintenance", json={"on": on}, headers=tokens["boss"])
    assert r.status_code == 200, r.text
    return r.json()


def test_off_by_default_and_the_site_works(env):
    client, tokens, *_ = env
    assert client.get("/maintenance").json()["on"] is False
    assert client.get("/games").status_code == 200


def test_on_closes_the_api_to_everyone_but_admins(env):
    client, tokens, *_ = env
    assert turn(client, tokens, True)["on"] is True
    assert client.get("/maintenance").json()["on"] is True
    closed = client.get("/games")
    assert closed.status_code == 503 and closed.json()["code"] == "maintenance"
    assert closed.headers["retry-after"] == maintenance.RETRY_AFTER
    assert client.get("/games", headers=tokens["ada"]).status_code == 503  # a player, signed in
    assert client.get("/games", headers=tokens["boss"]).status_code == 200  # an admin goes everywhere
    assert client.get("/auth/me", headers=tokens["ada"]).status_code == 200  # signing in and "who am I" stay open
    assert client.get("/features").status_code == 200
    assert client.get("/admin/maintenance", headers=tokens["ada"]).status_code in (403, 404)  # the admin routes check for themselves
    assert turn(client, tokens, False)["on"] is False
    assert client.get("/games").status_code == 200


def test_a_game_ticket_is_not_an_admin(env):
    client, tokens, ids, _ = env
    turn(client, tokens, True)
    ticket = create_ticket(ids["boss"], "hangout")
    assert client.get("/games", headers={"Authorization": f"Bearer {ticket}"}).status_code == 503


def test_only_super_admins_switch_it(env):
    client, tokens, *_ = env
    assert client.put("/admin/maintenance", json={"on": True}, headers=tokens["ada"]).status_code in (403, 404)
    assert client.put("/admin/maintenance", json={"on": True}).status_code == 401
    assert client.get("/maintenance").json()["on"] is False


def test_it_is_not_a_feature(env):
    client, tokens, _, Session = env
    turn(client, tokens, True)
    flags._cache["at"] = -1e9
    assert flags.enabled_features() == {"*"}  # the row doesn't count as a feature switched on or off
    assert "_maintenance" not in [f["name"] for f in client.get("/admin/features", headers=tokens["boss"]).json()]
    assert client.put("/admin/features/_maintenance", json={"enabled": False}, headers=tokens["boss"]).status_code == 404
    with Session() as db:
        assert db.get(FeatureSwitch, "_maintenance").changed_by == "boss@example.com"
