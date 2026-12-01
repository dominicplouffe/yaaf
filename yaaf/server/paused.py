"""A paused project still answers its chairman.

Nothing runs while a project is paused, the CEO included, so a question asked
in the boardroom used to sit there with no reply at all. On 1 December 2026 a
chairman asked "why did you pause?" of a project the job budget had stopped,
and nothing answered: the one party who knew why was the one thing a pause
turns off.

The platform knows why — it wrote `status_reason` when it paused — and it
knows what would start the project again. So it says both, once per pause, in
his thread. His message is kept; the CEO reads it first when the project runs.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from yaaf.core import ids
from yaaf.core.models import AuditLog, Message, Project, ProjectStatus, Run, utcnow

#: How a reply of this kind starts. It is also how one is recognised, so the
#: chairman is told once per pause rather than under every line he sends.
OPENING = "Nobody can answer yet: this project is paused, so its CEO is not running."


def answer_while_paused(session: Session, project: Project, message: Message) -> Message | None:
    """Reply to the chairman's `message` when `project` is paused, once per
    pause. Returns the reply, or None when the project is running or he has
    already been told since it last ran."""
    if project.status != ProjectStatus.PAUSED:
        return None
    last_run = session.execute(
        select(func.max(Run.created_at)).where(Run.project_id == project.id)
    ).scalar_one()
    told = select(func.count(Message.id)).where(
        Message.channel_id == message.channel_id,
        Message.sender_agent_id.is_(None), Message.sender_user_id.is_(None),
        Message.body.startswith(OPENING))
    if last_run is not None:
        told = told.where(Message.created_at > last_run)
    if session.execute(told).scalar_one():
        return None
    reply = Message(
        id=ids.new_id(ids.MESSAGE),
        project_id=project.id,
        channel_id=message.channel_id,
        thread_id=message.thread_id or message.id,
        body=f"{OPENING} {why(session, project)} Your message is kept: the CEO reads "
             "it first when the project runs again.",
        created_at=utcnow(),
    )
    session.add(reply)
    return reply


def _paused_by_hand(session: Session, project: Project) -> bool:
    """Whether a person paused it (the pause route audits `project.pause`)
    rather than the platform, judged by which came last: a pause by hand or a
    start."""
    def last(*actions: str):
        return session.execute(
            select(func.max(AuditLog.at)).where(AuditLog.project_id == project.id,
                                                AuditLog.action.in_(actions))
        ).scalar_one()

    paused = last("project.pause")
    started = last("project.start", "project.reopen")
    return paused is not None and (started is None or paused > started)


def why(session: Session, project: Project) -> str:
    """Why it is paused and what starts it again, in his words."""
    from yaaf.core.constitution import effective
    from yaaf.server import budget as budget_lib

    reason = (project.status_reason or "").strip().rstrip(".")
    if _paused_by_hand(session, project):
        said = ("It was paused from its page"
                + (f": {reason}." if reason and reason != "paused by chairman" else "."))
    else:
        said = f"It paused itself: {reason}." if reason else "It paused itself."
    wall = budget_lib.wall_reached(session, project, effective(session, project.id))
    if wall is not None:
        return f"{said} {wall.says()}"
    return f"{said} Start it again from the project page."
