"""An admin emails a game's developer about their game, from the admin page (the developer box in Reports).

The words are the admin's own. start.ng wraps them in its usual email (the look, the footer, the unsubscribe links)
and adds which game it's about, with a link to Your games. Sending counts as reaching out about an issue, like
"Record" does (DeveloperContact), so it adds to the contacts needed before a developer can be blocked."""
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ... import admin as adm
from ...admin import AdminUser, require
from ...config import settings
from ...db import get_db
from ...models import DeveloperContact, Game, GameReport
from ...routers.admin import _developer, _developer_out
from ...routers.pages import _title
from ...schemas import DeveloperOut
from . import service as email
from .service import FONT, INK, Note, button, esc

KIND = "developer_message"
router = APIRouter(prefix="/admin/developers", tags=["admin"])


class DeveloperEmailIn(BaseModel):
    subject: str = Field(min_length=3, max_length=120)
    message: str = Field(min_length=10, max_length=4000)
    game_name: str | None = Field(default=None, max_length=40)  # which of their games it's about
    report_id: int | None = None  # the report it answers, if any (one contact per report)


P = f"margin:0 0 16px;font:400 16px/1.6 {FONT};color:{INK}"  # like the tournament email's paragraphs


def _site(path: str) -> str:
    return settings.site_url.rstrip("/") + path


def _paragraphs(text: str) -> str:
    """The admin's words as HTML paragraphs: a blank line starts a new one, a single line break stays a line break."""
    blocks = [b.strip() for b in text.replace("\r\n", "\n").split("\n\n") if b.strip()]
    return "".join(f'<p style="{P}">{"<br>".join(esc(line) for line in b.split(chr(10)))}</p>' for b in blocks)


def _render(d: dict) -> Note:
    game = d.get("game")
    about_html = about_text = ""
    if game:
        title = _title(game)
        about_html = (f'<p style="{P};margin-top:22px"><b>About your game:</b> {esc(title)}</p>'
                      f"{button(_site('/?profile'), 'Open Your games')}")
        about_text = f"\n\nAbout your game: {title}\nYour games: {_site('/?profile')}"
    hello = f"Hi {d['name']}," if d.get("name") else "Hi,"
    return Note(
        subject=d["subject"],
        html=f'<p style="{P}">{esc(hello)}</p>{_paragraphs(d["message"])}{about_html}',
        text=f"{hello}\n\n{d['message'].strip()}{about_text}",
    )


email.register_kind(KIND, None, _render)


@router.post("/{user_id}/email", response_model=DeveloperOut, status_code=status.HTTP_201_CREATED)
def email_developer(user_id: int, body: DeveloperEmailIn, admin: AdminUser = Depends(require("developers.contact")),
                    db: Session = Depends(get_db)):
    """Email the developer (sent within a minute by the outbox) and record it as a contact."""
    user = _developer(db, user_id)
    if body.game_name is not None:
        game = db.get(Game, body.game_name)
        if game is None or game.owner_id != user.id:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "That game isn't one of this developer's")
    if body.report_id is not None:
        report = db.get(GameReport, body.report_id)
        if report is None or report.game.owner_id != user.id:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "That report isn't about this developer's games")
        if db.scalar(select(DeveloperContact.id).where(DeveloperContact.report_id == body.report_id)):
            raise HTTPException(status.HTTP_409_CONFLICT, "They've already been contacted about that report")
    name = (user.name or "").strip().split(" ")[0] or None
    data = {"subject": body.subject.strip(), "message": body.message.strip(), "game": body.game_name, "name": name}
    if not email.send_to_user(db, user, KIND, data):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "start.ng can't email this developer: they have no checked address, it bounced before, or "
                            "they're blocked. Reach them another way and use Record.")
    db.add(DeveloperContact(developer_id=user.id, game_name=body.game_name, report_id=body.report_id,
                            issue=f"Emailed: {body.subject.strip()}", admin_email=admin.email))
    adm.log(db, admin, "developer.email", user.email, game=body.game_name, report_id=body.report_id, subject=body.subject.strip())
    db.commit()
    return _developer_out(db, user)
