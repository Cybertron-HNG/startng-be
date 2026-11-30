"""An admin emails a game's developer from the admin page: the message goes out in start.ng's email, and it counts
as a contact (toward the contacts needed before a developer can be blocked)."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base, get_db
from app.features.email import service
from app.features.email.models import Email
from app.features.email.provider import LogProvider
from app.main import app
from app.models import DeveloperContact, Game, GameReport, User
from app.security import create_token

BODY = {"subject": "Spellbridge needs a cover", "message": "Hi there.\n\nIt has no cover yet.\nAdd one & push.", "game_name": "spellbridge"}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(settings, "super_admin_emails", "boss@example.com")
    monkeypatch.setattr(settings, "features", "email")
    monkeypatch.setattr(settings, "email_merge_minutes", 0)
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
    monkeypatch.setattr(service, "SessionLocal", Session)
    with Session() as db:
        users = {k: User(email=f"{k}@example.com", name=n, google_sub=f"g-{k}") for k, n in
                 (("boss", "Boss"), ("muftee", "Muftiat Bakare"), ("ada", "Ada"))}
        db.add_all(users.values())
        db.flush()
        db.add(Game(name="spellbridge", owner_id=users["muftee"].id, repo_url="https://github.com/m/spellbridge"))
        db.add(Game(name="ada-game", owner_id=users["ada"].id, repo_url="https://github.com/ada/ada-game"))
        db.commit()
        ids = {k: u.id for k, u in users.items()}
        tokens = {k: {"Authorization": f"Bearer {create_token(u.id)}"} for k, u in users.items()}
    yield TestClient(app), tokens, ids, Session
    app.dependency_overrides.clear()


def test_an_admin_emails_a_developer_about_their_game(env):
    client, tokens, ids, Session = env
    r = client.post(f"/admin/developers/{ids['muftee']}/email", json=BODY, headers=tokens["boss"])
    assert r.status_code == 201, r.text
    assert [c["issue"] for c in r.json()["contacts"]] == ["Emailed: Spellbridge needs a cover"]  # counts as a contact
    provider = LogProvider()
    with Session() as db:
        service.send_due(db, provider)
        row = db.scalar(select(Email))
        assert row.status == "sent" and row.to_email == "muftee@example.com"
    message = provider.sent[0]
    assert message.subject == "Spellbridge needs a cover"
    assert ">Hi Muftiat,</p>" in message.html and ">Hi there.</p>" in message.html
    assert ">It has no cover yet.<br>Add one &amp; push.</p>" in message.html  # escaped, line breaks kept
    assert "About your game:</b> Spellbridge" in message.html and "/?profile" in message.html
    assert "unsubscribe" in message.html.lower()  # start.ng's usual footer
    assert "It has no cover yet.\nAdd one & push." in message.text


def test_only_admins_who_can_contact_developers(env):
    client, tokens, ids, Session = env
    assert client.post(f"/admin/developers/{ids['muftee']}/email", json=BODY, headers=tokens["ada"]).status_code in (403, 404)
    assert client.post(f"/admin/developers/{ids['muftee']}/email", json=BODY).status_code == 401


def test_the_game_and_report_must_be_theirs(env):
    client, tokens, ids, Session = env
    other = {**BODY, "game_name": "ada-game"}
    assert client.post(f"/admin/developers/{ids['muftee']}/email", json=other, headers=tokens["boss"]).status_code == 422
    with Session() as db:
        report = GameReport(game_name="spellbridge", reporter_id=ids["ada"], reason="no_cover")
        db.add(report)
        db.commit()
        rid = report.id
    with_report = {**BODY, "report_id": rid}
    assert client.post(f"/admin/developers/{ids['muftee']}/email", json=with_report, headers=tokens["boss"]).status_code == 201
    assert client.post(f"/admin/developers/{ids['muftee']}/email", json=with_report, headers=tokens["boss"]).status_code == 409  # once per report


def test_no_email_to_a_bounced_or_unchecked_address(env):
    client, tokens, ids, Session = env
    with Session() as db:
        db.get(User, ids["muftee"]).google_sub = None
        db.commit()
    r = client.post(f"/admin/developers/{ids['muftee']}/email", json=BODY, headers=tokens["boss"])
    assert r.status_code == 409 and "Record" in r.json()["detail"]
    with Session() as db:
        assert db.scalar(select(DeveloperContact)) is None  # nothing sent, so nothing recorded


def test_off_with_the_email_feature(env, monkeypatch):
    client, tokens, ids, Session = env
    monkeypatch.setattr(settings, "features", "")
    assert client.post(f"/admin/developers/{ids['muftee']}/email", json=BODY, headers=tokens["boss"]).status_code == 404
