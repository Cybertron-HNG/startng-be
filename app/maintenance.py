"""Maintenance mode: a switch on the admin page (super admins) that closes start.ng to everyone but admins, for example
while a batch of changes is merged and deployed.

While it's on, the API answers 503 ("down for maintenance", with Retry-After) to every request except:
- an admin's own requests (a signed-in admin passes everywhere, so admins can still use and check the site);
- signing in and "who am I" (/auth/...), so an admin can sign in to get past it;
- the admin page's own calls (/admin/...: they check for an admin themselves), /features, and /maintenance itself;
- the email provider's webhooks (bounces still need recording).
The website asks GET /maintenance before it draws a page and shows only the maintenance page to everyone else
(src/maintenance in startng-fe). Background work (emails, tournaments) keeps running.

The switch is kept as a row in feature_switches named "_maintenance". It is not a feature: the FEATURES setting (even "*")
never turns it on, and flags.py leaves rows starting with "_" out of the features."""
import time
from datetime import datetime

import jwt
from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from . import admin as adm
from .admin import AdminUser, require_super
from .config import settings
from .db import SessionLocal, get_db
from .models import FeatureSwitch, User

KEY = "_maintenance"
CACHE_SECONDS = 5  # how long a server keeps the switch's state before reading it again
ADMIN_SECONDS = 60  # how long "this token belongs to an admin" is remembered
RETRY_AFTER = "600"  # seconds: tells search engines and clients it's temporary
OPEN = ("/maintenance", "/auth/", "/admin/", "/features", "/email/webhooks/")
MESSAGE = "start.ng is down for maintenance. We'll be back soon."

_state: dict = {"at": -1e9, "on": False, "since": None}
_admins: dict[str, float] = {}  # token -> until when it's known to be an admin's

router = APIRouter(tags=["maintenance"])
admin_router = APIRouter(prefix="/admin/maintenance", tags=["admin"])


class MaintenanceOut(BaseModel):
    on: bool
    since: datetime | None = None
    changed_by: str | None = None
    message: str = MESSAGE


class MaintenanceIn(BaseModel):
    on: bool


def _read(db: Session) -> FeatureSwitch | None:
    return db.get(FeatureSwitch, KEY)


def state() -> tuple[bool, datetime | None]:
    """Whether maintenance mode is on, and since when. Read from the database at most every few seconds."""
    now = time.monotonic()
    if now - _state["at"] > CACHE_SECONDS:
        try:
            with SessionLocal() as db:
                row = _read(db)
                _state["on"], _state["since"] = (bool(row.enabled), row.changed_at) if row else (False, None)
        except Exception:  # no database yet: the site stays open
            _state["on"], _state["since"] = False, None
        _state["at"] = now
    return _state["on"], _state["since"]


def _forget() -> None:
    _state["at"] = -1e9


def _is_admin_token(token: str) -> bool:
    """Whether this sign-in belongs to an admin (remembered for a minute, so admins' requests don't each hit the database)."""
    if _admins.get(token, 0) > time.monotonic():
        return True
    try:
        claims = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
        if claims.get("typ"):  # a live-room ticket or a game session, not a sign-in
            return False
        with SessionLocal() as db:
            user = db.get(User, int(claims["sub"]))
            ok = user is not None and user.blocked_at is None and adm.admin_of(db, user) is not None
    except (jwt.PyJWTError, KeyError, ValueError):
        return False
    if ok:
        if len(_admins) > 500:
            _admins.clear()
        _admins[token] = time.monotonic() + ADMIN_SECONDS
    return ok


async def guard(request: Request, call_next):
    """The middleware: while maintenance mode is on, only admins and the open paths get through."""
    path = request.url.path
    if request.method == "OPTIONS" or path.startswith(OPEN) or path == "/maintenance":
        return await call_next(request)
    on, _ = await run_in_threadpool(state)
    if not on:
        return await call_next(request)
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() == "bearer " and await run_in_threadpool(_is_admin_token, auth[7:]):
        return await call_next(request)
    return JSONResponse({"ok": False, "code": "maintenance", "detail": MESSAGE}, status_code=503,
                        headers={"Retry-After": RETRY_AFTER, "Cache-Control": "no-store"})


@router.get("/maintenance", response_model=MaintenanceOut)
def get_state(db: Session = Depends(get_db)):
    """Whether the site is closed for maintenance (the website asks this before drawing a page)."""
    row = _read(db)
    return MaintenanceOut(on=bool(row and row.enabled), since=row.changed_at if row and row.enabled else None)


@admin_router.get("", response_model=MaintenanceOut)
def admin_state(admin: AdminUser = Depends(require_super), db: Session = Depends(get_db)):
    row = _read(db)
    return MaintenanceOut(on=bool(row and row.enabled), since=row.changed_at if row else None, changed_by=row.changed_by if row else None)


@admin_router.put("", response_model=MaintenanceOut)
def switch(body: MaintenanceIn, admin: AdminUser = Depends(require_super), db: Session = Depends(get_db)):
    """Turn maintenance mode on or off. Takes effect on every server within a few seconds."""
    row = _read(db)
    if row is None:
        row = FeatureSwitch(feature=KEY, enabled=body.on, changed_by=admin.email)
        db.add(row)
    else:
        row.enabled, row.changed_by = body.on, admin.email
    adm.log(db, admin, "maintenance.on" if body.on else "maintenance.off")
    db.commit()
    db.refresh(row)
    _forget()
    return MaintenanceOut(on=row.enabled, since=row.changed_at, changed_by=row.changed_by)
