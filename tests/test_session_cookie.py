"""The sign-in's backup cookie (app/routers/session_cookie.py): saved from a sign-in, traded back for a fresh sign-in when the
website lost its own (Safari deletes it after 7 days away), cleared on sign-out."""
from datetime import timedelta

import jwt

from app.config import settings
from app.live import create_ticket
from app.routers.session_cookie import COOKIE
from tests.test_publish import env  # noqa: F401  (a database with two players, ada and tunde)
from tests.test_sessions import ada_id, token_with


def claims(token):
    return jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])


def cookie_from(res) -> str:
    """The cookie's value in a Set-Cookie answer, after checking it's locked down."""
    header = res.headers["set-cookie"]
    for part in ("HttpOnly", "Secure", "SameSite=strict", "Path=/_auth"):
        assert part.lower() in header.lower(), (part, header)
    return header.split(";")[0].split("=", 1)[1]


def restore(client, cookie):
    client.cookies.clear()  # the test client keeps cookies by itself; send exactly this one
    return client.post("/auth/session/restore", headers={"cookie": f"{COOKIE}={cookie}"} if cookie else {})


def test_a_sign_in_is_saved_and_comes_back_after_safari_wiped_it(env):
    client, *_ = env
    uid = ada_id(client)
    signed_in = token_with(uid, timedelta(days=300), remember=True)
    saved = client.post("/auth/session", headers={"Authorization": f"Bearer {signed_in}"})
    assert saved.status_code == 204
    cookie = cookie_from(saved)
    assert "max-age=31536000" in saved.headers["set-cookie"].lower()  # as long as staying signed in lasts (a year)
    back = restore(client, cookie)
    assert back.status_code == 200
    assert back.json()["user"]["email"] == "ada@example.com"
    fresh = back.json()["access_token"]
    assert claims(fresh)["sub"] == str(uid) and claims(fresh)["rem"] == 1  # still "keep me signed in"
    assert cookie_from(back)  # and the cookie is renewed


def test_a_week_sign_in_keeps_a_week_cookie(env):
    client, *_ = env
    week = token_with(ada_id(client), timedelta(days=5))
    saved = client.post("/auth/session", headers={"Authorization": f"Bearer {week}"})
    assert "max-age=604800" in saved.headers["set-cookie"].lower()
    assert "rem" not in claims(restore(client, cookie_from(saved)).json()["access_token"])


def test_only_a_real_sign_in_can_be_saved(env):
    client, *_ = env
    uid = ada_id(client)
    assert client.post("/auth/session").status_code == 401
    assert client.post("/auth/session", headers={"Authorization": "Bearer nonsense"}).status_code == 401
    expired = token_with(uid, timedelta(seconds=-5))
    assert client.post("/auth/session", headers={"Authorization": f"Bearer {expired}"}).status_code == 401
    ticket = create_ticket(uid, "hangout")  # a live-room ticket is never a sign-in
    assert client.post("/auth/session", headers={"Authorization": f"Bearer {ticket}"}).status_code == 401


def test_a_bad_or_missing_cookie_restores_nothing_and_is_cleared(env):
    client, *_ = env
    assert restore(client, None).status_code == 401
    res = restore(client, "nonsense")
    assert res.status_code == 401
    assert 'startng_session=""' in res.headers["set-cookie"] or "max-age=0" in res.headers["set-cookie"].lower()


def test_a_blocked_player_cannot_come_back_from_the_cookie(env):
    from app.db import get_db
    from app.models import User

    client, *_ = env
    uid = ada_id(client)
    cookie = cookie_from(client.post("/auth/session", headers={"Authorization": f"Bearer {token_with(uid, timedelta(days=5))}"}))
    db = next(client.app.dependency_overrides[get_db]())
    db.get(User, uid).blocked_at = db.get(User, uid).created_at
    db.commit()
    assert restore(client, cookie).status_code == 401


def test_signing_out_clears_the_cookie(env):
    client, *_ = env
    res = client.delete("/auth/session")
    assert res.status_code == 204
    assert "max-age=0" in res.headers["set-cookie"].lower() and "path=/_auth" in res.headers["set-cookie"].lower()
