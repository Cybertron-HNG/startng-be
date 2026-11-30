"""A backup of the sign-in in a cookie, so iPhones stay signed in.

The website keeps its sign-in in localStorage. Safari (every browser on an iPhone) deletes what a site's own scripts saved after 7
days without a visit, "Keep me signed in" or not, but not a cookie the server set for its own site. So the website also asks
for this cookie, and when its saved sign-in is gone it trades the cookie for a fresh one.

The website calls these through start.ng/_auth/session (nginx forwards them here), never api.start.ng directly: the cookie then
belongs to start.ng itself and comes from its own address. Safari caps cookies that come from another server's address at 7 days.

- POST   /auth/session          with the sign-in (Bearer): save it in the cookie (also renews the cookie's lifetime).
- POST   /auth/session/restore  with the cookie: a fresh sign-in, and the user, like signing in does.
- DELETE /auth/session          clear the cookie (signing out).

The cookie is HttpOnly (scripts can't read it), Secure, SameSite=Strict (only sent by start.ng's own pages) and limited to the
/_auth path, so it never goes along with any other request."""
import jwt
from fastapi import APIRouter, Cookie, Depends, HTTPException, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..models import User
from ..schemas import TokenOut, UserOut
from ..security import bearer, create_token, session_lifetime

router = APIRouter(prefix="/auth/session", tags=["auth"])

COOKIE = "startng_session"
COOKIE_PATH = "/_auth"  # the website's address for these routes (nginx.conf), the only place the cookie is sent


def _sign_in(token: str | None, db: Session) -> tuple[User, bool]:
    """The user a sign-in belongs to, and whether they chose to stay signed in. 401 for anything that isn't a usable sign-in."""
    unauthorized = HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in")
    if not token:
        raise unauthorized
    try:
        claims = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
        if claims.get("typ"):  # a live-room ticket or a game session, not a sign-in
            raise unauthorized
        user = db.get(User, int(claims["sub"]))
    except (jwt.PyJWTError, KeyError, ValueError):
        raise unauthorized
    if user is None or user.blocked_at is not None:
        raise unauthorized
    return user, bool(claims.get("rem"))


def _set(response: Response, user: User, remember: bool) -> str:
    """A fresh sign-in, saved in the cookie for as long as it lasts. Returns it."""
    token = create_token(user.id, remember)
    response.set_cookie(COOKIE, token, max_age=int(session_lifetime(remember).total_seconds()), path=COOKIE_PATH,
                        secure=True, httponly=True, samesite="strict")
    return token


def _clear(response: Response) -> None:
    response.delete_cookie(COOKIE, path=COOKIE_PATH, secure=True, httponly=True, samesite="strict")


@router.post("", status_code=status.HTTP_204_NO_CONTENT)
def save(response: Response, creds: HTTPAuthorizationCredentials | None = Depends(bearer), db: Session = Depends(get_db)):
    """Back up the sign-in the website holds (sent as Bearer) in the cookie."""
    user, remember = _sign_in(creds.credentials if creds else None, db)
    _set(response, user, remember)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.post("/restore", response_model=TokenOut)
def restore(response: Response, startng_session: str | None = Cookie(default=None), db: Session = Depends(get_db)):
    """The website lost its saved sign-in: a fresh one from the cookie. When the cookie is no good, it's cleared."""
    try:
        user, remember = _sign_in(startng_session, db)
    except HTTPException:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in", headers=_clearing_headers() if startng_session else None)
    return TokenOut(access_token=_set(response, user, remember), user=UserOut.model_validate(user))


def _clearing_headers() -> dict[str, str]:
    """A raised error answers with its own headers, not the response's: the Set-Cookie that clears the cookie, for that answer."""
    r = Response()
    _clear(r)
    return {"set-cookie": r.headers["set-cookie"]}


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
def forget(response: Response):
    """Signing out: the cookie goes too, so the sign-in can't come back from it."""
    _clear(response)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response
