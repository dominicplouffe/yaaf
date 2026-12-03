"""Chairman/admin API: project lifecycle, org setup, approvals, amendments.

Everything here is authenticated with the admin token (full user auth is the
UI milestone). Chairman powers are deliberately narrow at runtime: speak in the
boardroom, decide approvals, extend a hypothesis once, amend the constitution
(recorded and disclosed), pause/stop things, unfreeze threads, spot-audit. The
chairman never edits tasks, posts to team rooms, or touches memory — that
discipline is the product.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import secrets as pysecrets
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from yaaf.core import credential_files, ids, model_policy, platform, prices, shape, web_search
from yaaf.core.constitution import (
    GROUP_THEMES,
    SPREAD_NEEDS_A_DATE,
    THEME_ORDER,
    ConstitutionDoc,
    create_initial,
    default_autonomy,
    default_briefing,
    default_factory_floors,
    default_factory_gates,
    default_job_month,
    default_tempo,
    effective,
    effective_version,
    job_budget_problem,
    propose_amendment,
    rule_label,
)
from yaaf.core.db import notify
from yaaf.core.models import (
    Agent,
    AgentKind,
    AgentStatus,
    Amendment,
    Approval,
    ApprovalKind,
    ApprovalStatus,
    Ask,
    AskStatus,
    AuditLog,
    AuditSample,
    AuditSampleStatus,
    Channel,
    ChannelKind,
    Commitment,
    CommitmentStatus,
    Crew,
    Cycle,
    DataSourceTool,
    Evidence,
    Flag,
    FlagStatus,
    Hypothesis,
    HypothesisStatus,
    McpClient,
    McpToken,
    Message,
    Notice,
    NoticeKind,
    Project,
    ProjectLlmCredential,
    ProjectMember,
    ProjectStatus,
    Requirement,
    RequirementEdge,
    RequirementStatus,
    Review,
    ReviewStatus,
    Role,
    RoleVersion,
    Run,
    RunQueue,
    RunStatus,
    Secret,
    Task,
    TaskStatus,
    Team,
    ToolPermission,
    User,
    VerificationStatus,
    utcnow,
)
from yaaf.core.naming import env_var_name, is_reserved
from yaaf.founder import doctrine
from yaaf.runtimes import catalog
from yaaf.runtimes import providers as runtime_providers
from yaaf.runtimes.catalog import DEFAULT_EFFORT, DEFAULT_MODEL, EFFORTS
from yaaf.runtimes.harnesses import canonical as canonical_harness
from yaaf.runtimes.harnesses import find as find_harness
from yaaf.runtimes.seats import choosable, class_role_refusal
from yaaf.runtimes.seats import refusal as seat_refusal
from yaaf.server import acting, authority, bar_reading, briefing, paused, policy, unread
from yaaf.server.api.agent import WAKE_CHANNEL
from yaaf.server.deps import db
from yaaf.server.identity import Person, person_auth, signed_in
from yaaf.server.mcp.auth import SCOPES as MCP_SCOPES

log = logging.getLogger("yaaf.admin")

router = APIRouter(dependencies=[Depends(signed_in)])


def _decider(project: Project) -> str:
    """Who is deciding: the person this request or tool call is bound to.

    It used to be `project.chairman_user_id` at every one of these sites, which
    was true while one credential named nobody and so could only mean "the
    chair". With co-chairs it names the wrong person, so it reads the actor.
    Falling back to the chair is the old behaviour kept for a door that forgot
    to bind anybody — said loudly, because that door is a bug, and its audit
    row is stamped unattributed besides, which the suite refuses.
    """
    user_id = acting.user_id()
    if user_id is None:
        log.error("a decision on %s was made with no person bound; recording the chair",
                  project.id)
        return project.chairman_user_id
    return user_id


def _audit(session: Session, project_id: str | None, action: str, entity: str,
           entity_id: str | None, detail: dict | None = None) -> None:
    session.add(
        AuditLog(
            id=ids.new_id(ids.AUDIT),
            project_id=project_id,
            actor=acting.stamp(),
            action=action,
            entity=entity,
            entity_id=entity_id,
            detail=detail or {},
        )
    )


# ── users & roles ───────────────────────────────────────────────────────────────


class UserIn(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    display_name: str = Field(min_length=1, max_length=120)
    is_admin: bool = False


class UserPatch(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    is_admin: bool | None = None
    active: bool | None = None


def _user_row(user: User) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "display_name": user.display_name,
        "is_admin": bool(user.is_admin),
        "active": user.deactivated_at is None,
        "has_password": bool(user.password_hash),
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "deactivated_at": user.deactivated_at.isoformat() if user.deactivated_at else None,
    }


def _setup_fields(link: str) -> dict:
    from yaaf.server import identity

    # The path as well as the URL: the dashboard completes it with the origin it
    # is actually being read on, which the server cannot always know.
    return {"setup_url": identity.setup_url(link), "setup_path": identity.setup_path(link),
            "setup_expires_in_hours": int(identity.SETUP_TTL.total_seconds() // 3600)}


@router.get("/users", dependencies=[authority.INSTANCE_ADMIN])
def list_users(session: Session = Depends(db)) -> list[dict]:
    """Everyone, and for anyone who has not chosen a password yet, the newest
    link they were given and whether it still works: the link is the whole
    invitation, so "invited" and "their link ran out" are different next steps."""
    from yaaf.core.models import UserSetupLink

    links: dict[str, UserSetupLink] = {}
    for link in session.scalars(select(UserSetupLink).where(
            UserSetupLink.used_at.is_(None), UserSetupLink.revoked_at.is_(None))
            .order_by(UserSetupLink.created_at)):
        links[link.user_id] = link
    now = utcnow()
    rows = []
    for user in session.execute(select(User).order_by(User.created_at)).scalars():
        row = _user_row(user)
        link = links.get(user.id) if not user.password_hash else None
        expires = link.expires_at if link is not None else None
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        row["invite"] = ({"expires_at": expires.isoformat(), "expired": expires < now}
                         if expires is not None else None)
        rows.append(row)
    return rows


@router.post("/users", dependencies=[authority.INSTANCE_ADMIN])
def create_user(body: UserIn, session: Session = Depends(db),
                person: Person = Depends(person_auth)) -> dict:
    """Invite somebody: an account with no password, and the one-time link
    that lets them choose one. The link is the whole of the invitation — this
    box sends no mail — so it is shown here, once, to hand on."""
    from yaaf.server import identity

    email = identity.normalise_email(body.email)
    if "@" not in email:
        raise HTTPException(status_code=422, detail="that is not an email address")
    existing = identity.find_user(session, email)
    if existing:
        return {"id": existing.id, "existing": True, **_user_row(existing)}
    user = User(id=ids.new_id(ids.USER), email=email, display_name=body.display_name,
                is_admin=body.is_admin)
    session.add(user)
    session.flush()
    link = identity.issue_setup_link(session, user, "invite", person.id)
    _audit(session, None, "user.invite", "user", user.id,
           {"email": email, "is_admin": body.is_admin})
    return {"existing": False, **_user_row(user), **_setup_fields(link)}


@router.post("/users/{user_id}/setup-link", dependencies=[authority.INSTANCE_ADMIN])
def reissue_setup_link(user_id: str, session: Session = Depends(db),
                       person: Person = Depends(person_auth)) -> dict:
    """A fresh link for somebody who lost theirs or forgot their password. Any
    earlier unused link for them stops working."""
    from yaaf.server import identity

    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="no such user")
    if user.deactivated_at is not None:
        raise HTTPException(status_code=409,
                            detail="this account is deactivated; reactivate it first")
    purpose = "reset" if user.password_hash else "invite"
    link = identity.issue_setup_link(session, user, purpose, person.id)
    _audit(session, None, f"user.setup_link.{purpose}", "user", user.id, {"email": user.email})
    return {**_user_row(user), **_setup_fields(link), "purpose": purpose}


def _active_admins(session: Session) -> int:
    return int(session.execute(
        select(func.count(User.id)).where(User.is_admin.is_(True),
                                          User.deactivated_at.is_(None))
    ).scalar_one())


@router.patch("/users/{user_id}", dependencies=[authority.INSTANCE_ADMIN])
def update_user(user_id: str, body: UserPatch, session: Session = Depends(db)) -> dict:
    """Rename, promote, demote, deactivate, reactivate.

    Two refusals keep the box governable: it always
    has an active admin, and a live project always has a chairman who can sign
    in. A person who chairs something is handed off it first — the instance
    admin can transfer the chair — rather than leaving a project nobody may
    decide on.
    """
    from yaaf.server import identity

    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="no such user")
    leaving_admin = user.is_admin and user.deactivated_at is None and (
        body.is_admin is False or body.active is False)
    if leaving_admin and _active_admins(session) <= 1:
        raise HTTPException(
            status_code=409,
            detail="this is the box's last active admin; promote somebody else first")
    if body.active is False and user.deactivated_at is None:
        chaired = session.execute(
            select(Project.slug).where(Project.chairman_user_id == user.id,
                                       Project.status.not_in([ProjectStatus.STOPPED,
                                                              ProjectStatus.COMPLETED]))
        ).scalars().all()
        if chaired:
            raise HTTPException(
                status_code=409,
                detail=f"{user.email} chairs {', '.join(chaired)}; hand the chair on "
                       "first, so every live project still has somebody who may decide")
        user.deactivated_at = utcnow()
        identity.revoke_everything(session, user)
        _audit(session, None, "user.deactivate", "user", user.id, {"email": user.email})
    elif body.active is True and user.deactivated_at is not None:
        user.deactivated_at = None
        _audit(session, None, "user.reactivate", "user", user.id, {"email": user.email})
    if body.is_admin is not None and body.is_admin != bool(user.is_admin):
        user.is_admin = body.is_admin
        _audit(session, None, "user.promote" if body.is_admin else "user.demote", "user",
               user.id, {"email": user.email})
    if body.display_name is not None and body.display_name != user.display_name:
        user.display_name = body.display_name
        _audit(session, None, "user.rename", "user", user.id, {"name": body.display_name})
    return _user_row(user)


# ── who is on a project ─────────────────────────────────────────────────────────


class MemberIn(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    role: Literal["co_chair", "observer"]


class MemberPatch(BaseModel):
    role: Literal["co_chair", "observer"]


class ChairIn(BaseModel):
    email: str = Field(min_length=3, max_length=255)


def _member_rows(session: Session, project: Project) -> list[dict]:
    """The chairman first, then co-chairs, then observers — the order of who
    may do the most, which is the order a reader asks about."""
    order = {authority.CHAIRMAN: 0, authority.CO_CHAIR: 1, authority.OBSERVER: 2}
    rows = []
    for user in session.execute(
        select(User).join(ProjectMember, User.id == ProjectMember.user_id)
        .where(ProjectMember.project_id == project.id).order_by(ProjectMember.id)
    ).scalars():
        role = authority.role_of(session, user.id, project)
        if role is None:
            continue
        rows.append({"user_id": user.id, "email": user.email,
                     "display_name": user.display_name, "role": role,
                     "active": user.deactivated_at is None})
    return sorted(rows, key=lambda r: order[r["role"]])


@router.get("/projects/{project_id}/members", dependencies=[authority.READ])
def list_members(project_id: str, session: Session = Depends(db)) -> list[dict]:
    return _member_rows(session, _get_project(session, project_id))


@router.post("/projects/{project_id}/members", dependencies=[authority.CHAIR])
def add_member(project_id: str, body: MemberIn, session: Session = Depends(db)) -> dict:
    """Put somebody who already has an account on this project.

    The chairman's alone: co-chairs decide as peers, but only the chairman
    decides who decides. Accounts themselves are an instance
    admin's to create, because a box's people share its credentials and budget.
    """
    from yaaf.server.identity import find_user

    project = _get_project(session, project_id)
    user = find_user(session, body.email)
    if user is None:
        raise HTTPException(
            status_code=404,
            detail="nobody with that email has an account here; ask an instance admin "
                   "to invite them, then add them")
    if user.deactivated_at is not None:
        raise HTTPException(status_code=409, detail=f"{user.email}'s account is deactivated")
    current = authority.role_of(session, user.id, project)
    if current is not None:
        raise HTTPException(status_code=409,
                            detail=f"{user.email} is already this project's "
                                   f"{current.replace('_', '-')}")
    stale = session.execute(select(ProjectMember).where(
        ProjectMember.project_id == project.id, ProjectMember.user_id == user.id)
    ).scalar_one_or_none()
    if stale is not None:
        stale.role = body.role
    else:
        session.add(ProjectMember(project_id=project.id, user_id=user.id, role=body.role))
    _audit(session, project.id, "project.member_add", "user", user.id,
           {"email": user.email, "role": body.role})
    session.flush()
    return {"members": _member_rows(session, project)}


def _member_or_404(session: Session, project: Project, user_id: str) -> ProjectMember:
    row = session.execute(select(ProjectMember).where(
        ProjectMember.project_id == project.id, ProjectMember.user_id == user_id)
    ).scalar_one_or_none()
    if row is None or authority.role_of(session, user_id, project) is None:
        raise HTTPException(status_code=404, detail="not a member of this project")
    if user_id == project.chairman_user_id:
        raise HTTPException(
            status_code=409,
            detail="this is the chairman; hand the chair to somebody else first")
    return row


@router.patch("/projects/{project_id}/members/{user_id}", dependencies=[authority.CHAIR])
def change_member(project_id: str, user_id: str, body: MemberPatch,
                  session: Session = Depends(db)) -> dict:
    project = _get_project(session, project_id)
    row = _member_or_404(session, project, user_id)
    if row.role != body.role:
        _audit(session, project.id, "project.member_role", "user", user_id,
               {"from": row.role, "to": body.role})
        row.role = body.role
    return {"members": _member_rows(session, project)}


@router.delete("/projects/{project_id}/members/{user_id}", dependencies=[authority.CHAIR])
def remove_member(project_id: str, user_id: str, session: Session = Depends(db)) -> dict:
    """Off the project, on their next click: authority is read from this table
    on every request, so there is nothing of theirs left to revoke."""
    project = _get_project(session, project_id)
    row = _member_or_404(session, project, user_id)
    _audit(session, project.id, "project.member_remove", "user", user_id, {"role": row.role})
    session.delete(row)
    session.flush()
    return {"members": _member_rows(session, project)}


@router.post("/projects/{project_id}/chairman", dependencies=[authority.IN_HANDLER])
def hand_on_the_chair(project_id: str, body: ChairIn, session: Session = Depends(db),
                      person: Person = Depends(person_auth)) -> dict:
    """Make somebody else this project's chairman. The outgoing one stays on as
    a co-chair — a change of who is accountable, not a removal.

    The chairman may, and so may an instance admin: the break-glass for a
    chairman who has left, so that no project is ever left with nobody who
    may decide who decides. That second door is recorded as such.
    """
    from yaaf.server.identity import find_user

    project = authority.require(session, person, project_id, authority.Level.READ)
    chairs_it = authority.person_level(session, person, project) == authority.Level.CHAIR
    if not (chairs_it or person.is_admin):
        authority.require(session, person, project, authority.Level.CHAIR)
    user = find_user(session, body.email)
    if user is None or user.deactivated_at is not None:
        raise HTTPException(status_code=404,
                            detail="nobody with that email has an active account here")
    if user.id == project.chairman_user_id:
        raise HTTPException(status_code=409, detail=f"{user.email} already chairs it")
    previous = project.chairman_user_id
    authority.set_chairman(session, project, user.id)
    _audit(session, project.id, "project.chair_handed_on", "user", user.id,
           {"from": previous, "to": user.id, "email": user.email,
            "break_glass": not chairs_it})
    session.flush()
    return {"chairman": {"id": user.id, "email": user.email,
                         "display_name": user.display_name},
            "members": _member_rows(session, project)}


# The six aisles a role can be filed under. Discipline, not domain: a
# Compliance Reviewer is a challenge role that happens to know markets, and
# a single tree would file it in one place and send the chairman hunting in
# the other. Domain lives in `domains` instead, as a filter.
ROLE_CATEGORIES = (
    "leadership",   # decides what happens next
    "research",     # finds out what's true
    "build",        # makes it work
    "content",      # makes it worth reading, using, learning
    "challenge",    # tries to prove it wrong before the world does
    "growth",       # finds buyers, and keeps them
)
ROLE_DOMAINS = ("general", "markets", "data", "games", "education")

#: How hard the model thinks, in yaaf's words whatever the vendor
#: (yaaf.runtimes.catalog.EFFORTS). A closed set, so a typo is worth a 422
#: here rather than a container that starts, spends the claim, and dies inside
#: the sandbox where the chairman sees only "the run failed".
_EFFORT_PATTERN = f"^({'|'.join(EFFORTS)})$"


class RoleIn(BaseModel):
    slug: str = Field(pattern="^[a-z0-9-]{2,64}$")
    name: str
    is_ceo_role: bool = False
    # Absent is legal: a role written before the taxonomy, or by a chairman
    # who did not care, is "uncategorised" and still appears in every picker.
    category: str | None = None
    domains: list[str] = Field(default_factory=list)
    description: str
    system_prompt: str
    model: str = DEFAULT_MODEL
    effort: str = Field(default=DEFAULT_EFFORT, pattern=_EFFORT_PATTERN)
    # What drives the model (yaaf.runtimes.harnesses); absent is the provider's
    # default, which is what every role written before there was a choice says.
    harness: str | None = None
    tool_permissions: dict = Field(default_factory=dict)
    secret_scopes: list[str] = Field(default_factory=list)


@router.post("/roles", dependencies=[authority.INSTANCE_ADMIN])
def create_role(body: RoleIn, session: Session = Depends(db)) -> dict:
    # Roles never own MCP servers. A server line frozen into a role template
    # follows every project that pins the role — the ghost that broke a live
    # project which had never heard of the source it "declared". Data sources
    # are project-owned and assigned to roles (Settings → Data sources).
    if body.slug in ("deploy", "preview"):
        # The secret scope a Code Factory deploys production with. A role of
        # that name would put the production credentials in a seat's sandbox.
        raise HTTPException(status_code=422,
                            detail=f"'{body.slug}' is reserved: it is the scope Code Factory "
                                   "deploy credentials are granted to, and no seat holds it")
    if "mcp_servers" in body.tool_permissions:
        raise HTTPException(
            status_code=422,
            detail="roles do not own MCP servers — add a Data Source on the "
                   "project (Settings → Data sources) and assign it to this role",
        )
    if body.category is not None and body.category not in ROLE_CATEGORIES:
        raise HTTPException(
            status_code=422,
            detail=f"category must be one of {', '.join(ROLE_CATEGORIES)} — "
                   f"or absent, which files the role under Uncategorised",
        )
    unknown_domains = sorted(set(body.domains) - set(ROLE_DOMAINS))
    if unknown_domains:
        raise HTTPException(
            status_code=422,
            detail=f"unknown domain {', '.join(unknown_domains)} — "
                   f"pick from {', '.join(ROLE_DOMAINS)}",
        )
    # A role whose grants its harness cannot honour, or whose model it cannot
    # serve, is refused here — at the version, before any project pins it. A
    # role naming a class is bound to no model yet: only what holds wherever
    # it lands is checked here, and the rest at every seat door.
    bad_ref = catalog.valid_ref(body.model)
    if bad_ref:
        raise HTTPException(status_code=422, detail=f"role '{body.slug}': {bad_ref}")
    body.harness = canonical_harness(body.harness)
    if catalog.is_class(body.model):
        problem = class_role_refusal(body.harness, body.tool_permissions, body.effort,
                                     converses=body.is_ceo_role)
    else:
        problem = seat_refusal(body.harness, body.model, body.tool_permissions,
                               priced=prices.covered(session, body.model), effort=body.effort,
                               converses=body.is_ceo_role,
                               platform_search=web_search.configured(session))
    if problem:
        raise HTTPException(status_code=422, detail=f"role '{body.slug}': {problem}")
    role = session.execute(select(Role).where(Role.slug == body.slug)).scalar_one_or_none()
    if role is None:
        role = Role(
            id=ids.new_id(ids.ROLE), slug=body.slug, name=body.name,
            is_ceo_role=body.is_ceo_role,
            category=body.category, domains=body.domains,
        )
        session.add(role)
        session.flush()
        version = 1
    else:
        # A re-seed is how an edited taxonomy reaches a running install, so
        # identity fields follow the file rather than sticking at v1's values.
        role.name = body.name
        role.category = body.category
        role.domains = body.domains
        latest = session.execute(
            select(RoleVersion)
            .where(RoleVersion.role_id == role.id)
            .order_by(RoleVersion.version.desc())
            .limit(1)
        ).scalar_one_or_none()
        version = (latest.version if latest else 0) + 1
    row = RoleVersion(
        id=ids.new_id(ids.ROLE_VERSION),
        role_id=role.id,
        version=version,
        description=body.description,
        system_prompt=body.system_prompt,
        model=body.model,
        effort=body.effort,
        harness=body.harness,
        tool_permissions=body.tool_permissions,
        secret_scopes=body.secret_scopes,
    )
    session.add(row)
    return {"role_id": role.id, "role_version_id": row.id, "version": version}


class AdoptClassIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: The class the library's file now names: @frontier, @balanced or @fast.
    model: str


@router.post("/roles/{slug}/adopt-class", dependencies=[authority.INSTANCE_ADMIN])
def adopt_class(slug: str, body: AdoptClassIn, session: Session = Depends(db)) -> dict:
    """Move a library role onto the model class its shipped file now names —
    the step an update runs for roles an install already has, which a re-seed
    leaves alone so as not to overwrite an administrator's edits.

    A new version identical to the newest but for its model, and only where
    the newest still names the Claude model that class resolves to on
    Anthropic — the model the file named before. A role an administrator moved
    to another model is theirs, and is left as it is (409). Teams stay pinned;
    on a project paying Anthropic nothing is even offered (yaaf.core.
    role_versions), because nothing a team runs would change."""
    from yaaf.core import role_versions

    provider, cls = catalog.parse(body.model)
    if cls not in catalog.CLASSES or provider is not None:
        raise HTTPException(status_code=422, detail=(
            f"'{body.model}' is not one of {', '.join(catalog.class_ref(c) for c in catalog.CLASSES)}"))
    role = session.scalar(select(Role).where(Role.slug == slug))
    latest = role_versions.newest(session, role.id) if role else None
    if role is None or latest is None:
        raise HTTPException(status_code=404, detail="unknown role")
    if latest.model == body.model:
        return {"slug": slug, "changed": False, "version": latest.version}
    was = catalog.lineup_of(runtime_providers.DEFAULT_PROVIDER, {}).get(cls)
    if latest.model != was:
        raise HTTPException(status_code=409, detail=(
            f"'{slug}' names {latest.model}, not {was} — it was moved by hand, so it is left "
            "as it is"))
    row = RoleVersion(
        id=ids.new_id(ids.ROLE_VERSION), role_id=role.id, version=latest.version + 1,
        description=latest.description, system_prompt=latest.system_prompt,
        model=body.model, effort=latest.effort, harness=latest.harness,
        tool_permissions=latest.tool_permissions, secret_scopes=latest.secret_scopes)
    session.add(row)
    _audit(session, None, "role.adopt_class", "role", role.id,
           {"from": latest.model, "to": body.model, "version": row.version})
    return {"slug": slug, "changed": True, "version": row.version}


@router.get("/roles/{slug}", dependencies=[authority.SIGNED_IN])
def get_role(slug: str, session: Session = Depends(db)) -> dict:
    role = session.execute(select(Role).where(Role.slug == slug)).scalar_one_or_none()
    if role is None:
        raise HTTPException(status_code=404, detail="unknown role")
    latest = session.execute(
        select(RoleVersion)
        .where(RoleVersion.role_id == role.id)
        .order_by(RoleVersion.version.desc())
        .limit(1)
    ).scalar_one()
    return {
        "slug": role.slug,
        "name": role.name,
        "is_ceo_role": role.is_ceo_role,
        "category": role.category,
        "domains": role.domains or [],
        "version": latest.version,
        "description": latest.description,
        "system_prompt": latest.system_prompt,
        "model": latest.model,
        "effort": latest.effort,
        "harness": latest.harness,
        "tool_permissions": latest.tool_permissions,
        "secret_scopes": latest.secret_scopes,
    }


class RoleTaxonomyIn(BaseModel):
    """The identity fields only — deliberately not the prompt."""
    name: str | None = None
    category: str | None = None
    domains: list[str] | None = None


@router.patch("/roles/{slug}", dependencies=[authority.INSTANCE_ADMIN])
def update_role_taxonomy(
    slug: str, body: RoleTaxonomyIn, session: Session = Depends(db)
) -> dict:
    """Refile a role without stamping a new version.

    An install seeded before the taxonomy landed has all thirty roles and a
    category on none of them, and POSTing the files again to fix that would
    stamp thirty new versions — putting every running team behind its role and
    lighting up the drift warning for a change that touches no prompt. These
    fields live on `roles` precisely so they can move on their own, and this
    is the endpoint that moves them. What an agent runs is untouched.
    """
    role = session.execute(select(Role).where(Role.slug == slug)).scalar_one_or_none()
    if role is None:
        raise HTTPException(status_code=404, detail="unknown role")
    if body.category is not None and body.category not in ROLE_CATEGORIES:
        raise HTTPException(
            status_code=422,
            detail=f"category must be one of {', '.join(ROLE_CATEGORIES)}")
    if body.domains is not None:
        unknown = sorted(set(body.domains) - set(ROLE_DOMAINS))
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"unknown domain {', '.join(unknown)} — "
                       f"pick from {', '.join(ROLE_DOMAINS)}")
        role.domains = body.domains
    if body.name is not None:
        role.name = body.name
    if body.category is not None:
        role.category = body.category
    return {
        "slug": role.slug,
        "name": role.name,
        "category": role.category,
        "domains": role.domains or [],
    }


@router.get("/roles", dependencies=[authority.SIGNED_IN])
def list_roles(session: Session = Depends(db)) -> list[dict]:
    out = []
    for role in session.execute(select(Role)).scalars():
        versions = list(
            session.execute(
                select(RoleVersion)
                .where(RoleVersion.role_id == role.id)
                .order_by(RoleVersion.version.desc())
            ).scalars()
        )
        latest = versions[0] if versions else None
        # Blast radius: every team pinned to any version of this role. Editing
        # a role is only scary when you can't see who runs it.
        from yaaf.core import role_versions

        usage = [
            {
                "project_name": project.name,
                "team_name": team_name,
                "pinned_version": pinned.version,
                # Behind only where adopting would change what the team runs.
                "behind": role_versions.offered(session, project, pinned, team_id).version
                > pinned.version,
            }
            for team_name, team_id, project, pinned in session.execute(
                select(Team.name, Team.id, Project, RoleVersion)
                .join(RoleVersion, RoleVersion.id == Team.role_version_id)
                .join(Project, Project.id == Team.project_id)
                .where(RoleVersion.role_id == role.id)
                .order_by(Project.name, Team.name)
            )
        ]
        out.append(
            {
                "id": role.id,
                "slug": role.slug,
                "name": role.name,
                "is_ceo_role": role.is_ceo_role,
                "category": role.category,
                "domains": role.domains or [],
                "latest_version": latest.version if latest else 0,
                "model": latest.model if latest else None,
                "effort": latest.effort if latest else None,
                "harness": latest.harness if latest else None,
                "description": latest.description if latest else "",
                "tools": sorted(
                    k for k, v in (latest.tool_permissions or {}).items()
                    if v is True
                ) if latest else [],
                # What the role cannot work without. The picker shows this at
                # choosing time so a missing key stops being something the
                # chairman discovers from a run that already failed.
                "secret_scopes": (latest.secret_scopes or []) if latest else [],
                "usage": usage,
            }
        )
    return out


# ── crews ───────────────────────────────────────────────────────────────────────


class CrewTeamIn(BaseModel):
    name: str
    role_slug: str
    employees: list[str] = Field(default_factory=list)
    lead: str | None = None
    schedules: dict[str, str] = Field(default_factory=dict)


class CrewIn(BaseModel):
    slug: str = Field(pattern="^[a-z0-9-]{2,64}$")
    name: str
    outcome: str
    ceo_role_slug: str = "ceo"
    domains: list[str] = Field(default_factory=list)
    source: str | None = None
    teams: list[CrewTeamIn] = Field(default_factory=list)


@router.post("/crews", dependencies=[authority.INSTANCE_ADMIN])
def create_crew(body: CrewIn, session: Session = Depends(db)) -> dict:
    """Upsert a crew by slug. Unlike a role there are no versions: a crew is
    read once, at hiring time, and copied into the project's own teams — so
    editing one can never reach a project that already started."""
    unknown_domains = sorted(set(body.domains) - set(ROLE_DOMAINS))
    if unknown_domains:
        raise HTTPException(
            status_code=422,
            detail=f"unknown domain {', '.join(unknown_domains)} — "
                   f"pick from {', '.join(ROLE_DOMAINS)}")
    crew = session.execute(
        select(Crew).where(Crew.slug == body.slug)).scalar_one_or_none()
    if crew is None:
        crew = Crew(id=ids.new_id(ids.CREW), slug=body.slug)
        session.add(crew)
    crew.name = body.name
    crew.outcome = body.outcome
    crew.ceo_role_slug = body.ceo_role_slug
    crew.domains = body.domains
    crew.source = body.source
    crew.teams = [t.model_dump() for t in body.teams]
    session.flush()
    return {"crew_id": crew.id, "slug": crew.slug}


@router.get("/crews", dependencies=[authority.SIGNED_IN])
def list_crews(session: Session = Depends(db)) -> list[dict]:
    """Every crew, with the roles it hires resolved against this install's
    library. A crew naming a role the library lacks is still returned, marked
    — the same courtesy a setup file gets, so the ask stays visible by name
    instead of the crew silently vanishing from the picker."""
    library = {
        role.slug: role
        for role in session.execute(select(Role)).scalars()
    }
    out = []
    # Not alphabetical: eleven of these are the examples, and their numbers
    # order them "in the order worth doing them" — which puts the one-team
    # starter first and the four-team desks last. Alphabetical put every crew
    # whose name begins with "A" in front of the ones a new chairman wants.
    crews = sorted(
        session.execute(select(Crew)).scalars(),
        key=lambda c: (0, c.source or "") if (c.source or "").startswith("examples/")
        else (1, c.name),
    )
    for crew in crews:
        teams = list(crew.teams or [])
        missing = sorted({
            slug for slug in
            [t.get("role_slug") for t in teams] + [crew.ceo_role_slug]
            if slug and slug not in library
        })
        out.append({
            "slug": crew.slug,
            "name": crew.name,
            "outcome": crew.outcome,
            "ceo_role_slug": crew.ceo_role_slug,
            "domains": crew.domains or [],
            "source": crew.source,
            "teams": [
                {
                    **team,
                    "role_name": (
                        library[team["role_slug"]].name
                        if team.get("role_slug") in library else None
                    ),
                }
                for team in teams
            ],
            "missing_role_slugs": missing,
        })
    return out


# ── project creation ────────────────────────────────────────────────────────────


# A per-agent daily wake, "HH:MM" in the constitution's timezone — the same
# shape AgentSchedule accepts after creation.
_DAILY_AT_PATTERN = "^([01]?\\d|2[0-3]):[0-5]\\d$"


class TeamSpec(BaseModel):
    role_slug: str
    name: str
    # Agent display names. Empty is only legal in solo mode (the CEO is the
    # team); create_project/add_team enforce that below.
    employees: list[str] = Field(default_factory=list)
    lead: str | None = None  # employee name; defaults to first when >1
    # Per-employee settings keyed by employee name, so a setup file rebuilds
    # the people it describes and not just their names: "HH:MM" daily wakes
    # and per-agent model overrides. A key naming nobody on the team is
    # refused rather than dropped — a wake schedule that silently fails to
    # attach is missed at 09:00 every day, with no error anywhere.
    schedules: dict[str, str] = Field(default_factory=dict)
    model_overrides: dict[str, str] = Field(default_factory=dict)
    effort_overrides: dict[str, str] = Field(default_factory=dict)
    harness_overrides: dict[str, str] = Field(default_factory=dict)


class PromisedCredential(BaseModel):
    """Access the chairman said he would give, captured while founding
    (yaaf.server.credential_needs). The fields and the check are the
    Founder's suggestion for a service yaaf's catalog does not know; for one
    it does, the catalog's own fields replace them."""
    service: str = Field(min_length=1, max_length=120)
    label: str | None = Field(default=None, max_length=120)
    purpose: str = Field(default="", max_length=500)
    roles: list[str] = Field(default_factory=list)
    fields: list[dict] = Field(default_factory=list, max_length=12)
    check: dict | None = None


class ProjectCreate(BaseModel):
    billing_secret_id: str | None = None
    slug: str = Field(pattern="^[a-z0-9-]{2,64}$")
    name: str
    goal: str = Field(min_length=10)
    # Omitted, the chairman is whoever founds it. An instance admin may name
    # somebody else — setting a project up for a colleague is running the box —
    # and nobody else may: chairing is accepted, not assigned.
    chairman_email: str | None = None
    # Omitted, the mode is the credential's (api_key with no credential). Given
    # and contradicting the credential, refused — the same answer PATCH gives.
    billing_mode: str | None = Field(default=None, pattern="^(api_key|subscription)$")
    # Explore chases a goal with no fixed end; Deliver ships one thing and
    # finishes; Operate is a Deliver that starts again on a rhythm. Outside
    # Explore a task must serve a requirement, and the project starts owing a
    # plan. Code Factory builds software and then keeps it — a Deliver while it
    # is built, an Operate once it is in upkeep (`yaaf.core.shape`).
    mode: str = Field(default="explore", pattern=shape.MODE_PATTERN)
    # Code Factory only: start from nothing ("new", built first) or from a repo
    # that already exists ("repo", which starts in upkeep and needs github_repo).
    factory_start: str | None = Field(default=None, pattern="^(new|repo|repo_build)$")
    # A factory plugin's kind ("plugin:<key>"), one of its open modes, and the
    # fields its create_fields declares (yaaf/plugins/kinds.py). Omitted on a
    # built-in project, which is chosen by mode alone.
    kind: str | None = Field(default=None, max_length=64)
    kind_mode: str | None = Field(default=None, max_length=40)
    kind_fields: dict = Field(default_factory=dict)
    controlled_domains: list[str] = Field(default_factory=list)
    # The repo evidence webhooks attest against. Part of the design, so a
    # setup file carries it and a restore does not come back half-wired.
    github_repo: str | None = None
    # The project's work runs through email. It can be created without a
    # mailbox and cannot start until one is set up (Settings → Email).
    needs_mail: bool = False
    # Overrides onto the field defaults — except the Autonomy group, which a
    # spec that names none of its five rules gets filled in with the default
    # preset (`constitution.DEFAULT_AUTONOMY`) rather than left supervised.
    constitution: dict = Field(default_factory=dict)
    integrations: dict = Field(default_factory=dict)
    ceo_role_slug: str = "ceo"
    ceo_name: str = "CEO"
    ceo_daily_at: str | None = Field(default=None, pattern=_DAILY_AT_PATTERN)
    ceo_model_override: str | None = None
    ceo_effort_override: str | None = Field(default=None, pattern=_EFFORT_PATTERN)
    ceo_harness_override: str | None = None
    # What pays each provider the billing credential does not, by provider:
    # {"deepseek": "<credential id>"}. One per provider, whatever unit each
    # bills in — each run is counted in the project's own unit at its own
    # price (R4, yaaf.server.budget.counted); a seat on a provider with none
    # is refused (R5).
    credentials: dict[str, str] = Field(default_factory=dict)
    # The credential class seats move to while the billing one's provider is
    # failing (yaaf.core.breakers) — held to the fallback door's rules.
    fallback_secret_id: str | None = None
    # Code Factory only: the credential its repo seats code with
    # (yaaf.core.project_credentials.codes). A draft may be made without one;
    # it does not start without one.
    coding_secret_id: str | None = None
    # And whether its reviews go on that key too. Off, a repo seat's review of
    # a change runs on the billing credential like the rest of its talk.
    coding_reviews: bool = False
    teams: list[TeamSpec] = Field(default_factory=list)
    # How good the work has to be, as read from the goal: {stakes, proof,
    # quote, by} (yaaf.server.bar_reading). Optional — a spec file or an older
    # client sends none — but when sent it is held to the brief: the quote must
    # be the chairman's own words and the constitution must carry the stakes
    # it claims. Recorded at creation so the reason outlives the form.
    quality: dict | None = None
    # Solo mode (the M2 single-agent arm): the CEO is placed as the sole member
    # — hence derived lead — of the only team, so one brain plans AND executes
    # under byte-identical policy. Requires exactly one team with no employees.
    solo: bool = False
    # Explore's bounded window on open scope ("one sale in 60 days"), or a
    # Deliver TARGET. Deliver's promise is still the commitment, which only the
    # platform dates; this is the date somebody wants, held where it can be
    # compared to the arithmetic instead of hidden in the goal prose.
    deadline: datetime | None = None
    # Where that date came from. Required on Deliver, defaulted on Explore.
    # {"kind": "external", "url"/"note": ...} for a fact the world imposes;
    # {"kind": "chairman", "note": why} for a target he wants.
    deadline_source: dict | None = None
    # Access promised while founding: each becomes a named setup step until it
    # is given, tested, or he says the project does without it.
    credentials_promised: list[PromisedCredential] = Field(default_factory=list, max_length=12)


def _latest_role_version(session: Session, slug: str) -> RoleVersion:
    role = session.execute(select(Role).where(Role.slug == slug)).scalar_one_or_none()
    if role is None:
        raise HTTPException(status_code=422, detail=f"unknown role slug '{slug}'")
    return session.execute(
        select(RoleVersion)
        .where(RoleVersion.role_id == role.id)
        .order_by(RoleVersion.version.desc())
        .limit(1)
    ).scalar_one()


def _refuse_without_mailbox(project: Project) -> None:
    """A project whose work runs through email does not run without it: a
    start that succeeded would leave a CEO told to wait for mail on a project
    that can neither receive nor send any. 409, because the project is fine
    and its setup is not finished."""
    from yaaf.server.mail.settings import start_refusal

    refusal = start_refusal(project)
    if refusal:
        raise HTTPException(status_code=409, detail=refusal)


def _refuse_without_coding_key(session: Session, project: Project) -> None:
    """A Code Factory does not run without the key its repo seats code with.
    The alternative is the state the coding key exists to end: every seat on
    the billing credential, and the model that writes the code setting the
    price of every message. 409, as for the mailbox — the project is fine and
    its setup is not finished."""
    from yaaf.core import project_credentials

    refusal = project_credentials.coding_refusal(session, project)
    if refusal:
        raise HTTPException(status_code=409, detail=refusal)


def _project_agents(session: Session, project_id: str) -> list[Agent]:
    return list(session.execute(
        select(Agent).where(Agent.project_id == project_id,
                            Agent.status != AgentStatus.STOOD_DOWN)).scalars())


def refuse_unrunnable_seats(session: Session, project: Project, agents: list[Agent]) -> None:
    """Refuse, before anything commits, a seat that could not run: a harness
    that cannot serve its model, cannot take away a grant its role withholds,
    or cannot pay with the project's credential (yaaf.runtimes.seats.refusal)
    — or a seat on a provider the project holds no credential for at all (R5).

    One check behind every door a seat comes through — creation, a team added,
    a hire, a repin, a new credential, the start — so no door is the one that
    lets it by. The lease checks again, for a seat changed by a door nobody
    has built yet."""
    from yaaf.server.seat_checks import seat_problem

    problem = seat_problem(session, project, agents)
    if problem:
        raise HTTPException(status_code=422, detail=problem)


def attach_provider_credential(session: Session, project: Project, provider_name: str,
                               credential_id: str) -> ProjectLlmCredential:
    """Pay `provider_name` with this credential on this project. Refused for a
    credential of another provider, for the provider the billing credential
    already pays, and for a second credential on a provider (one provider, one
    credential). The unit the credential bills in is no door: each of its
    runs is counted in the project's own unit at that run's own price — an API
    key's real bill, or a subscription's tokens, or on a dollar budget its
    catalog price (R4, yaaf.server.budget.counted)."""
    from yaaf.core.llm_credentials import assigned_credential

    seller = runtime_providers.PROVIDERS.get(provider_name)
    if seller is None:
        raise HTTPException(status_code=422, detail=(
            f"unknown provider '{provider_name}' — one of: "
            f"{', '.join(runtime_providers.PROVIDERS)}"))
    secret = assigned_credential(session, credential_id)
    if (secret.provider or runtime_providers.DEFAULT_PROVIDER) != provider_name:
        raise HTTPException(status_code=422, detail=(
            f"'{secret.name}' pays {runtime_providers.provider(secret.provider).label}, "
            f"not {seller.label}"))
    if project.billing_secret_id:
        billing = session.get(Secret, project.billing_secret_id)
        if billing is not None and (billing.provider or runtime_providers.DEFAULT_PROVIDER) \
                == provider_name:
            raise HTTPException(status_code=422, detail=(
                f"this project already pays {seller.label} with its billing credential "
                f"'{billing.name}' — change that instead"))
    fallback = session.get(Secret, project.fallback_secret_id) \
        if project.fallback_secret_id else None
    if fallback is not None and fallback.id != secret.id and \
            (fallback.provider or runtime_providers.DEFAULT_PROVIDER) == provider_name:
        raise HTTPException(status_code=422, detail=(
            f"this project's fallback '{fallback.name}' is its {seller.label} credential — "
            "pay with that one, or change the fallback first: one provider, one credential"))
    row = session.scalar(select(ProjectLlmCredential).where(
        ProjectLlmCredential.project_id == project.id,
        ProjectLlmCredential.provider == provider_name))
    if row is None:
        row = ProjectLlmCredential(id=ids.new_id(ids.PROJECT_CREDENTIAL), project_id=project.id,
                                   provider=provider_name, secret_id=secret.id)
        session.add(row)
    else:
        row.secret_id = secret.id
    session.flush()
    return row


def _settle_provider_credentials(session: Session, project: Project) -> None:
    """After the billing credential moved: a row for the provider it now pays
    is shadowed by it, so it goes. Every row left keeps paying its provider,
    whatever unit it bills in: its runs are counted in the project's unit at
    their own price (R4, yaaf.server.budget.counted)."""
    billing = session.get(Secret, project.billing_secret_id) if project.billing_secret_id else None
    for row in session.scalars(select(ProjectLlmCredential).where(
            ProjectLlmCredential.project_id == project.id)).all():
        if billing is not None and row.provider == (billing.provider
                                                    or runtime_providers.DEFAULT_PROVIDER):
            session.delete(row)
    session.flush()


def provider_credentials_view(session: Session, project: Project) -> list[dict]:
    """What pays which provider on this project, for the screens: the billing
    credential first, then one per other provider. Never a value."""
    from yaaf.core import project_credentials
    from yaaf.core.llm_credentials import bills

    out = []
    for provider_name, secret in project_credentials.held(session, project).items():
        seller = runtime_providers.PROVIDERS.get(provider_name)
        out.append({"provider": provider_name,
                    "label": seller.label if seller else provider_name,
                    "credential_id": secret.id, "name": secret.name, "bills": bills(secret),
                    "billing": secret.id == project.billing_secret_id,
                    # Held only while a failover has moved seats onto it.
                    "fallback": secret.id == project.fallback_secret_id})
    return sorted(out, key=lambda c: (not c["billing"], c["label"]))


class ProviderCredentialIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential_id: str


@router.get("/projects/{project_id}/credentials", dependencies=[authority.READ])
def list_project_credentials(project_id: str, session: Session = Depends(db)) -> list:
    return provider_credentials_view(session, _get_project(session, project_id))


@router.put("/projects/{project_id}/credentials/{provider_name}", dependencies=[authority.STEER])
def set_project_credential(project_id: str, provider_name: str, body: ProviderCredentialIn,
                           session: Session = Depends(db)) -> list:
    project = _get_project(session, project_id)
    attach_provider_credential(session, project, provider_name, body.credential_id)
    refuse_unrunnable_seats(session, project, _project_agents(session, project.id))
    _audit(session, project.id, "billing.provider_credential", "project", project.id,
           {"provider": provider_name, "credential_id": body.credential_id})
    return provider_credentials_view(session, project)


@router.delete("/projects/{project_id}/credentials/{provider_name}", dependencies=[authority.STEER])
def remove_project_credential(project_id: str, provider_name: str,
                              session: Session = Depends(db)) -> list:
    """Stop paying a provider on this project. Refused while a seat runs on
    it (R5): the seat would be refused its next run, at whatever hour."""
    project = _get_project(session, project_id)
    row = session.scalar(select(ProjectLlmCredential).where(
        ProjectLlmCredential.project_id == project.id,
        ProjectLlmCredential.provider == provider_name))
    if row is None:
        raise HTTPException(status_code=404, detail=(
            f"this project holds no credential for {provider_name} besides its billing one"))
    session.delete(row)
    session.flush()
    refuse_unrunnable_seats(session, project, _project_agents(session, project.id))
    _audit(session, project.id, "billing.provider_credential_removed", "project", project.id,
           {"provider": provider_name})
    return provider_credentials_view(session, project)


class FallbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: The credential class seats move to while the billing credential's
    #: provider is failing; null removes it.
    credential_id: str | None = None


def _bare_class(seat) -> bool:
    """A seat failover moves: one on a class with no provider named. A pinned
    model, or `openai/@fast`, was put on its provider on purpose."""
    provider, cls = catalog.parse(seat.ref)
    return cls is not None and provider is None


@router.put("/projects/{project_id}/fallback-credential", dependencies=[authority.STEER])
def set_fallback_credential(project_id: str, body: FallbackIn,
                            session: Session = Depends(db)) -> dict:
    """Name the credential this project's class seats move to while its billing
    credential's provider is failing (yaaf.core.breakers). Refused unless every
    class seat could run there — resolved, paid, priced, able to do what its
    role grants — because a fallback found wanting during an outage is no
    fallback."""
    project = _get_project(session, project_id)
    if not body.credential_id:
        project.fallback_secret_id = None
        _audit(session, project.id, "billing.fallback_removed", "project", project.id, {})
        return fallback_view(session, project)
    apply_fallback(session, project, body.credential_id)
    return fallback_view(session, project)


def apply_fallback(session: Session, project: Project, credential_id: str) -> None:
    """Name `credential_id` the project's fallback, or refuse with why: the
    door's rules, shared with project creation and every importer."""
    from yaaf.core import project_credentials
    from yaaf.core.llm_credentials import assigned_credential
    from yaaf.runtimes.seats import seat_for
    from yaaf.server.contextpack import role_version_for
    from yaaf.server.seat_checks import seat_problem

    if not project.billing_secret_id:
        raise HTTPException(status_code=422, detail=(
            "attach a billing credential first — a fallback is what the class seats move "
            "to when it fails"))
    secret = assigned_credential(session, credential_id)
    billing = session.get(Secret, project.billing_secret_id)
    billing_provider = (billing.provider if billing else None) or runtime_providers.DEFAULT_PROVIDER
    provider_name = secret.provider or runtime_providers.DEFAULT_PROVIDER
    if provider_name == billing_provider:
        raise HTTPException(status_code=422, detail=(
            f"'{secret.name}' pays {runtime_providers.provider(provider_name).label}, the "
            "provider the billing credential already pays — a fallback on the same provider "
            "fails with it. Pick another provider's credential"))
    paying = project_credentials.held(session, project, fallback=False).get(provider_name)
    if paying is not None and paying.id != secret.id:
        raise HTTPException(status_code=422, detail=(
            f"this project already pays {runtime_providers.provider(provider_name).label} "
            f"with '{paying.name}' — name that one as the fallback, or stop paying with it "
            "first: one provider, one credential"))
    project.fallback_secret_id = secret.id
    session.flush()
    context = model_policy.context(session, project, provider=provider_name, fallback=True)
    # A coding seat stays on the coding key through an outage of the billing
    # provider, which is not its provider's outage.
    moving = [agent for agent in _project_agents(session, project.id)
              if _bare_class(seat_for(agent, role_version_for(session, agent)))
              and project_credentials.codes(session, project, agent) is None]
    problem = seat_problem(session, project, moving, context=context, fallback=True)
    if problem:
        raise HTTPException(status_code=422, detail=(
            f"'{secret.name}' cannot be this project's fallback: on "
            f"{runtime_providers.provider(provider_name).label}, {problem}"))
    _audit(session, project.id, "billing.fallback", "project", project.id,
           {"credential_id": secret.id, "provider": provider_name,
            "moves": [a.name for a in moving]})


def fallback_view(session: Session, project: Project) -> dict:
    """The fallback, whether it is in use right now, and what the billing
    credential's breaker says — for the project's Settings and its header."""
    from yaaf.core import breakers

    fallback = session.get(Secret, project.fallback_secret_id) \
        if project.fallback_secret_id else None
    active = model_policy.failover(session, project)
    return {"credential_id": fallback.id if fallback else None,
            "name": fallback.name if fallback else None,
            "provider": (fallback.provider or runtime_providers.DEFAULT_PROVIDER)
            if fallback else None,
            "active": active is not None,
            "breaker": breakers.state(session, project.billing_secret_id)}


class CodingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: The credential a Code Factory's repo seats code with; null removes it.
    credential_id: str | None = None


class CodingReviewsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: Whether a repo seat's reviews run on the coding key, not the billing one.
    on: bool


@router.put("/projects/{project_id}/coding-reviews", dependencies=[authority.STEER])
def set_coding_reviews(project_id: str, body: CodingReviewsIn,
                       session: Session = Depends(db)) -> dict:
    """Whether this Code Factory reviews with its coding key. Off by default:
    the coding key writes the code, and judging a change is talk the billing
    credential pays for. The chairman turns it on when he wants reviews read
    by the coding tool. Takes effect from the next run."""
    project = _get_project(session, project_id)
    if not shape.is_factory(project):
        raise HTTPException(status_code=422, detail=_NOT_A_FACTORY)
    if project.coding_reviews != body.on:
        project.coding_reviews = body.on
        session.flush()
        _audit(session, project.id, "billing.coding_reviews", "project", project.id,
               {"on": body.on})
    return coding_view(session, project)


@router.get("/projects/{project_id}/coding-credential", dependencies=[authority.READ])
def get_coding_credential(project_id: str, session: Session = Depends(db)) -> dict:
    return coding_view(session, _get_project(session, project_id))


@router.put("/projects/{project_id}/coding-credential", dependencies=[authority.STEER])
def set_coding_credential(project_id: str, body: CodingIn,
                          session: Session = Depends(db)) -> dict:
    """Name the credential this Code Factory's repo seats code with. Refused
    for any other kind of project, for a credential of a provider with no
    coding CLI, and unless every coding seat could run on it. Taking it away
    is refused while the factory runs: that is the start rule from the other
    side."""
    project = _get_project(session, project_id)
    if not body.credential_id:
        if not shape.is_factory(project):
            raise HTTPException(status_code=422, detail=_NOT_A_FACTORY)
        if project.status == ProjectStatus.RUNNING and project.coding_secret_id \
                and (project.integrations or {}).get("runtime") != "mock":
            raise HTTPException(status_code=409, detail=(
                "a running Code Factory keeps its coding key — name another to replace "
                "it, or pause the project first"))
        project.coding_secret_id = None
        session.flush()
        refuse_unrunnable_seats(session, project, _project_agents(session, project.id))
        _audit(session, project.id, "billing.coding_removed", "project", project.id, {})
        return coding_view(session, project)
    apply_coding(session, project, body.credential_id)
    return coding_view(session, project)


_NOT_A_FACTORY = ("only a Code Factory holds a coding key — every other kind of project "
                  "runs each seat on the credential that pays its provider")


def apply_coding(session: Session, project: Project, credential_id: str, *,
                 seats: bool = True) -> None:
    """Name `credential_id` the project's coding key, or refuse with why: the
    door's rules, shared with project creation and every importer. `seats`
    off leaves the seat check to a caller about to run it anyway."""
    from yaaf.core import project_credentials
    from yaaf.core.llm_credentials import assigned_credential

    if not shape.is_factory(project):
        raise HTTPException(status_code=422, detail=_NOT_A_FACTORY)
    secret = assigned_credential(session, credential_id)
    problem = project_credentials.coding_problem(secret)
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    project.coding_secret_id = secret.id
    session.flush()
    if seats:
        refuse_unrunnable_seats(session, project, _project_agents(session, project.id))
    _audit(session, project.id, "billing.coding", "project", project.id,
           {"credential_id": secret.id, "provider": secret.provider,
            "codes": [a.name for a in _project_agents(session, project.id)
                      if project_credentials.holds_repo(session, a)]})


def coding_view(session: Session, project: Project) -> dict:
    """A Code Factory's coding key, who codes with it, and whether the project
    may start as it stands — for the project's Settings. `applies` is false on
    every other kind of project, which has no such key to show."""
    from yaaf.core import project_credentials
    from yaaf.core.llm_credentials import bills

    secret = session.get(Secret, project.coding_secret_id) \
        if project.coding_secret_id and shape.is_factory(project) else None
    provider_name = (secret.provider or runtime_providers.DEFAULT_PROVIDER) if secret else None
    harness = project_credentials.coding_harness(provider_name) if provider_name else None
    found = find_harness(harness)
    return {"applies": shape.is_factory(project),
            "credential_id": secret.id if secret else None,
            "name": secret.name if secret else None,
            "provider": provider_name,
            "label": runtime_providers.provider(provider_name).label if secret else None,
            "bills": bills(secret) if secret else None,
            "harness": found.label if found else None,
            "seats": [a.name for a in _project_agents(session, project.id)
                      if project_credentials.holds_repo(session, a)],
            # What those seats do on it: their task work always, their reviews
            # only when this is on. The rest of what they do is billing's.
            "reviews": bool(project.coding_reviews),
            "refusal": project_credentials.coding_refusal(session, project)}


@router.get("/providers", dependencies=[authority.SIGNED_IN])
def list_providers() -> list[dict]:
    """Who sells the tokens, from the registry: everything the credential form
    needs to ask for a key (its kinds, where to get one, the address it
    carries), and what a drafter needs to choose (the wire, the lineup, whether
    it searches and states its costs)."""
    return [provider_view(p) for p in runtime_providers.PROVIDERS.values()]


def provider_view(p) -> dict:
    return {"name": p.name, "label": p.label, "protocol": p.protocol,
            "default_harness": p.default_harness(),
            "kinds": [{"mode": k.mode, "meter": k.meter, "bills": k.bills, "label": k.label,
                       "placeholder": k.placeholder, "help": k.help,
                       "multiline": k.multiline, "default_harness": k.default_harness}
                      for k in p.kinds],
            "credential_base_url": p.credential_base_url,
            "base_url_template": p.base_url_template, "console_url": p.console_url,
            "lineup": dict(p.lineup or {}), "search": p.search,
            "reports_cost": p.reports_cost, "plan_meter": p.plan_meter, "local": p.local}


@router.get("/models", dependencies=[authority.SIGNED_IN])
def list_models(session: Session = Depends(db)) -> dict:
    """Everything a model picker offers: the classes a role can name, each
    provider's lineup as this install resolves it, and every catalog model
    with whether this install can meter it — read by the role editor, the
    seat pickers, the New Project form and the Founder."""
    own = model_policy.lineups(session)
    return {
        "default_provider": model_policy.default_provider(session),
        "classes": [{"name": c, "ref": catalog.class_ref(c), "label": catalog.CLASS_LABELS[c],
                     "blurb": catalog.CLASS_BLURBS[c]} for c in reversed(catalog.CLASSES)],
        "lineups": {p: catalog.lineup_of(p, own) for p in runtime_providers.PROVIDERS},
        "models": [{"id": m.id, "provider": m.provider, "label": catalog.label(m.id),
                    "tier": m.tier, "efforts": list(m.efforts) if m.efforts else None,
                    "priced": prices.covered(session, m.id)}
                   for m in catalog.MODELS],
        "efforts": list(EFFORTS),
    }


@router.get("/harnesses", dependencies=[authority.SIGNED_IN])
def list_harnesses() -> list[dict]:
    """What a seat may run on — the picker's options, from the registry."""
    return [{"name": h.name, "label": h.label, "family": h.family,
             "providers": list(h.providers)} for h in choosable()]


def _check_team_people(spec: TeamSpec) -> None:
    """Per-employee settings name people who are actually on the team, and
    carry values the runtime understands.

    A setting that silently fails to attach is the failure this exists for: a
    wake schedule for a name nobody has is a standup missed at 09:00 every day
    with no error anywhere, and an effort the SDK does not know reaches the
    sandbox as an env var and kills the run there, where the chairman sees a
    dead container rather than his own typo. Shared by project creation and
    `add_team` so a team added later is checked exactly as one hired at
    birth.
    """
    for field_name, mapping in (("schedules", spec.schedules),
                                ("model_overrides", spec.model_overrides),
                                ("effort_overrides", spec.effort_overrides),
                                ("harness_overrides", spec.harness_overrides)):
        unknown = sorted(set(mapping) - set(spec.employees))
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"team '{spec.name}' has {field_name} for "
                       f"{', '.join(unknown)} — not among its employees",
            )
    bad_time = next((v for v in spec.schedules.values()
                     if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", v)), None)
    if bad_time is not None:
        raise HTTPException(
            status_code=422,
            detail=f"team '{spec.name}' schedule '{bad_time}' is not HH:MM",
        )
    bad_model = next((problem for problem in map(catalog.valid_ref,
                                                 spec.model_overrides.values()) if problem), None)
    if bad_model is not None:
        raise HTTPException(status_code=422, detail=f"team '{spec.name}': {bad_model}")
    # A harness's old name is still understood, and never stored again.
    spec.harness_overrides = {name: canonical_harness(h) or h
                              for name, h in spec.harness_overrides.items()}
    bad_effort = next((v for v in spec.effort_overrides.values()
                       if v not in EFFORTS), None)
    if bad_effort is not None:
        raise HTTPException(
            status_code=422,
            detail=f"team '{spec.name}' effort '{bad_effort}' is not one of "
                   f"{', '.join(EFFORTS)}",
        )

#: Whose work IS the deliverable, or is the check on it. `growth` is outreach
#: and support triage and `leadership` plans rather than writes, so neither is
#: lifted — the CEO is already the only Opus seat in most rosters and its
#: output is not what the chairman keeps.
CRAFT_CATEGORIES = ("content", "research", "build", "challenge")

#: Seats whose job is to read somebody else's work and disagree with it.
REVIEW_CATEGORY = "challenge"


def _refuse_without_review_seat(session: Session, slugs: set[str]) -> None:
    """Refuse unless one of these roles is a seat that reads somebody else's work.

    Category rather than slug on purpose — `editor`, `adversary`,
    `data-skeptic`, `plan-adversary` and a role this install wrote itself all
    answer, and a library that grows does not have to come back and edit a
    list.
    """
    if slugs and session.execute(
        select(Role.slug).where(Role.slug.in_(slugs), Role.category == REVIEW_CATEGORY)
    ).scalars().first():
        return
    available = session.execute(
        select(Role.slug).where(Role.category == REVIEW_CATEGORY).order_by(Role.slug)
    ).scalars().all()
    raise HTTPException(
        status_code=422,
        detail=(
            "deliverable_review is 'independent_read', but no team on this roster "
            "hires a reviewing seat — so the only reader of a deliverable would be "
            "the agent that wrote it. Add a team on one of: "
            f"{', '.join(available) or 'none installed — seed the role library first'}"
            "; or set deliverable_review to 'none' and say that is what you want."
        ),
    )


def _read_is_impossible(session: Session, project_id: str) -> bool:
    """Whether this project has nowhere to put a reader.

    Solo is the shape: the CEO *is* the team, one brain plans and executes, so
    there is no second pair of eyes to hire and a rule demanding one would make
    solo projects uncreatable rather than reviewed. Creation already exempted
    it; the three doors that reopen the rule afterwards did not, so a solo
    project created through the wizard — whose presets all set the read — had
    every later "Add a team" refused for lacking a seat it was exempt from
    hiring. The exemption has to hold at every door or it is not an exemption,
    it is a trap.

    It reads the roster rather than the stored topology, because the moment a
    solo project gains a second team it is not solo any more and the rule has
    somewhere to bind. The team being added counts: `add_team` asks this after
    its own team is on the roster, so adding the reader is how the rule is
    satisfied rather than the thing it refuses.
    """
    return session.execute(
        select(func.count(Team.id)).where(Team.project_id == project_id)
    ).scalar_one() <= 1 and session.execute(
        select(func.count(Agent.id)).where(Agent.project_id == project_id,
                                           Agent.kind != AgentKind.CEO)
    ).scalar_one() == 0


def _project_role_slugs(session: Session, project_id: str) -> set[str]:
    """The roles a project's teams are actually pinned to.

    Through the version rather than by name: a team keeps the role version it
    was hired on, and this has to describe the roster as it is rather than as
    the library has since become.
    """
    return set(session.execute(
        select(Role.slug)
        .join(RoleVersion, RoleVersion.role_id == Role.id)
        .join(Team, Team.role_version_id == RoleVersion.id)
        .where(Team.project_id == project_id)
    ).scalars().all())


#: Where a goal's opening clause ends. Mirrored by `nameFromGoal` in
#: web/src/pages/NewProject.tsx, which shows the same pick while you type.
_CLAUSE_END = re.compile(
    r"[,;:(]|\s[—–-]\s|\s(?:and|so|then|but|because|which|that|while)\s", re.IGNORECASE)
_TRAILING_FILLER = {"a", "an", "the", "of", "to", "for", "and", "or", "in", "on", "with",
                    "from", "by", "at", "as", "into", "about", "our", "my", "your", "its",
                    "their", "his", "her", "this"}


def name_from_goal(goal: str) -> str:
    """A project name picked from the opening of its goal.

    The form promised "picked for you" and then refused Create until the
    chairman typed one, and every other door would store a blank name and show
    an empty heading on every screen. A goal is required and always says what
    the project is for, so its first clause is the honest pick: "Book our
    February trip — I want a confirmation number" is "Book our February trip".
    """
    first = re.split(r"(?<=[.!?])\s|\n", goal.strip(), maxsplit=1)[0]
    words = _CLAUSE_END.split(first, maxsplit=1)[0].split()[:8]
    while words and words[-1].lower() in _TRAILING_FILLER:
        words.pop()
    name = " ".join(words).rstrip(".,;:!?—–- ")
    return name[:1].upper() + name[1:] if name else "New project"


def _check_review_seat(session: Session, doc: ConstitutionDoc, teams: list[TeamSpec],
                       *, solo: bool = False) -> None:
    """A project that asks for an independent read must hire someone who can
    give it one.

    This is the whole reason the rule is enforced HERE rather than in a prompt:
    the form, the Founder and `mcp__yaaf__create_project` all build a
    ProjectCreate and all land on this endpoint, so a check written once covers
    three front doors. The same sentence written into three prompts covers
    whichever one the author remembered.

    Two shapes are exempt, and the second one cost a green test to find.

    A spec with no teams at all is refused too. It used to be exempt on the
    reasoning that refusing there answers a question about staffing before
    anyone has staffed anything — but the rule then bound nothing, forever,
    because no later route re-checked it. A project asking for a read with an
    empty roster is asking for something it has not staffed.

    **Solo mode is exempt because an independent read is impossible in it.**
    The CEO *is* the team — one brain plans and executes — so there is no
    second reader to hire, and a rule demanding one would make solo projects
    uncreatable rather than reviewed. The setting is stored as the chairman
    wrote it and simply has nobody to bind; the form says so where he picks it.
    """
    if doc.deliverable_review != "independent_read" or solo:
        return
    _refuse_without_review_seat(session, {spec.role_slug for spec in teams})

#: What "this matters" buys a producing seat in effort. Only ever upward: a
#: role already at or above it keeps what it has. The model half is the
#: frontier class of the seat's own provider (`_craft_model`), ranked by the
#: catalog's tiers — weakest to strongest, where a model this install has never
#: heard of ranks 0, so it is lifted rather than left: an unknown string is not
#: evidence of strength.
CRAFT_EFFORT = "xhigh"
_EFFORT_RANK = {name: i for i, name in enumerate(EFFORTS)}


def _craft_model(session: Session, ref: str) -> str | None:
    """What a producing seat on `ref` is lifted to, within its own provider —
    or None to leave it. A class lifts to the frontier class of the same
    provider, so the seat still follows the project's provider; a pinned model
    lifts to its provider's frontier model, unless it already ranks at or
    above it (the library may have put it on something stronger)."""
    named, cls = catalog.parse(ref)
    if cls is not None:
        return None if cls == "frontier" else catalog.class_ref("frontier", named)
    provider = catalog.provider_of(ref)
    craft = catalog.lineup_of(provider, model_policy.lineups(session)).get("frontier")
    return None if craft is None or catalog.tier(ref) >= catalog.tier(craft) else craft


def _craft_lift(
    session: Session, slug: str, version: RoleVersion, cons: ConstitutionDoc
) -> tuple[str | None, str | None]:
    """The model and effort a high-stakes project hires this seat on.

    Resolved HERE, at hire, and stamped onto the agent row — not read at
    dispatch. Three reasons. The runner stays a lookup with no policy in it;
    the choice is visible in the roster and in an exported bundle rather than
    implied by a rule somebody has to go and read; and the chairman can still
    hand-adjust one seat afterwards without fighting the setting that put it
    there.

    Returns what to stamp, or (None, None) to leave the role's own answer
    alone. Never returns something weaker than the role already has: a dial
    labelled "how much this matters" that could quietly downgrade a seat would
    be a trap.
    """
    if cons.stakes != "high":
        return None, None
    role = session.execute(select(Role).where(Role.slug == slug)).scalar_one_or_none()
    if role is None or role.category not in CRAFT_CATEGORIES:
        return None, None
    model = _craft_model(session, version.model)
    at_least = _EFFORT_RANK.get(CRAFT_EFFORT, 0)
    effort = (None if _EFFORT_RANK.get(version.effort, 0) >= at_least else CRAFT_EFFORT)
    return model, effort


def _founding_chairman(session: Session, named: str | None) -> User:
    """Who chairs a project being created: its founder, unless an instance
    admin names somebody else."""
    from yaaf.server.identity import find_user, normalise_email

    founder_id = acting.user_id()
    founder = session.get(User, founder_id) if founder_id else None
    if founder is None:
        raise HTTPException(status_code=401, detail="sign in first")
    if not named or normalise_email(named) == founder.email:
        return founder
    if not founder.is_admin:
        raise HTTPException(
            status_code=403,
            detail="a project is chaired by whoever founds it. Found it yourself and hand "
                   "the chair on afterwards, or ask an instance admin to set it up for them.")
    chairman = find_user(session, named)
    if chairman is None or chairman.deactivated_at is not None:
        raise HTTPException(status_code=422,
                            detail="nobody with that email has an account here; invite them first")
    return chairman


@router.post("/projects", dependencies=[authority.SIGNED_IN])
def create_project(body: ProjectCreate, session: Session = Depends(db)) -> dict:
    from yaaf.core.llm_credentials import assigned_credential

    billing = assigned_credential(session, body.billing_secret_id) if body.billing_secret_id else None
    if billing is not None and body.billing_mode not in (None, billing.llm_mode):
        raise HTTPException(status_code=422,
                            detail="billing mode must match the selected credential")
    chairman = _founding_chairman(session, body.chairman_email)
    body.name = body.name.strip() or name_from_goal(body.goal)
    if session.execute(select(Project).where(Project.slug == body.slug)).scalar_one_or_none():
        raise HTTPException(status_code=409, detail="project slug already exists")
    if body.solo and (len(body.teams) != 1 or body.teams[0].employees):
        raise HTTPException(
            status_code=422,
            detail="solo mode takes exactly one team with no employees — the CEO is the team",
        )
    if not body.solo and any(not spec.employees for spec in body.teams):
        raise HTTPException(status_code=422, detail="every team needs at least one employee")
    for spec in body.teams:
        _check_team_people(spec)
    if body.ceo_model_override and (bad := catalog.valid_ref(body.ceo_model_override)):
        raise HTTPException(status_code=422, detail=f"the CEO's model: {bad}")
    body.ceo_harness_override = canonical_harness(body.ceo_harness_override)
    plugin_choice = _plugin_kind_at_create(session, body)
    phase = _factory_phase_at_create(body)
    # The constitution freezes at creation. Overrides are validated against the
    # schema; a spec with no opinion about the authority dial — or about how
    # often the project should think — is given one here, so the form, the
    # Founder, the MCP surface, a spec file and the fire drill all create the
    # same project from the same silence.
    #
    # Tempo derives from the mode, because the mode is the strongest thing the
    # chairman has already said about the shape of the work and it used to buy
    # nothing at all: Explore and Deliver both end, so racing is correct, while
    # an Operate project rolling a cycle a week has told us it does not need to
    # be awake 150 times a day. Both fillers leave a stated opinion alone —
    # naming even one rule of a bundle is choosing rule by rule.
    #
    # Built here rather than after the insert because the roster check below is
    # a refusal, and a refusal that fires after rows are written is a rollback
    # waiting to be got wrong.
    try:
        doc = ConstitutionDoc.model_validate(
            {**ConstitutionDoc().model_dump(),
             **default_tempo(shape.behaves_as(body.mode, phase),
                             default_job_month(default_factory_floors(
                                 body.mode, default_factory_gates(
                                     body.mode, default_briefing(
                                         default_autonomy(body.constitution))))))})
    except ValidationError as exc:
        # A rule that cannot hold — a 29th of every month — is the founder's to
        # fix, not a 500. It reached here unchecked for as long as the suite's
        # only attack on it failed earlier, on a chairman account that did not
        # exist, and passed for that reason instead.
        raise HTTPException(status_code=422, detail="; ".join(
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
        )) from None
    if problem := job_budget_problem(
            billing.llm_mode if billing else (body.billing_mode or "api_key"), doc):
        raise HTTPException(status_code=422, detail=f"constitution: {problem}")
    if problem := bar_reading.reading_problem(body.goal, doc.model_dump(), body.quality):
        raise HTTPException(status_code=422, detail=problem)
    if doc.spread_job_budget and body.deadline is None:
        raise HTTPException(status_code=422, detail=f"constitution: {SPREAD_NEEDS_A_DATE}")
    _check_review_seat(session, doc, body.teams, solo=body.solo)
    deadline = body.deadline
    deadline_source = None
    if deadline is not None:
        if shape.runs_on_cycles(body.mode, phase):
            raise HTTPException(
                status_code=422,
                detail=("A Code Factory that adopts a repo starts in upkeep, which "
                        if shape.is_factory(body.mode) else "Operate ")
                       + "runs on cycles, and a cycle carries its own due-by "
                       "with the source it came from — set that with cycle_goal "
                       "rather than a second date on the project.",
            )
        deadline_source = _deadline_source(body.mode, body.deadline_source)
        if deadline.tzinfo is None:
            from datetime import UTC
            deadline = deadline.replace(tzinfo=UTC)
        if deadline <= utcnow():
            raise HTTPException(status_code=422, detail="the deadline is already past")

    ceo_role_version = _latest_role_version(session, body.ceo_role_slug)

    # The org shape as a recorded fact: solo (one brain), ceo_team (flat —
    # every employee is a one-person team the CEO talks to directly), or
    # ceo_leads_workers (any team big enough to have a real lead).
    topology = ("solo" if body.solo
                else "ceo_leads_workers" if any(len(t.employees) > 1 for t in body.teams)
                else "ceo_team")
    project = Project(
        id=ids.new_id(ids.PROJECT),
        slug=body.slug,
        name=body.name,
        goal=body.goal,
        chairman_user_id=chairman.id,
        billing_mode=billing.llm_mode if billing else (body.billing_mode or "api_key"),
        billing_secret_id=billing.id if billing else None,
        mode=body.mode,
        factory_phase=phase,
        kind=body.kind if plugin_choice else None,
        kind_mode=plugin_choice.mode_key if plugin_choice else None,
        plugin_version_id=plugin_choice.version.id if plugin_choice else None,
        kind_state=_plugin_kinds().initial_state(plugin_choice) if plugin_choice else None,
        controlled_domains=body.controlled_domains,
        github_repo=body.github_repo,
        needs_mail=body.needs_mail,
        integrations=_factory_start_recorded(
            _without_mail(body.integrations), body.mode, body.factory_start),
        deadline=deadline,
        deadline_source=deadline_source,
        topology=topology,
        doctrine_stamp=doctrine.fingerprint(),
    )
    session.add(project)
    session.flush()
    session.add(ProjectMember(project_id=project.id, user_id=chairman.id, role="chairman"))

    create_initial(session, project.id, doc)
    if body.quality is not None:
        # The reason the stakes are what they are, in the chairman's words.
        # The Settings page reads it back beside the rule it set.
        _audit(session, project.id, "bar.read", "project", project.id,
               {k: body.quality.get(k) for k in ("stakes", "proof", "quote", "by")})

    # Webhook secrets exist from birth. The platform_attested path was never
    # the missing piece — provisioning was: 315 of 315 evidence rows in the
    # audit said an agent claimed it, because no project ever had a secret.
    # Generated here (unless the caller brought their own, e.g. a clone), and
    # shown once in the response with the endpoint URL beside each.
    integrations = dict(project.integrations or {})
    integrations.setdefault("github_webhook_secret", pysecrets.token_hex(32))
    integrations.setdefault("webhook_secret", pysecrets.token_hex(32))
    project.integrations = integrations

    ceo = Agent(
        id=ids.new_id(ids.AGENT),
        project_id=project.id,
        team_id=None,
        kind=AgentKind.CEO,
        name=body.ceo_name,
        role_version_id=ceo_role_version.id,
        model_override=body.ceo_model_override,
        effort_override=body.ceo_effort_override,
        harness_override=body.ceo_harness_override,
        daily_at=body.ceo_daily_at,
    )
    session.add(ceo)
    session.add(Channel(id=ids.new_id(ids.CHANNEL), project_id=project.id,
                        kind=ChannelKind.BOARDROOM))
    session.add(Channel(id=ids.new_id(ids.CHANNEL), project_id=project.id,
                        kind=ChannelKind.LEADERSHIP))

    team_out = []
    for spec in body.teams:
        role_version = _latest_role_version(session, spec.role_slug)
        lift_model, lift_effort = _craft_lift(session, spec.role_slug, role_version, doc)
        team = Team(
            id=ids.new_id(ids.TEAM),
            project_id=project.id,
            role_version_id=role_version.id,
            name=spec.name,
        )
        session.add(team)
        session.flush()
        agents = []
        for employee_name in spec.employees:
            agent = Agent(
                id=ids.new_id(ids.AGENT),
                project_id=project.id,
                team_id=team.id,
                kind=AgentKind.EMPLOYEE,
                name=employee_name,
                daily_at=spec.schedules.get(employee_name),
                # What the chairman named for this person wins; the stakes lift
                # only fills a silence. Someone who deliberately put one seat on
                # a cheaper model must not have it undone by a dial about the
                # project as a whole.
                model_override=spec.model_overrides.get(employee_name) or lift_model,
                effort_override=spec.effort_overrides.get(employee_name) or lift_effort,
                harness_override=spec.harness_overrides.get(employee_name),
            )
            session.add(agent)
            agents.append(agent)
        session.flush()
        if len(agents) > 1:
            lead_name = spec.lead or spec.employees[0]
            lead = next((a for a in agents if a.name == lead_name), agents[0])
            team.lead_agent_id = lead.id
        session.add(Channel(id=ids.new_id(ids.CHANNEL), project_id=project.id,
                            kind=ChannelKind.TEAM, team_id=team.id))
        if body.solo:
            ceo.team_id = team.id
            agents.append(ceo)
        team_out.append({"id": team.id, "name": team.name,
                         "agents": [{"id": a.id, "name": a.name} for a in agents]})
    for provider_name, credential_id in body.credentials.items():
        attach_provider_credential(session, project, provider_name, credential_id)
    if body.coding_secret_id:
        # Before the seats are judged: the coding seats are judged on it.
        apply_coding(session, project, body.coding_secret_id, seats=False)
    if body.coding_reviews:
        if not shape.is_factory(project):
            raise HTTPException(status_code=422, detail=_NOT_A_FACTORY)
        project.coding_reviews = True
    refuse_unrunnable_seats(session, project, _project_agents(session, project.id))
    if body.fallback_secret_id:
        apply_fallback(session, project, body.fallback_secret_id)

    # The boardroom on day one, when the chairman has already told us the
    # workspace. The ask behind app-wide Slack settings is "I made a project —
    # tell me where to talk to it", and that is one room: the boardroom. The
    # other rooms are half a dozen channels a workspace does not want until the
    # project is actually being run from Slack, so they stay behind the button
    # on the project's own Slack screen. Best-effort by construction: a Slack
    # outage costs the channel map, never the project. Runs after the flush
    # above so the deferred rooms can be named accurately.
    session.flush()
    from yaaf.server.slack import provision as slack_provision

    slack = slack_provision.provision_quietly(session, project)
    if slack is not None:
        _audit(session, project.id, "slack.provision_channels", "project", project.id,
               {"auto": True, "channels": [{"key": row["key"], "name": row["name"],
                                            "created": row["created"]}
                                           for row in slack["channels"]],
                "deferred": [row["key"] for row in slack.get("deferred", [])]})

    if body.credentials_promised:
        # A role the draft named that this project does not employ would get
        # nothing, so it is dropped; with none left, every role receives it.
        from yaaf.server import credential_needs

        employed = policy.roles_on_project(session, project.id)
        credential_needs.promise(session, project, [
            {**p.model_dump(), "roles": [r for r in p.roles if r in employed]}
            for p in body.credentials_promised])

    _audit(session, project.id, "project.create", "project", project.id)
    return {"id": project.id, "ceo_agent_id": ceo.id, "teams": team_out,
            "constitution": doc.model_dump(), "status": project.status,
            "slack": slack,
            "webhooks": {
                "github": {"url": f"/webhooks/github/{project.id}",
                           "secret": integrations["github_webhook_secret"]},
                "generic": {"url": f"/webhooks/generic/{project.id}",
                            "secret": integrations["webhook_secret"]},
                "note": ("Point senders at these now — evidence arriving signed with "
                         "them is platform-attested, which no agent can forge. The "
                         "secrets never enter a sandbox."),
            }}


# Config keys that are this install's plumbing, not the project's design:
# Slack wiring and webhook signing secrets. Everything else in integrations
# (runtime, data sources…) travels with the bundle. A full backup
# (include_values=true) keeps all of them.
_NON_PORTABLE_INTEGRATION_KEYS = frozenset(
    {"slack", "github_webhook_secret", "webhook_secret", "mail"}
)


def _with_decided_tools(session: Session, project_id: str, entry: dict) -> dict:
    """A source as it leaves this install, carrying the tools it may be called
    with as its `tools` list. The per-tool rows do not travel; this does, and
    on the far side it denies every tool not on it — including reads he never
    looked at — which is the direction a copy should err in."""
    from yaaf.server import datasource_tools

    rows = datasource_tools.catalog(session, project_id, entry.get("name"))
    if rows:
        entry = {**entry, "tools": sorted(r.name for r in rows
                                          if r.permission == ToolPermission.ALLOW)}
    return entry


@router.get("/projects/{project_id}/export", dependencies=[authority.READ])
def export_project(project_id: str, include_values: bool = False,
                   session: Session = Depends(db)) -> dict:
    """The project as a setup file, in one of two strengths.

    Default: the portable *design*. The `project` section is a ready
    ProjectCreate body (the importer supplies slug and chairman); role
    definitions and credential *names* ride along so another install can
    rebuild the org, while secret values stay behind — they are encrypted
    with this deployment's master key and an import asks for them again.
    This is the shape the seed (wipe-survival) machinery stores.

    `include_values=true`: the full backup, made at the chairman's explicit
    request. Project service credentials are decrypted into the file, including
    Slack tokens, webhook signing keys and OAuth wiring. Shared LLM values
    stay in Settings; a restore must select a managed credential. The file is
    plaintext; the button that produces one says exactly what is inside.

    The New Project page accepts either file."""
    project = _get_project(session, project_id)
    if include_values:
        # The design is anybody's on the project to read; the backup carries
        # every credential decrypted, and reading those back is a chair's — the
        # same standing the eye on a single secret needs.
        authority.require_here(session, project, authority.Level.STEER)
    chairman = session.get(User, project.chairman_user_id)
    ceo = session.execute(
        select(Agent).where(Agent.project_id == project.id, Agent.kind == AgentKind.CEO)
    ).scalar_one()

    roles: dict[str, dict] = {}

    def record_role(role_version_id: str) -> str:
        """Capture the pinned version's content — what this project actually
        runs, not whatever the library has moved on to — and return the slug."""
        version = session.get(RoleVersion, role_version_id)
        role = session.get(Role, version.role_id)
        roles.setdefault(role.slug, {
            "slug": role.slug,
            "name": role.name,
            "is_ceo_role": role.is_ceo_role,
            "category": role.category,
            "domains": role.domains or [],
            "description": version.description,
            "system_prompt": version.system_prompt,
            "model": version.model,
            "effort": version.effort,
            "harness": version.harness,
            # Roles no longer own MCP servers; strip the key from any old
            # pinned version so importing the role never 422s.
            "tool_permissions": {
                k: v for k, v in (version.tool_permissions or {}).items()
                if k != "mcp_servers"
            },
            "secret_scopes": version.secret_scopes,
        })
        return role.slug

    ceo_role_slug = record_role(ceo.role_version_id)

    teams = []
    for team in session.execute(
        select(Team).where(Team.project_id == project.id).order_by(Team.created_at)
    ).scalars():
        role_slug = record_role(team.role_version_id)
        members = list(session.execute(
            select(Agent)
            .where(Agent.team_id == team.id, Agent.kind == AgentKind.EMPLOYEE)
            .order_by(Agent.created_at)
        ).scalars())
        teams.append({
            "role_slug": role_slug,
            "name": team.name,
            "employees": [a.name for a in members],
            "lead": next((a.name for a in members if a.id == team.lead_agent_id), None),
            # The people's settings, keyed by name: chairman-set daily wakes
            # and per-agent model overrides. Losing these on a round trip is
            # losing a standup nobody notices is gone until 09:00 passes.
            "schedules": {a.name: a.daily_at for a in members if a.daily_at},
            "model_overrides": {a.name: a.model_override
                                for a in members if a.model_override},
            "effort_overrides": {a.name: a.effort_override
                                 for a in members if a.effort_override},
            "harness_overrides": {a.name: a.harness_override
                                  for a in members if a.harness_override},
        })

    billing_secret_name = None
    if include_values:
        # The backup half: everything travels, decrypted. Only data-source
        # check verdicts stay behind (stale claims about this install's
        # network — the import proves reachability itself).
        from yaaf.core.crypto import decrypt

        integrations = dict(project.integrations or {})
        # Even a full backup leaves the mailbox behind: a restore would bring
        # the password back as an ordinary, grantable credential, and an email
        # address is set up on purpose, through the door that checks it.
        integrations.pop("mail", None)
        if "mcp_servers" in integrations:
            integrations["mcp_servers"] = [
                _with_decided_tools(session, project.id,
                                    {k: v for k, v in entry.items() if k != "last_check"})
                for entry in integrations["mcp_servers"]
            ]
        secret_out = [
            # `filename` rides with the value here, unlike the name-only branch
            # below: without it a file credential restores as a STRING holding
            # base64, and nothing downstream would notice — base64 begins with
            # neither `{` nor `-----BEGIN`, so the file-shaped refusal at the
            # door cannot catch it either.
            {"name": s.name, "role_scopes": s.role_scopes, "kind": s.kind,
             "filename": s.filename, "visibility": s.visibility or "secret",
             "value": decrypt(s.ciphertext)}
            for s in session.execute(
                select(Secret)
                .where(Secret.project_id == project.id, Secret.kind != "mailbox")
                .order_by(Secret.created_at)
            ).scalars()
        ]
        if project.billing_secret_id:
            attached = session.get(Secret, project.billing_secret_id)
            billing_secret_name = attached.name if attached else None
    else:
        integrations = {k: v for k, v in (project.integrations or {}).items()
                        if k not in _NON_PORTABLE_INTEGRATION_KEYS}
        # OAuth state is install-bound twice over: the registered client names
        # THIS install's redirect URI, and the tokens name this install's
        # consent. The `auth` marker travels so the importing side knows to
        # offer Connect.
        oauth_bound_secrets: set[str] = set()
        if "mcp_servers" in integrations:
            for entry in integrations["mcp_servers"]:
                if _source_auth(entry) == "oauth":
                    oauth_bound_secrets.update(_oauth_secret_names(entry))
            integrations["mcp_servers"] = [
                _with_decided_tools(session, project.id, {
                    k: v for k, v in entry.items()
                    if k not in ("last_check", "oauth", "bearer_secret")
                    or (k == "bearer_secret" and _source_auth(entry) != "oauth")})
                for entry in integrations["mcp_servers"]
            ]

        # Billing credentials stay out entirely: their values cannot travel,
        # and the twin connects its own in Settings (the page already
        # insists). OAuth token/client secrets stay out too — "paste the
        # refresh token" is not a request a human can meet; the import
        # re-connects instead.
        secret_out = [
            # Names still travel bare. `file` is not a name — it is the one bit
            # the import form cannot work without: it decides whether to offer a
            # box to type in or a file to pick, and a chairman cannot correctly
            # fill the wrong one. The file's own name stays behind, because a
            # key file is often named after the account it belongs to.
            {"name": s.name, "role_scopes": s.role_scopes, "kind": s.kind,
             "file": bool(s.filename)}
            for s in session.execute(
                select(Secret)
                .where(Secret.project_id == project.id, Secret.kind == "service")
                .order_by(Secret.created_at)
            ).scalars()
            if s.name not in oauth_bound_secrets
        ]

    _audit(session, project.id, "project.export", "project", project.id,
           {"include_values": include_values})
    return {
        "yaaf_bundle": 1,
        "kind": "project_setup",
        "source_slug": project.slug,
        "exported_at": utcnow().isoformat(),
        "values_included": include_values,
        "project": {
            "slug": project.slug,
            "name": project.name,
            "goal": project.goal,
            "billing_mode": project.billing_mode,
            "mode": project.mode,
            # A plugin project's kind, mode and creation fields, so an import
            # rebuilds it as one (and is refused where the kind is not offered).
            # Its pinned version is not carried: a version is this box's code.
            "kind": project.kind,
            "kind_mode": project.kind_mode,
            "kind_fields": dict((project.kind_state or {}).get("create") or {}),
            "controlled_domains": project.controlled_domains,
            "github_repo": project.github_repo,
            "needs_mail": project.needs_mail,
            "deadline": project.deadline.isoformat() if project.deadline else None,
            "chairman_email": chairman.email if chairman else None,
            "constitution": effective(session, project.id).model_dump(),
            "integrations": integrations,
            "billing_secret_name": billing_secret_name,
            # What pays each other provider, by name, as the billing credential
            # travels: an import resolves the names against what exists there.
            "credential_names": {c["provider"]: c["name"]
                                 for c in provider_credentials_view(session, project)
                                 if not c["billing"] and not c["fallback"]},
            # The fallback, by name, for the same reason.
            "fallback_credential_name": (fallback.name if (fallback := session.get(
                Secret, project.fallback_secret_id)) else None)
            if project.fallback_secret_id else None,
            # And a Code Factory's coding key.
            "coding_credential_name": (coding.name if (coding := session.get(
                Secret, project.coding_secret_id)) else None)
            if project.coding_secret_id else None,
            "coding_reviews": bool(project.coding_reviews),
            "ceo_role_slug": ceo_role_slug,
            "ceo_name": ceo.name,
            "ceo_daily_at": ceo.daily_at,
            "ceo_model_override": ceo.model_override,
            "ceo_effort_override": ceo.effort_override,
            "ceo_harness_override": ceo.harness_override,
            "teams": teams,
            "solo": ceo.team_id is not None,
        },
        "roles": list(roles.values()),
        "secrets": secret_out,
    }


def _plugin_kinds():
    from yaaf.plugins import kinds

    return kinds


def _plugin_kind_at_create(session: Session, body: ProjectCreate):
    """A factory plugin's kind, checked before a row exists: offered on this
    box, an open mode, its fixed lead, and fields its plugin accepts. The
    built-in mode is set from the plugin mode's shape, so every reader of mode
    keeps working; the chosen version is the one the project stays pinned to."""
    kinds = _plugin_kinds()
    try:
        kinds.refuse_stray(body.kind, body.kind_mode, body.kind_fields)
        if body.kind is None:
            return None
        choice = kinds.choose(
            session, kind=body.kind, kind_mode=body.kind_mode, kind_fields=body.kind_fields,
            mode=body.mode, mode_given="mode" in body.model_fields_set,
            ceo_role_slug=body.ceo_role_slug,
            ceo_role_given="ceo_role_slug" in body.model_fields_set,
            factory_start=body.factory_start, goal=body.goal, title=body.name)
    except kinds.KindRefusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
    body.mode = choice.builtin_mode
    if choice.lead and "ceo_role_slug" not in body.model_fields_set:
        body.ceo_role_slug = choice.lead
    return choice


def _factory_phase_at_create(body: ProjectCreate) -> str | None:
    """Where a Code Factory starts, refused rather than guessed when the spec
    contradicts itself. A start is a factory's word only — on any other mode it
    would be a sentence the platform silently ignored — and adopting a repo
    with no repo named would start a crew in upkeep of nothing. A setup file
    carries the start in its wiring, so a restore starts where its source did."""
    if body.factory_start is None and shape.is_factory(body.mode):
        body.factory_start = (body.integrations or {}).get("factory_start")
    if body.factory_start is not None and not shape.is_factory(body.mode):
        raise HTTPException(
            status_code=422,
            detail="factory_start belongs to a Code Factory project; this one is "
                   f"{body.mode}.")
    if shape.adopts_repo(body.factory_start) and not body.github_repo:
        raise HTTPException(
            status_code=422,
            detail="a Code Factory that adopts a repo needs the repo: pass "
                   "github_repo as owner/name.")
    _factory_lead_at_create(body)
    wanted = (body.integrations or {}).get("repo_wanted")
    if wanted is not None and (not shape.is_factory(body.mode) or not isinstance(wanted, str)
                               or not re.fullmatch(r"[\w.-]+(/[\w.-]+)?", wanted)):
        raise HTTPException(
            status_code=422,
            detail="repo_wanted is a Code Factory's repo: a bare name for a new private "
                   "repo, or owner/name")
    return shape.initial_phase(body.mode, body.factory_start)


def _factory_lead_at_create(body: ProjectCreate) -> None:
    """A Code Factory has one lead, and nothing else has it. The kind already
    answers who runs it: a generic CEO has none of the factory's verbs in its
    brief, and the Tech Lead has nothing but. Asking the chairman to pick
    between them was a question with one right answer, so an unnamed lead is
    filled and a different one refused."""
    if shape.is_factory(body.mode):
        if "ceo_role_slug" not in body.model_fields_set:
            body.ceo_role_slug = shape.FACTORY_LEAD_ROLE
        elif body.ceo_role_slug != shape.FACTORY_LEAD_ROLE:
            raise HTTPException(
                status_code=422,
                detail=f"a Code Factory is led by the Tech Lead "
                       f"({shape.FACTORY_LEAD_ROLE}), not {body.ceo_role_slug}: it is "
                       "the lead whose brief is the factory's spec, gates and releases.")
    elif body.ceo_role_slug == shape.FACTORY_LEAD_ROLE:
        raise HTTPException(
            status_code=422,
            detail=f"the Tech Lead ({shape.FACTORY_LEAD_ROLE}) leads Code Factory "
                   f"projects only; this one is {body.mode}.")


def _factory_start_recorded(integrations: dict | None, mode: str,
                            factory_start: str | None) -> dict | None:
    """Kept with the wiring so a setup file and a clone carry where the factory
    started, which its phase alone stops saying once a build reaches upkeep."""
    if not shape.is_factory(mode):
        return integrations
    return {**(integrations or {}), "factory_start": factory_start or "new"}


def _without_mail(integrations: dict | None) -> dict | None:
    """A new project starts without a mailbox, whatever its spec says. The one
    way in is PUT /admin/projects/{id}/mail, which checks the recipient list and
    stores the password where no role can be granted it — a spec or a Founder
    draft carrying a `mail` block would skip both."""
    if not integrations or "mail" not in integrations:
        return integrations
    return {k: v for k, v in integrations.items() if k != "mail"}


# Config a twin must not inherit: this project's own webhook signing keys, and
# its mailbox — an email address is one correspondent's thread of trust, and two
# projects reading one inbox would each be answering mail meant for the other.
# Slack is handled separately below — its tokens travel, its room bindings do
# not.
_NON_CLONABLE_INTEGRATION_KEYS = frozenset({"github_webhook_secret", "webhook_secret",
                                            "mail"})


class ProjectCloneIn(BaseModel):
    slug: str = Field(pattern="^[a-z0-9-]{2,64}$")
    name: str | None = None  # defaults to the source's name plus " (clone)"
    # The usual reason to duplicate a project is to point it at the next thing.
    # Omit to keep the source's mandate; the machinery is what's being reused.
    goal: str | None = Field(default=None, min_length=10)


@router.post("/projects/{project_id}/clone", dependencies=[authority.STEER])
def clone_project(project_id: str, body: ProjectCloneIn, session: Session = Depends(db)) -> dict:
    """A running twin on this install — the counterpart to export, which makes
    a portable *design*. An export cannot carry a secret off the deployment
    that encrypted it, so it re-asks for every credential by hand, and a twin
    is one mistyped address away from agents hunting for tools that never
    mounted. A clone never leaves that deployment, so it copies what the export
    could not: credential values verbatim (ciphertext, no round trip through
    plaintext), and the exact role versions the source has pinned rather than
    whatever the library has drifted to since.

    What it deliberately does not copy is the source's *history* — runs, tasks,
    bus, memory, artifacts, workspace, amendment log — and its claim on shared
    outside rooms: Slack tokens come along, the channel map does not, because
    two projects posting into one room is nobody's idea of a twin.
    """
    source = _get_project(session, project_id)
    if session.execute(select(Project).where(Project.slug == body.slug)).scalar_one_or_none():
        raise HTTPException(status_code=409, detail="project slug already exists")
    # A clone copies the constitution and the roster verbatim, so a source that
    # cannot keep its own rule would hand the twin the same broken promise. It
    # only reaches here from a project amended before that door was shut, and
    # duplicating that state is how one install's mistake becomes two.
    if (effective(session, source.id).deliverable_review == "independent_read"
            and not _read_is_impossible(session, source.id)):
        _refuse_without_review_seat(session, _project_role_slugs(session, source.id))

    integrations = {k: v for k, v in (source.integrations or {}).items()
                    if k not in _NON_CLONABLE_INTEGRATION_KEYS}
    slack_rooms_dropped = bool((integrations.get("slack") or {}).get("channel_map"))
    if "slack" in integrations:
        # The bridge is inert without a channel map, so the twin mirrors
        # nowhere until the chairman maps rooms — with the tokens already there.
        integrations["slack"] = {**integrations["slack"], "channel_map": {}}

    # Not inheriting the source's signing keys is right — they are its own, and
    # sharing them would let either project's senders attest evidence for the
    # other. Leaving the twin with *none* is not: github_repo and the controlled
    # domains do come across, so the twin looks wired to GitHub while no inbound
    # event could ever be attested. Every other birth mints these (see
    # create_project); a twin is no less born. The values are readable any time
    # from the twin's own Settings, so nothing here has to be shown once.
    integrations["github_webhook_secret"] = pysecrets.token_hex(32)
    integrations["webhook_secret"] = pysecrets.token_hex(32)

    # A twin of a Deliver project that comes back as an Explore one is not a
    # twin: mode decides whether the project has requirements at all, and it is
    # frozen at creation — so getting it wrong here cannot be corrected later,
    # only deleted and redone. It defaults to EXPLORE on the model, which is
    # what an omission silently produced.
    #
    # The deadline is Explore's window, and copying one verbatim can hand the
    # twin a date that has already passed — a project the janitor closes at
    # birth. A future window carries; a spent one is reported, not inherited.
    deadline_expired = (source.deadline is not None and source.deadline <= utcnow())
    # A plugin project's twin runs the same code: the same pinned version, if
    # that version may still be chosen. A disabled one is refused, as a new
    # project on it would be.
    if source.plugin_version_id:
        from yaaf.core.models import PluginVersion
        from yaaf.plugins import registry

        pinned = session.get(PluginVersion, source.plugin_version_id)
        if pinned is None or not registry.selectable(pinned):
            raise HTTPException(
                status_code=409,
                detail=f"this project runs on {source.kind} version "
                       f"{pinned.version if pinned else '?'}, which may no longer be chosen "
                       "for a new project, so it cannot be cloned onto it")
    project = Project(
        id=ids.new_id(ids.PROJECT),
        slug=body.slug,
        name=body.name or f"{source.name} (clone)",
        goal=body.goal or source.goal,
        # Whoever clones it chairs it. The source's other people are not
        # copied onto the twin: membership is something a person accepts, and
        # the new chairman can add them in a click.
        chairman_user_id=acting.user_id() or source.chairman_user_id,
        mode=source.mode,
        # A twin starts where its source started, not where it got to: a
        # factory that was built and is now kept is cloned to be built again.
        factory_phase=shape.initial_phase(
            source.mode, (source.integrations or {}).get("factory_start")),
        # The org shape, for the same reason mode is here: the twin rebuilds the
        # source's teams and people exactly, so the source's recorded shape is
        # true of it by construction — but omitting it let the model default
        # ("ceo_leads_workers") overwrite that truth, and a solo twin came back
        # claiming a hierarchy it does not have. Like mode, it is frozen at
        # creation, so getting it wrong here cannot be corrected later.
        topology=source.topology,
        # The kind and its creation fields carry; the plugin's later state is
        # the source's history, which a twin does not inherit.
        kind=source.kind,
        kind_mode=source.kind_mode,
        plugin_version_id=source.plugin_version_id,
        kind_state=({"create": dict((source.kind_state or {}).get("create") or {})}
                    if source.kind else None),
        # The clone is founded NOW, so it is current — unlike `mode` and
        # `topology` above, which are the source's truth carried over. Copying
        # the source's stamp would let a twin of an August project be reported
        # as August-era doctrine forever, which is the opposite of the point.
        doctrine_stamp=doctrine.fingerprint(),
        deadline=None if deadline_expired else source.deadline,
        deadline_source=None if deadline_expired else source.deadline_source,
        billing_mode=source.billing_mode,
        controlled_domains=list(source.controlled_domains or []),
        github_repo=source.github_repo,
        # The need travels; the mailbox does not (see _NON_CLONABLE_INTEGRATION_KEYS):
        # the twin starts once somebody gives it an address of its own.
        needs_mail=source.needs_mail,
        integrations=integrations,
    )
    session.add(project)
    session.flush()
    session.add(ProjectMember(project_id=project.id, user_id=project.chairman_user_id,
                              role="chairman"))

    # The rulebook the source is governed by *now*, frozen fresh at version 1:
    # the twin inherits the rules, not the argument that produced them.
    create_initial(session, project.id, effective(session, source.id))

    # Ciphertext is copied as-is — same install, same master key, so nothing is
    # ever decrypted to move it. This is the line an export cannot cross, and
    # the reason a clone needs no credential re-entry at all.
    #
    # OAuth data-source tokens are the one exception: providers rotate refresh
    # tokens on use, so two projects sharing one would invalidate each other's
    # copy on the first refresh. The registered client (id + secret) does come
    # across — same install, same redirect URI, one registration serves both —
    # so reconnecting the twin is a single Connect click, not a re-setup.
    oauth_token_names: set[str] = set()
    for entry in (source.integrations or {}).get("mcp_servers", []):
        if _source_auth(entry) == "oauth":
            oauth = entry.get("oauth") or {}
            oauth_token_names.update(
                n for n in (entry.get("bearer_secret"), oauth.get("refresh_secret")) if n)
    ciphertexts: dict[str, str] = {}
    for row in session.execute(
        select(Secret).where(Secret.project_id == source.id).order_by(Secret.created_at)
    ).scalars():
        if row.name in oauth_token_names or row.kind == "mailbox":
            continue
        copy = Secret(id=ids.new_id(ids.SECRET), project_id=project.id, name=row.name,
                      ciphertext=row.ciphertext, role_scopes=list(row.role_scopes or []),
                      kind=row.kind, filename=row.filename,
                      visibility=row.visibility or "secret")
        session.add(copy)
        ciphertexts[row.name] = row.ciphertext
    billing_credential_hidden = None
    if source.billing_secret_id:
        from yaaf.core.llm_credentials import assigned_credential, resolve

        # A source that ended on a since-hidden credential is exactly the
        # project somebody clones to start the work again — and a hidden
        # credential is one the administrator has already decided not to spend
        # on. Refusing the whole clone over the least interesting field it
        # copies would be the wrong answer; the twin starts unassigned, says
        # so, and cannot run until somebody picks a credential, which is the
        # same state a source with no credential produces.
        if resolve(session, credential_id=source.billing_secret_id) is None:
            billing_credential_hidden = session.get(Secret, source.billing_secret_id)
            billing_credential_hidden = (billing_credential_hidden.name
                                         if billing_credential_hidden else None)
        else:
            project.billing_secret_id = assigned_credential(session,
                                                            source.billing_secret_id).id
    # The other providers' credentials go with it, under the same rule: one
    # since hidden stays behind, and the twin's seat on that provider is
    # refused at its next door until somebody picks another (R5).
    from yaaf.core.llm_credentials import resolve

    session.flush()
    for row in session.scalars(select(ProjectLlmCredential).where(
            ProjectLlmCredential.project_id == source.id)).all():
        if resolve(session, credential_id=row.secret_id) is not None:
            session.add(ProjectLlmCredential(id=ids.new_id(ids.PROJECT_CREDENTIAL),
                                             project_id=project.id, provider=row.provider,
                                             secret_id=row.secret_id))
    # And its fallback, under the same rule.
    if source.fallback_secret_id and project.billing_secret_id \
            and resolve(session, credential_id=source.fallback_secret_id) is not None:
        project.fallback_secret_id = source.fallback_secret_id
    # And its coding key. Without it the twin is a draft that will not start
    # until somebody names one, which is the rule and not an accident.
    if source.coding_secret_id and shape.is_factory(project) \
            and resolve(session, credential_id=source.coding_secret_id) is not None:
        project.coding_secret_id = source.coding_secret_id
    project.coding_reviews = bool(source.coding_reviews) and shape.is_factory(project)

    source_ceo = session.execute(
        select(Agent).where(Agent.project_id == source.id, Agent.kind == AgentKind.CEO)
    ).scalar_one()
    ceo = Agent(id=ids.new_id(ids.AGENT), project_id=project.id, team_id=None,
                kind=AgentKind.CEO, name=source_ceo.name,
                role_version_id=source_ceo.role_version_id,
                status=source_ceo.status,
                model_override=source_ceo.model_override,
                effort_override=source_ceo.effort_override,
                harness_override=source_ceo.harness_override,
                daily_at=source_ceo.daily_at)
    session.add(ceo)
    session.add(Channel(id=ids.new_id(ids.CHANNEL), project_id=project.id,
                        kind=ChannelKind.BOARDROOM))
    session.add(Channel(id=ids.new_id(ids.CHANNEL), project_id=project.id,
                        kind=ChannelKind.LEADERSHIP))

    team_out = []
    for source_team in session.execute(
        select(Team).where(Team.project_id == source.id).order_by(Team.created_at)
    ).scalars():
        # The source's pinned version, not _latest_role_version: a twin that
        # silently upgrades its roles is not running the same project.
        team = Team(id=ids.new_id(ids.TEAM), project_id=project.id,
                    role_version_id=source_team.role_version_id, name=source_team.name)
        session.add(team)
        agents = []
        for source_agent in session.execute(
            select(Agent)
            .where(Agent.team_id == source_team.id, Agent.kind == AgentKind.EMPLOYEE)
            .order_by(Agent.created_at)
        ).scalars():
            agent = Agent(id=ids.new_id(ids.AGENT), project_id=project.id, team_id=team.id,
                          kind=AgentKind.EMPLOYEE, name=source_agent.name,
                          role_version_id=source_agent.role_version_id,
                          status=source_agent.status,
                          model_override=source_agent.model_override,
                          effort_override=source_agent.effort_override,
                          harness_override=source_agent.harness_override,
                          daily_at=source_agent.daily_at)
            session.add(agent)
            agents.append(agent)
            if source_agent.id == source_team.lead_agent_id:
                team.lead_agent_id = agent.id
        session.add(Channel(id=ids.new_id(ids.CHANNEL), project_id=project.id,
                            kind=ChannelKind.TEAM, team_id=team.id))
        if source_ceo.team_id == source_team.id:  # solo: the CEO is the team
            ceo.team_id = team.id
            agents.append(ceo)
        team_out.append({"id": team.id, "name": team.name,
                         "agents": [{"id": a.id, "name": a.name} for a in agents]})

    # The tool permissions are the chairman's decisions about these servers,
    # and they come across with them: a twin that started from defaults would
    # re-allow every read he had denied on the original.
    for tool in session.execute(select(DataSourceTool).where(
            DataSourceTool.project_id == source.id)).scalars():
        session.add(DataSourceTool(
            id=ids.new_id(ids.DATA_SOURCE_TOOL), project_id=project.id, source=tool.source,
            name=tool.name, title=tool.title, description=tool.description,
            input_schema=tool.input_schema, annotations=tool.annotations, kind=tool.kind,
            kind_reason=tool.kind_reason, permission=tool.permission,
            decided_by=tool.decided_by, decided_by_user_id=tool.decided_by_user_id,
            decided_at=tool.decided_at, first_seen_at=tool.first_seen_at,
            last_seen_at=tool.last_seen_at, gone_at=tool.gone_at))
    session.flush()

    # Prove the twin's data sources here, on its own copied credentials. A
    # source that cannot answer is exactly what a clone exists to rule out —
    # and the source project's stale verdict would be a lie about this one.
    checked = []
    for entry in integrations.get("mcp_servers") or []:
        from yaaf.core.crypto import decrypt

        entry = {k: v for k, v in entry.items() if k != "last_check"}
        url_cipher = ciphertexts.get(entry.get("url_secret") or "")
        if _source_auth(entry) == "oauth":
            # Its tokens deliberately did not come across (see the copy loop);
            # keep the endpoints and client so Connect is one click, drop
            # every reference to token rows the twin does not have.
            entry.pop("bearer_secret", None)
            entry["oauth"] = {
                **{k: v for k, v in (entry.get("oauth") or {}).items()
                   if k in ("authorization_endpoint", "token_endpoint",
                            "registration_endpoint", "client_id",
                            "client_secret_secret", "registered_redirect_uri",
                            "resource", "scope")},
                "status": "needs_auth",
            }
            check = {"ok": False,
                     "detail": "OAuth sources need reconnecting on the twin — press Connect"}
        elif not url_cipher:
            check = {"ok": False, "detail": "the data source's URL secret did not come across"}
        else:
            token_cipher = ciphertexts.get(entry.get("bearer_secret") or "")
            check, listed = _split_listing(_check_data_source(
                decrypt(url_cipher), decrypt(token_cipher) if token_cipher else None))
            _record_tools(session, project, entry, listed, check)
        entry["last_check"] = {**check, "at": utcnow().isoformat()}
        checked.append(entry)
    if checked:
        project.integrations = {**integrations, "mcp_servers": checked}

    _audit(session, source.id, "project.clone", "project", project.id, {"slug": body.slug})
    _audit(session, project.id, "project.create", "project", project.id,
           {"cloned_from": source.id, "cloned_from_slug": source.slug})
    return {
        "id": project.id,
        "slug": project.slug,
        "name": project.name,
        "ceo_agent_id": ceo.id,
        "teams": team_out,
        "status": project.status,
        "mode": project.mode,
        "copied": {
            "secrets": len(ciphertexts),
            "data_sources": [{"name": e["name"], "check": e["last_check"]} for e in checked],
            "slack_rooms_dropped": slack_rooms_dropped,
            "deadline_dropped": deadline_expired,
            "billing_credential_hidden": billing_credential_hidden,
        },
    }


# ── lifecycle: the kill switches ────────────────────────────────────────────────


def _get_project(session: Session, project_id: str) -> Project:
    project = session.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="unknown project")
    return project


def _revoke_running(session: Session, project_id: str) -> int:
    """Kill switch: revoke tokens of live runs and drop queued work."""
    n = 0
    for run in session.execute(
        select(Run).where(Run.project_id == project_id, Run.status == RunStatus.RUNNING)
    ).scalars():
        run.token_revoked = True
        n += 1
    for queued in session.execute(
        select(RunQueue).where(RunQueue.project_id == project_id)
    ).scalars():
        session.delete(queued)
    return n


def _void_pending_approvals(session: Session, project_id: str, why: str) -> int:
    """Close out a terminal project's open requests. Ending a project answers
    them by making them moot, and leaving them PENDING has two costs: they keep
    their clock, so the janitor expires them days later and writes a denial into
    the record of a project that no longer exists — and until then they sit on
    the chairman's desk asking for a decision that cannot matter.

    Always EXPIRED, never the constitution's `approval_timeout_decision`. An
    install that auto-approves on timeout must not approve a $4,800 spend
    because the project it belonged to was shut down: ending a project decides
    nothing on the merits, so the deny-shaped outcome is the only honest one.

    No notice to the requester, unlike every other approval outcome. A notice is
    consumed by a run, and a terminal project never runs again — the audit row
    is the record here.
    """
    n = 0
    now = utcnow()
    for approval in session.execute(
        select(Approval).where(
            Approval.project_id == project_id,
            Approval.status == ApprovalStatus.PENDING,
        )
    ).scalars():
        approval.status = ApprovalStatus.EXPIRED
        approval.decision_note = f"voided unanswered: {why}"
        approval.decided_at = now
        n += 1
    return n


@router.post("/projects/{project_id}/teams", dependencies=[authority.STEER])
def add_team(project_id: str, body: TeamSpec, session: Session = Depends(db)) -> dict:
    """Add a team to an existing project: agents, derived lead, team channel."""
    if not body.employees:
        raise HTTPException(status_code=422, detail="a team needs at least one employee")
    project = _get_project(session, project_id)
    _check_team_people(body)
    role_version = _latest_role_version(session, body.role_slug)
    # A team hired later is hired on the same terms as one hired at birth. It
    # used to drop the per-employee settings on the floor — the TeamSpec
    # carried them, this route ignored them — so a team added on Tuesday came
    # back without the wakes and models its spec named.
    cons = effective(session, project.id)
    lift_model, lift_effort = _craft_lift(session, body.role_slug, role_version, cons)
    # The one route that can satisfy the review rule after creation, so it is
    # also the one that must not leave a project able to satisfy it and still
    # not doing so. Checked AFTER this team is counted, since adding the
    # reviewer is exactly how a project fixes it — and skipped entirely while
    # the project is still solo, which is the shape that has nowhere to put a
    # reader and is exempt at creation for the same reason.
    if cons.deliverable_review == "independent_read" and not _read_is_impossible(
            session, project.id):
        _refuse_without_review_seat(
            session, _project_role_slugs(session, project.id) | {body.role_slug})
    team = Team(
        id=ids.new_id(ids.TEAM),
        project_id=project.id,
        role_version_id=role_version.id,
        name=body.name,
    )
    session.add(team)
    session.flush()
    agents = []
    for employee_name in body.employees:
        agent = Agent(
            id=ids.new_id(ids.AGENT),
            project_id=project.id,
            team_id=team.id,
            kind=AgentKind.EMPLOYEE,
            name=employee_name,
            daily_at=body.schedules.get(employee_name),
            model_override=body.model_overrides.get(employee_name) or lift_model,
            effort_override=body.effort_overrides.get(employee_name) or lift_effort,
            harness_override=body.harness_overrides.get(employee_name),
        )
        session.add(agent)
        agents.append(agent)
    session.flush()
    refuse_unrunnable_seats(session, project, agents)
    if len(agents) > 1:
        lead_name = body.lead or body.employees[0]
        lead = next((a for a in agents if a.name == lead_name), agents[0])
        team.lead_agent_id = lead.id
    session.add(Channel(id=ids.new_id(ids.CHANNEL), project_id=project.id,
                        kind=ChannelKind.TEAM, team_id=team.id))
    _audit(session, project.id, "team.add", "team", team.id,
           {"role_slug": body.role_slug, "employees": body.employees})
    notify(session, WAKE_CHANNEL, project.id)
    return {"id": team.id, "name": team.name,
            "agents": [{"id": a.id, "name": a.name} for a in agents]}


# ── data sources (MCP servers) ──────────────────────────────────────────────────


class DataSourceIn(BaseModel):
    name: str = Field(pattern="^[a-z0-9-]{2,32}$")
    url: str
    bearer: str | None = None
    roles: list[str] = Field(min_length=1)
    # inline: mounted as mcp__<name>__* tools, so results land in the model's
    # context — right for small lookups, ruinous for exports. bulk: not mounted
    # at all; reachable only through data_fetch, which writes the result to a
    # workspace file. Marking a source bulk is enforcement, not advice — the
    # expensive path stops existing for it. Default inline: a source that was
    # already connected keeps behaving exactly as it did.
    access: Literal["inline", "bulk"] = "inline"
    # The tools this source may be called with, decided up front. Each tool's
    # permission is recorded per tool (`data_source_tools`) and moved one at a
    # time on the Data sources page; a list here sets them all at once — the
    # named tools allowed, every other tool denied, including ones the server
    # adds later. None on a NEW source means "decide by what each tool does":
    # reads allowed, writes and anything unclear denied. None on an EDIT keeps
    # whatever the source already has, for the same reason `bearer` does: a
    # save that only regrants roles must never silently move a permission. An
    # empty list is the strict end — every tool denied.
    tools: list[str] | None = None
    # None means "infer from bearer" so every existing caller keeps meaning
    # what it always meant; "oauth" switches the source to the browser
    # sign-in flow, where the token secret holds a refreshed access token
    # instead of a pasted credential.
    auth: Literal["none", "bearer", "oauth"] | None = None
    # Only for OAuth servers without dynamic client registration: credentials
    # from the provider's developer console. Ignored for other auth modes.
    client_id: str | None = None
    client_secret: str | None = None
    scope: str | None = None


def _upsert_project_secret(session: Session, project_id: str, name: str, value: str,
                           role_scopes: list[str], filename: str | None = None) -> Secret:
    from yaaf.core.crypto import encrypt

    existing = session.execute(
        select(Secret).where(Secret.project_id == project_id, Secret.name == name)
    ).scalar_one_or_none()
    if existing:
        # Same rule the /secrets door enforces, held here because this is the
        # OTHER way a credential gets written: fulfilling the same need twice,
        # once with a file and once without, would leave granted roles reading
        # a variable whose meaning silently changed under them.
        if bool(existing.filename) != bool(filename):
            raise HTTPException(
                status_code=422,
                detail=f"a credential's shape is fixed at creation — '{name}' is stored "
                       f"as {'a file' if existing.filename else 'a string'}; store a new "
                       "credential under another name instead")
        existing.ciphertext = encrypt(value)
        existing.role_scopes = role_scopes
        existing.filename = filename or existing.filename
        return existing
    row = Secret(id=ids.new_id(ids.SECRET), project_id=project_id, name=name,
                 ciphertext=encrypt(value), role_scopes=role_scopes, kind="service",
                 filename=filename)
    session.add(row)
    return row


def _project_secret(session: Session, project_id: str, name: str) -> Secret | None:
    return session.execute(
        select(Secret).where(Secret.project_id == project_id, Secret.name == name)
    ).scalar_one_or_none()


def _project_secret_value(session: Session, project_id: str, name: str) -> str | None:
    from yaaf.core.crypto import decrypt

    row = _project_secret(session, project_id, name)
    return decrypt(row.ciphertext) if row is not None else None


def _delete_project_secret(session: Session, project_id: str, name: str) -> None:
    row = _project_secret(session, project_id, name)
    if row is not None:
        session.delete(row)


def _parse_source_url(raw: str, detail: str):
    """One rule for what counts as a data source address, wherever the address
    arrives from — the Data Sources form or a bare secret write. 422s with the
    caller's own wording, because the two doors read very differently."""
    from urllib.parse import urlparse

    parsed = urlparse((raw or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=422, detail=detail)
    return parsed


def _data_source_using(session: Session, project_id: str | None, secret_name: str) -> str | None:
    """The data source that treats this secret as its address, if any. The
    sandbox hands that value to the MCP client verbatim, so a bare hostname or
    a mispasted token is not a secret with a typo — it is a data source that
    will never mount. Returns the source's name so the refusal can say which."""
    if not project_id:
        return None
    project = session.get(Project, project_id)
    if project is None:
        return None
    for source in (project.integrations or {}).get("mcp_servers", []):
        if source.get("url_secret") == secret_name:
            return source.get("name")
    return None


def _data_source_owning(session: Session, project_id: str | None, secret_name: str) -> str | None:
    """The data source this secret belongs to, address *or* token. Wider than
    `_data_source_using`, which asks the narrower question 'is this an address
    that must parse as a URL'. Deleting either half orphans the source, so both
    are refused."""
    if not project_id:
        return None
    project = session.get(Project, project_id)
    if project is None:
        return None
    for source in (project.integrations or {}).get("mcp_servers", []):
        oauth = source.get("oauth") or {}
        if secret_name in (source.get("url_secret"), source.get("bearer_secret"),
                           oauth.get("refresh_secret"), oauth.get("client_secret_secret")):
            return source.get("name")
    return None


def _source_auth(entry: dict) -> str:
    """The source's auth mode, with the legacy inference spelled out once:
    entries saved before OAuth existed carry no `auth` key, and for them a
    stored token means bearer."""
    return entry.get("auth") or ("bearer" if entry.get("bearer_secret") else "none")


def _oauth_secret_names(entry: dict) -> list[str]:
    """Every secret an OAuth source owns beyond its URL: the access token and,
    when present, the refresh token and registered client secret."""
    oauth = entry.get("oauth") or {}
    return [name for name in (entry.get("bearer_secret"),
                              oauth.get("refresh_secret"),
                              oauth.get("client_secret_secret")) if name]


def _check_data_source(url: str, bearer: str | None, transport=None) -> dict:
    """Would an agent actually get tools here? The old answer to that was a GET
    and a shrug: any HTTP status counted as success, so a healthy MCP endpoint
    — which answers GET with 405, because it wants POST — reported "reachable
    (HTTP 405)" and taught chairmen to read a passing check as noise. It also
    proved nothing. A wrong path, a rejected token and a server that is not MCP
    at all all sailed through it identically.

    So speak MCP instead: initialize, then tools/list, and say which tools came
    back. `transport` is a seam for tests; production passes nothing, and gets
    the gateway's (`datasource_tools.TRANSPORT`), so a test that stands in one
    fake server for a source gets it from every door. A passing check carries
    every tool the server listed under `listing`, whole, for the catalog —
    `_split_listing` takes it off before the check is stored or shown.

    Every answer carries a `state`, because a screen that has one red word for
    "wrong port", "token rejected", "proxy refused" and "no tools" teaches the
    chairman to read red as noise — the same mistake the old GET made with
    green. The state picks the label and the one button that fixes it; the
    `detail` stays the sentence.
    """
    from yaaf.server import datasource_tools

    # The same client the gateway forwards agents' calls with — one way to
    # speak MCP to a source, so a server the check passes is one the gateway
    # can reach, page for page and frame for frame.
    try:
        with datasource_tools.Upstream(url, bearer, transport=transport,
                                       read_timeout=10, connect_timeout=10) as upstream:
            info = upstream.server_info
            try:
                tools = upstream.list_tools()
            except datasource_tools.UpstreamError:
                tools = []  # a handshake with nothing to list is "offers no tools"
    except datasource_tools.UpstreamError as exc:
        failed = {"ok": False, "state": exc.state, "detail": str(exc)}
        if exc.state == "unauthorized":
            failed["code"] = "unauthorized"
        return failed
    named = " ".join(str(p) for p in (info.get("name"), info.get("version")) if p)

    who = f"MCP server{f' {named}' if named else ''}"
    if not tools:
        # The handshake is real, so the address and credential are right — but
        # a source that offers an agent nothing is not a working data source.
        return {"ok": False, "state": "no_tools", "tools": 0,
                "detail": f"{who} answered the handshake but offers no tools — "
                          "agents would mount it and find nothing to call"}
    shown = ", ".join(t.get("name", "?") for t in tools[:4])
    more = f", +{len(tools) - 4} more" if len(tools) > 4 else ""
    return {"ok": True, "state": "ok", "tools": len(tools), "listing": tools,
            "detail": f"{who} ready — {len(tools)} tool(s): {shown}{more}"}


def _split_listing(check: dict) -> tuple[dict, list[dict]]:
    """(the check as it is stored and shown, the tools it listed)."""
    listing = check.get("listing") or []
    return {k: v for k, v in check.items() if k != "listing"}, listing


def _oauth_checked(url: str, token: str, entry: dict, transport=None) -> dict:
    """The ordinary reachability check, with its 401 advice corrected for
    OAuth: "check the bearer token" tells the chairman to paste something,
    and there is nothing to paste — the fix is a fresh sign-in."""
    check = _check_data_source(url, token, transport)
    if check.get("code") == "unauthorized":
        entry["oauth"] = {**(entry.get("oauth") or {}), "status": "needs_reauth"}
        check = {**check, "state": "needs_reauth",
                 "detail": "the server rejected the access token — press Reconnect"}
    return check


@router.post("/projects/{project_id}/mcp_servers", dependencies=[authority.STEER])
def add_data_source(project_id: str, body: DataSourceIn, session: Session = Depends(db)) -> dict:
    """One form, everything wired: validates the URL at the door, stores it
    (and any token) as role-granted secrets, records the mapping in project
    config, and preflights reachability. No role edit, no repin, no CLI.

    Saving under an existing name is the edit path, so `bearer` reads as:
    omitted = keep the current token, `""` = remove it, anything else = rotate.
    A URL-only edit that dropped the auth header would fail hours later inside
    an agent run, which is exactly the class of failure this form exists to
    prevent.

    OAuth sources follow the same shape with a browser sign-in where the paste
    would be: saving records the mode and answers `needs_connect`, the Connect
    button walks the sign-in, and from then on the token secret holds an access
    token this server refreshes — an edit that only regrants roles must never
    force the chairman back through the provider's consent screen."""
    project = _get_project(session, project_id)
    parsed = _parse_source_url(
        body.url,
        "that is not a URL — a data source needs a full address like "
        "https://host:1234/path (schemes http/https only)",
    )
    for slug in body.roles:
        _latest_role_version(session, slug)  # 422s on unknown role

    servers = (project.integrations or {}).get("mcp_servers", [])
    prior = next((s for s in servers if s.get("name") == body.name), None)
    # `auth` reads like `bearer` does: absent keeps an existing source's mode
    # (so pre-OAuth callers keep meaning what they always meant), a pasted
    # token implies bearer, and a brand-new source with neither is open.
    if body.auth:
        auth = body.auth
    elif body.bearer:
        auth = "bearer"
    elif prior is not None and body.bearer is None:
        auth = _source_auth(prior)
    else:
        auth = "none"

    if prior is not None and _source_auth(prior) == "oauth" and auth != "oauth":
        # Switching away from OAuth: its tokens are not pasted credentials and
        # must not survive as one — drop them all and let the new mode start clean.
        for stale in _oauth_secret_names(prior):
            _delete_project_secret(session, project.id, stale)
        prior = {k: v for k, v in prior.items() if k not in ("bearer_secret", "oauth")}

    # Read before the address is overwritten below: reading it after returns
    # the new value, and every edit then looks like "same address".
    prior_url = (_project_secret_value(session, project.id, prior["url_secret"])
                 if prior and prior.get("url_secret") else None)
    # A new address is a new server, whatever the name says. Its tools are
    # decided afresh — an allow given to `delete_record` on staging is not an
    # allow on production because the source kept its name.
    readdressed = prior is not None and (prior_url or "").strip() != body.url.strip()
    url_secret = _upsert_project_secret(
        session, project.id, f"mcp-{body.name}-url", body.url.strip(), body.roles)
    entry = {
        "name": body.name,
        "url_secret": url_secret.name,
        "roles": body.roles,
        # Host/port recorded in config so the chairman can see where a source
        # points without decrypting anything.
        "url_host": parsed.hostname,
        "url_port": parsed.port or (443 if parsed.scheme == "https" else 80),
        "access": body.access,
        "auth": auth,
    }
    allowlist = body.tools if body.tools is not None else (prior or {}).get("tools")
    if allowlist is not None:
        entry["tools"] = sorted({t.strip() for t in allowlist if t.strip()})

    needs_connect = False
    listed: list[dict] = []
    if auth == "oauth":
        token = None
        carried_oauth = dict((prior or {}).get("oauth") or {}) \
            if prior is not None and _source_auth(prior) == "oauth" else {}
        if carried_oauth and not readdressed:
            # Same source, same address: the connection survives the edit. The
            # access token is re-stored so its grants track this save's roles.
            oauth_state = carried_oauth
            held = prior.get("bearer_secret")
            carried = _project_secret_value(session, project.id, held) if held else None
            if carried is not None:
                _upsert_project_secret(session, project.id, held, carried, body.roles)
                entry["bearer_secret"] = held
                token = carried
        else:
            # New source, changed address, or a switch from pasted-token auth:
            # any tokens that exist were minted for something else. Start over.
            oauth_state = {"status": "needs_auth", "resource": body.url.strip()}
            if prior is not None:
                for stale in _oauth_secret_names(prior):
                    _delete_project_secret(session, project.id, stale)
        if body.client_id:
            oauth_state["client_id"] = body.client_id
        if body.client_secret:
            client_row = _upsert_project_secret(
                session, project.id, f"mcp-{body.name}-oauth-client", body.client_secret, [])
            oauth_state["client_secret_secret"] = client_row.name
        if body.scope is not None:
            oauth_state["scope"] = body.scope or None
        entry["oauth"] = oauth_state
        needs_connect = token is None or oauth_state.get("status") != "connected"
        if token:
            check, listed = _split_listing(_oauth_checked(body.url.strip(), token, entry))
        else:
            check = {"ok": False, "state": "needs_signin",
                     "detail": "OAuth connection required — press Connect"}
    else:
        # Three cases, because an edit that changes only the URL must not silently
        # disarm the auth header. Absent (None) keeps whatever the source already
        # had; empty string is the explicit "drop the token"; anything else rotates.
        token = body.bearer or None
        held = prior.get("bearer_secret") if prior else None
        if body.bearer:
            token_secret = _upsert_project_secret(
                session, project.id, f"mcp-{body.name}-token", body.bearer, body.roles)
            entry["bearer_secret"] = token_secret.name
        elif body.bearer == "" and held:
            _delete_project_secret(session, project.id, held)
        elif body.bearer is None and held:
            carried = _project_secret_value(session, project.id, held)
            if carried is not None:
                # Re-store it so the carried token tracks this save's role grants.
                _upsert_project_secret(session, project.id, held, carried, body.roles)
                entry["bearer_secret"] = held
                token = carried
        check, listed = _split_listing(_check_data_source(body.url.strip(), token))
    entry["last_check"] = {**check, "at": utcnow().isoformat()}

    servers = [s for s in servers if s.get("name") != body.name]
    project.integrations = {**(project.integrations or {}), "mcp_servers": [*servers, entry]}
    if readdressed:
        session.execute(delete(DataSourceTool).where(DataSourceTool.project_id == project.id,
                                                     DataSourceTool.source == body.name))
    _record_tools(session, project, entry, listed, check,
                  explicit=body.tools if body.tools is not None else None)
    _audit(session, project.id, "mcp_server.save", "project", project.id,
           {"name": body.name, "roles": body.roles, "host": entry["url_host"],
            "access": body.access, "auth": auth, "check_ok": check["ok"],
            "tools": entry.get("tools"), "readdressed": readdressed})
    return {"name": body.name, "check": check, "needs_connect": needs_connect,
            "tools": _tool_counts(session, project.id, body.name),
            "note": "Effective on each granted role's next run. Tool permissions are "
                    "checked on every call."}


@router.delete("/projects/{project_id}/mcp_servers/{name}", dependencies=[authority.STEER])
def delete_data_source(project_id: str, name: str, session: Session = Depends(db)) -> dict:
    project = _get_project(session, project_id)
    servers = (project.integrations or {}).get("mcp_servers", [])
    entry = next((s for s in servers if s.get("name") == name), None)
    if entry is None:
        raise HTTPException(status_code=404, detail="unknown data source")
    for secret_name in {entry.get("url_secret"), *_oauth_secret_names(entry)}:
        if secret_name:
            _delete_project_secret(session, project.id, secret_name)
    project.integrations = {**project.integrations,
                      "mcp_servers": [s for s in servers if s.get("name") != name]}
    # A source added again under this name is a new decision about a server
    # that may not be the same one; it starts from what each tool does.
    session.execute(delete(DataSourceTool).where(DataSourceTool.project_id == project.id,
                                                 DataSourceTool.source == name))
    _audit(session, project.id, "mcp_server.delete", "project", project.id, {"name": name})
    return {"deleted": name}


@router.post("/projects/{project_id}/mcp_servers/{name}/check", dependencies=[authority.STEER])
def check_data_source(project_id: str, name: str, session: Session = Depends(db)) -> dict:
    project = _get_project(session, project_id)
    servers = (project.integrations or {}).get("mcp_servers", [])
    entry = next((s for s in servers if s.get("name") == name), None)
    if entry is None:
        raise HTTPException(status_code=404, detail="unknown data source")

    def value_of(secret_name: str | None) -> str | None:
        if not secret_name:
            return None
        return _project_secret_value(session, project.id, secret_name)

    url = value_of(entry.get("url_secret"))
    if not url:
        raise HTTPException(status_code=422, detail="the data source's URL secret is missing")
    listed: list[dict] = []
    if _source_auth(entry) == "oauth":
        from yaaf.server.mcp_oauth import ensure_fresh_token

        token = ensure_fresh_token(session, project, entry)
        if token is None:
            check = {"ok": False, "state": "needs_signin",
                     "detail": "OAuth connection required — press Connect"}
        else:
            check, listed = _split_listing(_oauth_checked(url, token, entry))
    else:
        check, listed = _split_listing(
            _check_data_source(url, value_of(entry.get("bearer_secret"))))
    entry["last_check"] = {**check, "at": utcnow().isoformat()}
    _record_tools(session, project, entry, listed, check)
    check = {**check, "tool_counts": _tool_counts(session, project.id, name)}
    # Through persist_entry, not a bare reassignment: `entry` was edited in
    # place, so the reassigned value compares equal to the loaded one and a
    # plain assignment is silently skipped at flush.
    from yaaf.server.mcp_oauth import persist_entry

    persist_entry(project, entry)
    _audit(session, project.id, "mcp_server.check", "project", project.id,
           {"name": name, "ok": check["ok"]})
    return check


class DataSourceRolesIn(BaseModel):
    # At least one, for the reason DataSourceIn says so: a source nobody
    # receives is an address stored for no one. Removing it is a delete.
    roles: list[str] = Field(min_length=1)


@router.post("/projects/{project_id}/mcp_servers/{name}/roles", dependencies=[authority.STEER])
def regrant_data_source(project_id: str, name: str, body: DataSourceRolesIn,
                        session: Session = Depends(db)) -> dict:
    """Change who receives a source, and nothing else.

    Saving the source again would do it, but a save needs the address, re-runs
    the check and — for an OAuth source whose address the form re-sends — can
    land the chairman on the provider's consent screen. The access map moves a
    tick, so this moves a tick: the entry's roles and the role grants of the
    two secrets a sandbox actually reads (the address and the token). The
    refresh token and an OAuth client secret stay ungranted, as they always are.
    """
    project = _get_project(session, project_id)
    servers = (project.integrations or {}).get("mcp_servers", [])
    entry = next((s for s in servers if s.get("name") == name), None)
    if entry is None:
        raise HTTPException(status_code=404, detail="unknown data source")
    try:
        policy.check_roles_on_project(session, project.id, body.roles)
    except policy.Refusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    was = list(entry.get("roles") or [])
    entry["roles"] = list(body.roles)
    for secret_name in (entry.get("url_secret"), entry.get("bearer_secret")):
        row = _project_secret(session, project.id, secret_name) if secret_name else None
        if row is not None:
            row.role_scopes = list(body.roles)
    from yaaf.server.mcp_oauth import persist_entry

    persist_entry(project, entry)
    _audit(session, project.id, "mcp_server.roles", "project", project.id,
           {"name": name, "was": was, "roles": body.roles})
    return {"name": name, "roles": body.roles, "was": was,
            "note": "Effective on each granted role's next run."}


def _record_tools(session: Session, project: Project, entry: dict, listed: list[dict],
                  check: dict, explicit: list[str] | None = None) -> None:
    """Record what a passing check listed. A check that failed lists nothing,
    and nothing is not "the server dropped every tool": the catalog stays as it
    was. `explicit` is a `tools` list the chairman just saved — his decision on
    every tool at once, applied to tools already recorded as well as new ones."""
    from yaaf.server import datasource_tools

    if check.get("ok") and listed:
        datasource_tools.record_catalog(session, project.id, entry, listed)
    if explicit is not None:
        user_id = acting.user_id()
        wanted = {t.strip() for t in explicit if t.strip()}
        for row in datasource_tools.catalog(session, project.id, entry["name"]):
            permission = ToolPermission.ALLOW if row.name in wanted else ToolPermission.DENY
            if row.permission != permission or row.decided_by != "allowlist":
                row.permission, row.decided_by = permission, "allowlist"
                row.decided_by_user_id, row.decided_at = user_id, utcnow()


def _tool_counts(session: Session, project_id: str, source: str) -> dict:
    from yaaf.server import datasource_tools

    rows = [r for r in datasource_tools.catalog(session, project_id, source) if r.gone_at is None]
    return {"total": len(rows),
            "allowed": sum(r.permission == ToolPermission.ALLOW for r in rows),
            "denied": sum(r.permission == ToolPermission.DENY for r in rows)}


@router.get("/projects/{project_id}/data_source_tools", dependencies=[authority.READ])
def list_data_source_tools(project_id: str, source: str | None = None,
                           session: Session = Depends(db)) -> list[dict]:
    """Every tool every data source offers, what it does, and whether agents
    may call it — the list the Data sources page draws."""
    from yaaf.server import datasource_tools

    project = _get_project(session, project_id)
    return [datasource_tools.tool_row(r)
            for r in datasource_tools.catalog(session, project.id, source)]


class ToolPermissionIn(BaseModel):
    tool: str = Field(min_length=1, max_length=128)
    permission: Literal["allow", "deny"]


@router.post("/projects/{project_id}/mcp_servers/{name}/permissions",
             dependencies=[authority.STEER])
def set_data_source_tool_permission(project_id: str, name: str, body: ToolPermissionIn,
                                    session: Session = Depends(db)) -> dict:
    """The chairman allows or denies one tool. In force on the next call any
    agent makes — the gateway reads the permission on every call, not at lease.
    A person's hand only: a model client is refused here, as it is on the
    decision of a tool_permission request (`_decide_tool_permission`).

    One of the two doors that move a permission (the other is his decision on
    the CEO's request), and both are here, behind a person's credential: there
    is no agent route that writes one, so there is nothing an agent can call,
    and nothing he can tell one to call, that moves it."""
    from yaaf.server import datasource_tools

    project = _get_project(session, project_id)
    if datasource_tools.source_entry(project, name) is None:
        raise HTTPException(status_code=404, detail="unknown data source")
    actor = acting.current()
    if actor is not None and (actor.via or "").startswith("mcp:"):
        raise HTTPException(status_code=403, detail="A tool's permission is set by a person, "
                                                    "in the dashboard.")
    try:
        moved = datasource_tools.set_permission(
            session, project, name, body.tool, body.permission, decided_by="chairman",
            user_id=acting.user_id())
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _audit(session, project.id, "data_source.permission", "data_source", name, moved)
    if moved["from"] != moved["to"]:
        _tell_the_ceo_a_tool_moved(session, project, moved)
    return {**moved, "note": "In force on the next call."}


def _tell_the_ceo_a_tool_moved(session: Session, project: Project, moved: dict) -> None:
    """The CEO learns the new rule from the platform, not from a guess: a
    tool that was denied yesterday and is allowed today would otherwise be
    discovered by a run that happened to try it.

    Not urgent, so it wakes nobody (dispatcher.URGENT_NOTICE_KINDS), and folded
    into the CEO's unread notice of this kind when there is one: the chairman
    going through a source's tools is many clicks and one piece of news."""
    ceo = session.execute(select(Agent).where(Agent.project_id == project.id,
                                              Agent.kind == AgentKind.CEO)).scalars().first()
    if ceo is None:
        return
    line = (f"{moved['source']}.{moved['tool']}: "
            f"{'ALLOWED' if moved['to'] == ToolPermission.ALLOW else 'DENIED'}")
    unread = session.execute(select(Notice).where(
        Notice.agent_id == ceo.id, Notice.kind == NoticeKind.TOOL_PERMISSION_CHANGED,
        Notice.consumed_at.is_(None))).scalars().first()
    if unread is not None:
        unread.body = f"{unread.body}\n- {line}"
        return
    session.add(Notice(
        id=ids.new_id(ids.NOTICE), project_id=project.id, agent_id=ceo.id,
        kind=NoticeKind.TOOL_PERMISSION_CHANGED,
        body=("The chairman changed what data source tools may be called, in force now for "
              f"every agent given the source:\n- {line}")))


class DataSourceProbeIn(BaseModel):
    url: str
    bearer: str | None = None


@router.post("/projects/{project_id}/mcp_servers/probe", dependencies=[authority.STEER])
def probe_data_source(project_id: str, body: DataSourceProbeIn,
                      session: Session = Depends(db)) -> dict:
    """The check a save runs, run before anything is saved — and the one
    question the old form made the chairman answer blind: how does this
    server want you to sign in?

    The form asked for a name, an address, an auth mode, a read mode and roles
    all at once, before anyone knew whether the server answered. Now the
    address comes first: a server that refuses an anonymous handshake and
    publishes OAuth metadata wants a browser sign-in; one that refuses and
    publishes none wants a pasted token; one that answers wants nothing.
    Nothing is stored and nothing is granted. It reaches out exactly as the
    save would, from the same seat, for the same people."""
    _get_project(session, project_id)
    _parse_source_url(
        body.url,
        "that is not a URL — a data source needs a full address like "
        "https://host:1234/path (schemes http/https only)",
    )
    import httpx

    url = body.url.strip()
    check, _ = _split_listing(_check_data_source(url, body.bearer or None))
    auth = "bearer" if body.bearer else "none"
    if check.get("state") == "unauthorized" and not body.bearer:
        from yaaf.server import mcp_oauth

        try:
            mcp_oauth.discover(url)
            auth = "oauth"
            check = {"ok": False, "state": "needs_signin",
                     "detail": "the server asks you to sign in with OAuth — saving opens "
                               "its sign-in in a new tab"}
        except (mcp_oauth.OAuthSetupError, httpx.HTTPError, ValueError):
            # No metadata at any rung: it wants a pasted token.
            auth = "bearer"
            check = {**check, "detail": "the server wants a credential and publishes no "
                                        "OAuth sign-in — paste its token"}
    return {"check": check, "auth": auth}


@router.post("/projects/{project_id}/mcp_servers/{name}/oauth/start", dependencies=[authority.STEER])
def start_data_source_oauth(project_id: str, name: str, request: Request,
                            session: Session = Depends(db)) -> dict:
    """Begin the browser sign-in for an OAuth data source: discover the
    authorization server, register a client there (or reuse one the chairman
    pasted), and mint the URL the chairman's browser must visit. The `state`
    in that URL is single-use and 256 bits — it is the whole credential the
    unauthenticated callback route later redeems, which is why a fresh call
    here voids any earlier half-finished sign-in."""
    from yaaf.core.config import settings
    from yaaf.core.crypto import encrypt
    from yaaf.server import mcp_oauth

    project = _get_project(session, project_id)
    servers = (project.integrations or {}).get("mcp_servers", [])
    entry = next((s for s in servers if s.get("name") == name), None)
    if entry is None:
        raise HTTPException(status_code=404, detail="unknown data source")
    if _source_auth(entry) != "oauth":
        raise HTTPException(status_code=422, detail="this data source is not set to OAuth "
                                                    "sign-in — edit it and pick OAuth first")
    url = _project_secret_value(session, project.id, entry.get("url_secret") or "")
    if not url:
        raise HTTPException(status_code=422, detail="the data source's URL secret is missing")

    # The browser-facing origin. Deriving it from the request is a dev
    # convenience; behind a TLS-terminating proxy it reports http, so
    # production sets YAAF_PUBLIC_BASE_URL.
    base = (settings().public_base_url or str(request.base_url)).rstrip("/")
    redirect_uri = f"{base}/oauth/mcp/callback"

    oauth = dict(entry.get("oauth") or {})
    try:
        disc = mcp_oauth.discover(url)
        # A client we registered is bound to the callback it named. When this
        # install's public origin moves, that client is refused with
        # invalid_redirect forever, so register afresh. A pasted client
        # (no registered_redirect_uri) is the chairman's and is never replaced.
        registered_for = oauth.get("registered_redirect_uri")
        if registered_for and registered_for != redirect_uri:
            oauth.pop("client_id", None)
            if oauth.get("client_secret_secret"):
                _delete_project_secret(session, project.id, oauth.pop("client_secret_secret"))
        if not oauth.get("client_id"):
            client_id, client_secret = mcp_oauth.register_client(disc, redirect_uri)
            oauth["client_id"] = client_id
            oauth["registered_redirect_uri"] = redirect_uri
            if client_secret:
                client_row = _upsert_project_secret(
                    session, project.id, f"mcp-{name}-oauth-client", client_secret, [])
                oauth["client_secret_secret"] = client_row.name
    except mcp_oauth.OAuthSetupError as exc:
        entry["oauth"] = {**oauth, "error": str(exc)}
        mcp_oauth.persist_entry(project, entry)
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    state = pysecrets.token_urlsafe(32)
    verifier = pysecrets.token_urlsafe(64)
    oauth.update({
        "status": "pending",
        "authorization_endpoint": disc.authorization_endpoint,
        "token_endpoint": disc.token_endpoint,
        "registration_endpoint": disc.registration_endpoint,
        "resource": disc.resource,
        # The PKCE verifier is a secret with a fifteen-minute life; it still
        # never touches the config JSON in plaintext.
        "pending": {"state": state, "verifier_cipher": encrypt(verifier),
                    "redirect_uri": redirect_uri, "created_at": utcnow().isoformat(),
                    # Who pressed Connect: the callback arrives with no
                    # credential but a state, and its record should name them.
                    "by_user_id": acting.user_id()},
    })
    oauth.pop("error", None)
    entry["oauth"] = oauth
    mcp_oauth.persist_entry(project, entry)
    authorize_url = mcp_oauth.build_authorize_url(
        disc, oauth["client_id"], redirect_uri, state, verifier, oauth.get("scope"))
    _audit(session, project.id, "mcp_server.oauth_start", "project", project.id,
           {"name": name, "authorization_endpoint": disc.authorization_endpoint})
    return {"authorize_url": authorize_url,
            "note": "Complete the sign-in in the opened tab, then test the source."}


@router.post("/teams/{team_id}/repin", dependencies=[authority.STEER])
def repin_team(team_id: str, session: Session = Depends(db)) -> dict:
    """Adopt the latest version of the team's role. Teams pin their role
    version at creation so an edited prompt never changes running agents
    behind the chairman's back; this is the chairman explicitly adopting it —
    the golden evals are the gate on the edit itself."""
    team = session.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=404, detail="unknown team")
    current = session.get(RoleVersion, team.role_version_id)
    role = session.get(Role, current.role_id)
    latest = _latest_role_version(session, role.slug)
    if latest.id == team.role_version_id:
        return {"team_id": team.id, "changed": False, "version": latest.version}
    team.role_version_id = latest.id
    session.flush()
    # The new version may name a harness — or withhold a grant — its seats'
    # overrides and the project's credential cannot run with.
    refuse_unrunnable_seats(session, session.get(Project, team.project_id), list(
        session.execute(select(Agent).where(Agent.team_id == team.id)).scalars()))
    _audit(session, team.project_id, "team.repin", "team", team.id,
           {"role": role.slug, "from_version": current.version, "to_version": latest.version})
    return {"team_id": team.id, "changed": True, "version": latest.version}


class TeamStandDown(BaseModel):
    reason: str = Field(min_length=10, max_length=4000)


@router.post("/teams/{team_id}/stand_down", dependencies=[authority.STEER])
def stand_down_team(team_id: str, body: TeamStandDown,
                    session: Session = Depends(db)) -> dict:
    """Stop a role whose job is finished.

    The chairman's door to the same verb the CEO has, and it lifts the two
    rules that exist to stop a CEO removing its own contradiction — the last
    challenge seat and the last reader. Those are rules about an agent deciding
    about itself, not rules about the roster, so they do not bind the person
    who owns one. The work rule still applies to both: orphaning a claimed task
    is the same mess whoever causes it.
    """
    from yaaf.server import staffing

    team = session.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=404, detail="unknown team")
    project = _get_project(session, team.project_id)
    staffing.check_stand_down(session, project, team, by_chairman=True)
    outcome = staffing.stand_down(session, project, team, body.reason,
                                  actor=acting.stamp())
    _his_words(session, project, "team", team.id, f"Stood down {team.name}", body.reason)
    staffing.notify_ceo(
        session, project,
        f"The chairman stood down {team.name}: {body.reason[:400]} Plan around a "
        "roster that no longer has that seat; do not task it.")
    notify(session, WAKE_CHANNEL, project.id)
    return outcome


@router.post("/teams/{team_id}/recall", dependencies=[authority.STEER])
def recall_team(team_id: str, body: TeamStandDown,
                session: Session = Depends(db)) -> dict:
    """Bring a stood-down role back. A seat the chairman PAUSED stays paused —
    recall answers a staffing decision, not an intervention."""
    from yaaf.server import staffing

    team = session.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=404, detail="unknown team")
    project = _get_project(session, team.project_id)
    outcome = staffing.recall(session, project, team, body.reason,
                              actor=acting.stamp())
    _his_words(session, project, "team", team.id, f"Recalled {team.name}", body.reason)
    staffing.notify_ceo(
        session, project,
        f"The chairman recalled {team.name}: {body.reason[:400]} That seat is "
        "working again and can be tasked.")
    notify(session, WAKE_CHANNEL, project.id)
    return outcome


class ProjectPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    # The chairman's mandate, not a constitutional rule: it redirects the
    # project rather than constraining it, and needs no written reason.
    goal: str | None = Field(default=None, min_length=10)
    # The rest of the brief (yaaf.server.brief). Sent with or without `goal`;
    # either way the three are saved together as one brief.
    standing_orders: list[str] | None = None
    retired_orders: list[str] | None = None
    billing_mode: str | None = Field(default=None, pattern="^(api_key|subscription)$")
    # An empty string detaches: the project keeps its mode and cannot run
    # until a credential is assigned. It is how a credential is freed for
    # deletion, and how a leaked one stops paying for anything.
    billing_secret_id: str | None = None
    controlled_domains: list[str] | None = None
    # Whether its work runs through email. Turning it on for a running project
    # stops nothing — the health card says what is missing — but no start or
    # resume goes through until the mailbox is on.
    needs_mail: bool | None = None
    # Merged into the existing integrations (outward wiring only — every
    # limit lives in the constitution and changes only through amendments).
    integrations: dict | None = None
    # Set a new window/target, or clear it with clear_deadline. A new date
    # needs its provenance on Deliver, exactly as at creation.
    deadline: datetime | None = None
    deadline_source: dict | None = None
    clear_deadline: bool = False


#: What a date can be. `external` is a fact the world imposes — a booking
#: window, a filing date, a client's meeting — and cites where it was read.
#: `chairman` is a target he wants, which is legitimate and is simply not the
#: same kind of object; it is recorded as a wish so nothing downstream can
#: quote it back as physics.
DEADLINE_SOURCE_KINDS = ("external", "chairman")


def _deadline_source(mode: str, source: dict | None) -> dict:
    """Validate a date's provenance, and refuse a Deliver date that has none.

    Deliver used to refuse a deadline outright — which relocated the date
    rather than removing it. The founder still had one in mind and wrote it
    into the goal prose, where nothing validates it, nothing re-projects it,
    and nothing compares it to the platform's own arithmetic. It paced the
    work anyway, and the measured result across this install is that every
    commitment was met the day it was made against promises of up to 127 days.

    So Deliver may carry a target, on the terms `set_cycle_goal` already sets
    for a cycle's due-by: say where it came from. Explore's bare window keeps
    working untouched — it has always been "open scope, bounded time", the
    chairman's own judgement call, and nothing here makes it stricter.
    """
    from datetime import UTC as _UTC
    from datetime import datetime as _dt

    if source is None:
        if mode == "explore":
            return {"kind": "chairman", "note": "Explore's window",
                    "recorded_at": _dt.now(_UTC).isoformat()}
        raise HTTPException(
            status_code=422,
            detail=(
                "A delivery date needs its provenance. A deadline the outside world "
                "imposes is a FACT — a booking window, a filing date, a client's "
                "meeting — so pass deadline_source={'kind': 'external', 'url': ..., "
                "'note': ...} and cite it. A date you simply want is also fine and is "
                "not the same object: pass {'kind': 'chairman', 'note': why}. The "
                "difference is load-bearing — the platform will not let a wish be "
                "quoted back to you as arithmetic, and the CEO is told which it is "
                "rather than pacing ten weeks of work to a number in a paragraph."
            ),
        )
    kind = (source.get("kind") or "").strip()
    if kind not in DEADLINE_SOURCE_KINDS:
        raise HTTPException(
            status_code=422,
            detail=f"deadline_source.kind must be one of {', '.join(DEADLINE_SOURCE_KINDS)}.",
        )
    if kind == "external" and not (source.get("url") or source.get("note")):
        raise HTTPException(
            status_code=422,
            detail=("kind='external' means the world imposed this date. Name the url "
                    "you read it from, or a note saying who or what imposed it — a "
                    "fact cites its source, and the next re-plan needs to know "
                    "whether it moved."),
        )
    return {
        "kind": kind,
        "url": source.get("url"),
        "note": source.get("note"),
        "recorded_at": _dt.now(_UTC).isoformat(),
    }


def _billing_shape_error(mode: str, plaintext: str, provider: str | None = None) -> str | None:
    """Subscription tokens come from `claude setup-token` and start sk-ant-oat;
    API keys start sk-ant-api. A mismatched pair fails every future run with a
    baffling 'Not logged in' — refuse it while the human is still looking.

    The rule itself lives in `yaaf.core.platform` now, because the platform
    credential the Founder runs on needs the identical check and a chairman
    should not get a different sentence depending on which form he pasted into.
    """
    from yaaf.core.platform import shape_error

    return shape_error(mode, plaintext, provider)


@router.patch("/projects/{project_id}", dependencies=[authority.STEER])
def patch_project(project_id: str, body: ProjectPatch, session: Session = Depends(db)) -> dict:
    project = _get_project(session, project_id)
    changed: dict = {}
    if body.name is not None:
        project.name = body.name.strip()
        changed["name"] = project.name
    if body.goal is not None or body.standing_orders is not None \
            or body.retired_orders is not None:
        # The mandate moved. Agents read it live from the next context pack, so
        # the change lands on its own — but landing silently is how a CEO ends
        # up defending a plan built for the old one. The brief module tells it,
        # with the old text beside the new.
        from yaaf.server import brief as briefs

        draft = briefs.current(project)
        if body.goal is not None:
            draft["goal"] = body.goal
        if body.standing_orders is not None:
            draft["standing_orders"] = body.standing_orders
        if body.retired_orders is not None:
            draft["retired"] = body.retired_orders
        try:
            moved = briefs.is_change(project, draft)
            if moved:
                # Retired orders he edits here are the whole list, not a
                # carry-forward: this is the one screen where he sees all of it.
                briefs.apply(session, project, draft,
                             how="The chairman edited the brief in Settings.",
                             carry_retired=body.retired_orders is None)
                changed["brief"] = briefs.current(project)
        except briefs.BriefError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if moved:
            changed["goal"] = project.goal
    if body.billing_mode is not None:
        project.billing_mode = body.billing_mode
        changed["billing_mode"] = body.billing_mode
    if body.billing_secret_id == "":
        project.billing_secret_id = None
        changed["billing_secret_id"] = None
    elif body.billing_secret_id is not None:
        from yaaf.core.crypto import decrypt
        from yaaf.core.llm_credentials import assigned_credential

        secret = assigned_credential(session, body.billing_secret_id)
        if body.billing_mode is not None and body.billing_mode != secret.llm_mode:
            detail = _billing_shape_error(body.billing_mode, decrypt(secret.ciphertext))
            raise HTTPException(status_code=422,
                                detail=detail or "billing mode must match the selected credential")
        fallback = session.get(Secret, project.fallback_secret_id) \
            if project.fallback_secret_id else None
        if fallback is not None and (fallback.provider or runtime_providers.DEFAULT_PROVIDER) \
                == (secret.provider or runtime_providers.DEFAULT_PROVIDER):
            raise HTTPException(status_code=422, detail=(
                f"this project's fallback '{fallback.name}' pays the same provider as "
                f"'{secret.name}' — a fallback on the provider it backs up fails with it. "
                "Remove or change the fallback first"))
        project.billing_secret_id = secret.id
        project.billing_mode = secret.llm_mode
        changed["billing_secret_id"] = secret.id
        changed["billing_mode"] = secret.llm_mode
    # Validate the (mode, credential) pair whenever either side moved.
    if (body.billing_mode is not None or body.billing_secret_id is not None) \
            and project.billing_secret_id:
        from yaaf.core.crypto import decrypt

        attached = session.get(Secret, project.billing_secret_id)
        if attached is None:
            raise HTTPException(status_code=422,
                                detail="the attached billing credential no longer exists — "
                                       "assign another in Settings")
        if attached.llm_mode and project.billing_mode != attached.llm_mode:
            raise HTTPException(status_code=422, detail="billing mode must match the selected credential")
        shape_error = _billing_shape_error(project.billing_mode, decrypt(attached.ciphertext))
        if shape_error:
            raise HTTPException(status_code=422, detail=shape_error)
        # A credential every seat already on the project can pay with — R1
        # from the other side: the seats stayed put and the money moved.
        _settle_provider_credentials(session, project)
        refuse_unrunnable_seats(session, project, _project_agents(session, project.id))
        if project.status == ProjectStatus.RUNNING:
            # A Code Factory started with nothing paying it starts paying
            # here, so the start rule is asked here too.
            _refuse_without_coding_key(session, project)
    if body.controlled_domains is not None:
        project.controlled_domains = body.controlled_domains
        changed["controlled_domains"] = body.controlled_domains
    if body.needs_mail is not None and body.needs_mail != project.needs_mail:
        project.needs_mail = body.needs_mail
        changed["needs_mail"] = body.needs_mail
    if body.integrations is not None:
        # A limit written here would be stored and never read — the silent
        # failure that made `ceo_heartbeat_hours` invisible to the settings UI,
        # to the amendment log and to the CEO it governed. Refuse it and say
        # where it goes instead.
        rules = set(ConstitutionDoc.model_fields) & set(body.integrations)
        if rules:
            raise HTTPException(
                status_code=422,
                detail=(f"{', '.join(sorted(rules))} "
                        f"{'is a constitution rule' if len(rules) == 1 else 'are constitution rules'}, "
                        "not wiring. Change it with POST "
                        f"/admin/projects/{project.id}/amendments so it is validated, "
                        "audited with your reason, and disclosed to the CEO."),
            )
        if "mail" in body.integrations:
            raise HTTPException(
                status_code=422,
                detail=("the project mailbox is configured with PUT "
                        f"/admin/projects/{project.id}/mail, which checks the recipient "
                        "list and keeps the password out of the project row."),
            )
        project.integrations = {**(project.integrations or {}), **body.integrations}
        changed["integrations"] = body.integrations
        if "chat" in body.integrations:
            # R7 from the other side: the CEO's seat stayed put and the
            # boardroom chat came on.
            refuse_unrunnable_seats(session, project, _project_agents(session, project.id))
    if body.deadline is not None or body.clear_deadline:
        # Operate keeps the refusal: its dates belong to cycles, which already
        # carry their own due-by AND its provenance, and a second competing
        # date on the project would be exactly the ambiguity this all exists to
        # remove. Deliver is now allowed one, with a source (see
        # `_deadline_source`); Explore's bare window is unchanged.
        if shape.runs_on_cycles(project):
            raise HTTPException(
                status_code=422,
                detail=("A Code Factory in upkeep " if shape.is_factory(project)
                        else "Operate ")
                       + "runs on cycles, and a cycle carries its own due-by "
                       "with the source it came from — set that with cycle_goal "
                       "rather than a second date on the project.",
            )
        if body.clear_deadline:
            project.deadline = None
            project.deadline_source = None
            changed["deadline"] = None
        else:
            deadline = body.deadline
            project.deadline_source = _deadline_source(
                project.mode, body.deadline_source)
            if deadline.tzinfo is None:
                from datetime import UTC
                deadline = deadline.replace(tzinfo=UTC)
            project.deadline = deadline
            changed["deadline"] = deadline.isoformat()
        _notice_ceo(
            session, project.id, NoticeKind.GOAL_CHANGED,
            "The chairman "
            + ("cleared the deadline — the window is open-ended again."
               if body.clear_deadline else
               f"set the window: {project.deadline:%Y-%m-%d}. Open scope, bounded "
               "time — what exists by then is what this project will be judged on."),
        )
    _audit(session, project.id, "project.patch", "project", project.id, changed)
    return {"id": project.id, "name": project.name, "goal": project.goal,
            "standing_orders": project.standing_orders or [],
            "retired_orders": project.retired_orders or [],
            "billing_mode": project.billing_mode,
            "billing_secret_id": project.billing_secret_id,
            "controlled_domains": project.controlled_domains, "integrations": project.integrations,
            "changed": changed}


@router.post("/projects/{project_id}/billing_check", dependencies=[authority.STEER])
def billing_check(project_id: str, provider: str | None = None,
                  session: Session = Depends(db)) -> dict:
    """Preflight a credential this project pays with, without burning an
    agent run — the billing credential, or with `provider` the one that pays
    that provider. API keys are verified against the provider's own live API
    (a free models-list call); subscription tokens can only be shape-checked
    here — they authenticate through the Claude Code CLI, which exists only
    inside sandboxes."""
    from yaaf.core import project_credentials
    from yaaf.core.crypto import decrypt

    project = _get_project(session, project_id)
    if provider is None:
        if not project.billing_secret_id:
            raise HTTPException(status_code=422, detail="no billing credential attached")
        secret = session.get(Secret, project.billing_secret_id)
        mode = project.billing_mode
    else:
        secret = project_credentials.credential_for(session, project, provider)
        if secret is None:
            raise HTTPException(status_code=422,
                                detail=f"this project holds no credential for {provider}")
        mode = (project.billing_mode if secret.id == project.billing_secret_id
                else secret.llm_mode or "api_key")
    plaintext = decrypt(secret.ciphertext)
    shape_error = _billing_shape_error(mode, plaintext, secret.provider)
    seller = runtime_providers.provider(secret.provider)
    if shape_error:
        result = {"ok": False, "detail": shape_error}
    elif mode == "api_key":
        result = live_check(secret, plaintext)
    else:
        # A login authenticates through its own CLI, which runs only inside a
        # sandbox: the shape is all that can be checked from here.
        result = {"ok": True,
                  "detail": f"{seller.kind(mode).label} has the right shape; full validation "
                            "happens on the first run — an expired login surfaces there"}
    _audit(session, project.id, "billing.check", "project", project.id,
           {"ok": result["ok"], "provider": secret.provider})
    return result


def live_check(secret: Secret, plaintext: str, *, transport=None) -> dict:
    """One free call that only a live key answers: the provider's own model
    list, through the wire a run uses (yaaf.runtimes.wire) — the same
    address, the same header. A key file is minted into a token first; a
    local server is asked the same question, keyless."""

    import httpx

    from yaaf.core import model_tokens
    from yaaf.runtimes import wire

    seller = runtime_providers.provider(secret.provider)
    if seller.protocol is None:
        return {"ok": True, "detail": f"{seller.label} is reached only through its CLI; "
                                      "the first run is the check"}
    found = runtime_providers.spec(seller, secret.llm_mode or "api_key", secret.base_url)
    if not found["base_url"]:
        return {"ok": False, "detail": f"no address to check a {seller.label} key against"}
    key = plaintext
    if seller.mints_tokens:
        try:
            key, _ = model_tokens.mint(seller.name, plaintext)
        except model_tokens.MintError as exc:
            return {"ok": False, "detail": str(exc)}
    try:
        models = wire.run_sync(wire.list_models(wire.Endpoint.from_spec(found, key),
                                              transport=transport))
    except httpx.HTTPError as exc:
        return {"ok": False, "detail": f"could not reach the API: {exc.__class__.__name__}"}
    except wire.WireError as exc:
        if exc.kind == "auth":
            return {"ok": False,
                    "detail": f"the API rejected this key (revoked or mistyped) — paste a "
                              f"fresh one from {seller.label}"}
        return {"ok": False, "detail": f"unexpected API response ({exc.status}); "
                                       "try again shortly"}
    return {"ok": True, "detail": "API key verified against the live API.",
            "models": len(models)}


@router.post("/projects/{project_id}/regrade-goal", dependencies=[authority.STEER])
async def regrade_goal(project_id: str, session: Session = Depends(db)) -> dict:
    """Grade a RUNNING project's goal against the goal grammar as it stands now.

    The structural drift checks on `/health` are free and run on every load.
    This is the other half, and it is neither: grading prose needs a model, so
    it costs money and it is on demand — the chairman asks, once, when he wants
    to know. A weekly re-grade of every project would be a recurring bill for an
    answer that changes only when the grammar does.

    It reports and changes nothing. The Founder wrote this goal under the
    doctrine of the day it ran, and a platform that rewrote a live project's
    objective mid-season because the rubric moved would be a worse failure than
    the drift it is fixing. What the chairman gets is the same grade the Founder
    would have had to satisfy today, on the goal he is actually running.
    """
    from yaaf.core.platform import NoPlatformCredential, founder_env, founder_model
    from yaaf.founder.grade import LOAD_BEARING, grade_goal

    project = _get_project(session, project_id)
    try:
        env = founder_env(session)
    except NoPlatformCredential as exc:
        # Answered as a refusal rather than a 500: grading calls a model, and a
        # missing platform credential is a thing the chairman fixes in Settings,
        # not a bug.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    # On the Founder's model, which is what the credential pays: grading on a
    # default would send a Claude model to whatever provider the key is for.
    model, goal = founder_model(session), project.goal
    project_view = {"id": project.id, "doctrine_stamp": project.doctrine_stamp}
    # Nothing held across the model call: an open transaction is a pooled
    # connection idle for as long as the provider takes.
    session.rollback()
    grade = await grade_goal(goal, env=env, model=model)
    return {
        "project_id": project_view["id"],
        "graded_at": utcnow().isoformat(),
        "doctrine_stamp": project_view["doctrine_stamp"],
        "doctrine_current": doctrine.fingerprint(),
        "elements": [
            {"element": e.element, "verdict": e.verdict, "note": e.note}
            for e in grade.elements
        ],
        "missing": grade.missing,
        "weak": grade.weak,
        # Which of the gaps are load-bearing, because "missing 3 of 10" says
        # nothing until you know which three. The FPL goal was missing
        # `standard` — the element whose stated job is to give a project
        # permission to want more than it was told.
        "load_bearing_gaps": [e for e in grade.missing + grade.weak if e in LOAD_BEARING],
        "ready": grade.ready,
        "summary": grade.summary,
    }


def _refuse_past_a_wall(session: Session, project: Project) -> None:
    """A project at or past a budget wall does not start. The janitor would
    pause it again on its next tick, cutting its first runs and saying nothing:
    on 1 December 2026 a chairman pressed Start on a project past its job
    budget, it paused within seconds, and his question to the CEO went
    unanswered. Refused from the same check that pauses (`budget.walls`), in
    the sentence that names what to raise."""
    from yaaf.server import budget as budget_lib

    wall = budget_lib.wall_reached(session, project, effective(session, project.id))
    if wall is not None:
        raise HTTPException(status_code=409, detail=wall.says())


@router.post("/projects/{project_id}/start", dependencies=[authority.STEER])
def start_project(project_id: str, session: Session = Depends(db)) -> dict:
    project = _get_project(session, project_id)
    if project.status in (ProjectStatus.STOPPED, ProjectStatus.COMPLETED):
        raise HTTPException(status_code=409,
                            detail=f"a {project.status} project is terminal")
    # A project with a seat nothing can run does not start (R5 among them):
    # the alternative is a start that succeeds and a first run that does not.
    refuse_unrunnable_seats(session, project, _project_agents(session, project.id))
    _refuse_without_mailbox(project)
    _refuse_without_coding_key(session, project)
    _refuse_past_a_wall(session, project)
    project.status = ProjectStatus.RUNNING
    project.status_reason = None
    # A Deliver or Operate project starts owing a plan. The chairman's words
    # were that the CEO's first task is the plan; R-00 is that obligation as a
    # row, and until it closes no task may be created.
    if policy.requires_requirements(project) and \
            policy.plan_requirement(session, project.id) is None:
        policy.create_plan_requirement(session, project)
    # An Operate project always has exactly one open cycle while running.
    # Opened here rather than waiting a janitor tick, so the first proposal
    # lands inside it; on a resume after a long pause this is also what makes
    # it ONE new cycle, never one per missed boundary.
    if shape.runs_on_cycles(project) and \
            policy.current_cycle(session, project.id) is None:
        last = session.execute(
            select(func.max(Cycle.ordinal)).where(Cycle.project_id == project.id)
        ).scalar_one() or 0
        opened = Cycle(id=ids.new_id(ids.CYCLE), project_id=project.id, ordinal=last + 1)
        session.add(opened)
        session.flush()
        if shape.is_factory(project):
            from yaaf.server import upkeep

            # An adopted repo is kept from day one: its promises start now.
            upkeep.write_promises(session, project, opened)
    _audit(session, project.id, "project.start", "project", project.id)
    notify(session, WAKE_CHANNEL, project.id)
    return {"id": project.id, "status": project.status}


class LifecycleReason(BaseModel):
    reason: str = Field(default="", max_length=2000)


@router.post("/projects/{project_id}/pause", dependencies=[authority.STEER])
def pause_project(
    project_id: str, body: LifecycleReason, session: Session = Depends(db)
) -> dict:
    project = _get_project(session, project_id)
    project.status = ProjectStatus.PAUSED
    project.status_reason = body.reason or "paused by chairman"
    # Nothing runs to read it now; the CEO answers it on resume, which is when
    # "why did he stop us" is the first thing it needs.
    _his_words(session, project, "project", project.id, "Paused the project", body.reason)
    revoked = _revoke_running(session, project.id)
    _audit(session, project.id, "project.pause", "project", project.id,
           {"revoked_runs": revoked})
    return {"id": project.id, "status": project.status, "revoked_runs": revoked}


class StopIn(LifecycleReason):
    # Asked at the moment of stopping because that is the one moment the answer
    # is known: a stopped project never runs again, so its tree is either kept
    # to read or it is disk nobody gets back.
    delete_workspace: bool = False


@router.post("/projects/{project_id}/stop", dependencies=[authority.STEER])
def stop_project(
    project_id: str, body: StopIn, session: Session = Depends(db)
) -> dict:
    """Stop for good, and optionally give the disk back.

    `delete_workspace` only records the request. The runner carries it out
    (yaaf.runner.reclaim): it owns the tree, and it waits for the runs this
    call just revoked to let go of it. Published deliverables, traces and
    evidence live in the artifact store and are not touched; what goes is the
    working tree, every seat's own checkout, and the chat's scratch folder.

    Stopping an already stopped project is how a workspace left behind by an
    earlier stop is deleted: the reason on record stays as it was."""
    project = _get_project(session, project_id)
    again = project.status == ProjectStatus.STOPPED
    project.status = ProjectStatus.STOPPED
    if not again or body.reason:
        project.status_reason = body.reason or "stopped by chairman"
    revoked = _revoke_running(session, project.id)
    voided = _void_pending_approvals(session, project.id, "the project was stopped")
    if body.delete_workspace and project.workspace_delete_requested_at is None:
        project.workspace_delete_requested_at = utcnow()
    _audit(session, project.id, "project.stop", "project", project.id,
           {"revoked_runs": revoked, "voided_approvals": voided,
            "delete_workspace": body.delete_workspace})
    return {"id": project.id, "status": project.status, "revoked_runs": revoked,
            "voided_approvals": voided,
            "workspace_delete_requested": project.workspace_delete_requested_at is not None}


#: How long after it completes a delivery can be reopened, whoever completed it.
REOPEN_DAYS = 14


def complete_delivery(session: Session, project: Project, *, by_user_id: str | None,
                      how: str) -> dict:
    """Close a Deliver project whose every requirement is settled, and write
    its receipt. ONE implementation for both doors — the chairman's Complete
    and the janitor's `complete_after_hours` — so a project that closed itself
    reads exactly like one he closed, bar the first line of its record.

    The receipt's load-bearing row is "failed once before": every requirement
    that ate dead runs on its way to true says so, because a delivery that
    looked effortless in the receipt would teach the wrong lesson about what
    it cost."""
    scope = policy.scope_requirements(session, project.id)
    accepted = [r for r in scope if r.status != RequirementStatus.PROPOSED]
    rows = []
    for r in accepted:
        actual = policy.runs_spent_on(session, r.id)
        rows.append({
            "key": r.key, "statement": r.statement[:300], "status": r.status,
            "est_runs": r.est_runs, "actual_runs": actual,
            "failure_load": r.failure_load,
            "failed_before": r.failure_load > 0,
        })
    runs_total, cost_total = session.execute(
        select(func.count(Run.id), func.coalesce(func.sum(Run.cost_usd), 0.0))
        .where(Run.project_id == project.id)
    ).one()
    commitment = session.execute(
        select(Commitment).where(Commitment.project_id == project.id)
        .order_by(Commitment.created_at.desc()).limit(1)
    ).scalar_one_or_none()
    now = utcnow()
    receipt = {
        "requirements": rows,
        "met": len([r for r in rows if r["status"] == RequirementStatus.MET]),
        "cut": len([r for r in rows if r["status"] == RequirementStatus.CUT]),
        "runs_total": int(runs_total),
        "cost_usd": round(float(cost_total), 2),
        "duration_days": (now - project.created_at).days,
        "commitment": ({
            "deliver_by": commitment.deliver_by.isoformat(),
            "met_at": commitment.met_at.isoformat() if commitment.met_at else None,
            "kept": bool(commitment.met_at and commitment.met_at <= commitment.deliver_by),
        } if commitment is not None else None),
        "completed_at": now.isoformat(),
    }
    if shape.is_factory(project):
        # A factory's finish line is the hand-over, not the end: the receipt is
        # written exactly as Deliver's, and the project keeps running into its
        # first cycle of upkeep. Nothing in flight is revoked and nothing the
        # chairman is deciding is voided — the work did not stop.
        _hand_over_to_upkeep(session, project, receipt)
        revoked, voided = 0, 0
    else:
        project.status = ProjectStatus.COMPLETED
        project.status_reason = f"delivered: {receipt['met']} requirement(s) true"
        revoked = _revoke_running(session, project.id)
        voided = _void_pending_approvals(session, project.id, "the project was completed")

    lines = []
    for r in rows:
        history = (f"met after {r['failure_load']} failed run(s)" if
                   r["status"] == RequirementStatus.MET and r["failed_before"]
                   else "met clean" if r["status"] == RequirementStatus.MET
                   else f"cut ({r['failure_load']} failed run(s) first)"
                   if r["failed_before"] else "cut")
        est = f", est {r['est_runs']} vs {r['actual_runs']} actual" if r["est_runs"] else ""
        lines.append(f"{r['key']} — {history}{est}")
    from yaaf.core.models import Decision

    session.add(Decision(
        id=ids.new_id(ids.DECISION),
        project_id=project.id,
        by_user_id=by_user_id,
        subject=f"delivery receipt: {receipt['met']} true, {receipt['cut']} cut",
        body=(f"{how}\n\n" + "\n".join(lines)
              + f"\n\nTotals: {receipt['runs_total']} runs, "
                f"${receipt['cost_usd']:,.2f}, {receipt['duration_days']} days."
              + (f"\nCommitment {'KEPT' if receipt['commitment']['kept'] else 'missed'}: "
                 f"promised {receipt['commitment']['deliver_by'][:10]}."
                 if receipt["commitment"] else "")),
    ))
    return {"receipt": receipt, "revoked_runs": revoked, "voided_approvals": voided,
            "handed_over": shape.is_factory(project)}


def _hand_over_to_upkeep(session: Session, project: Project, receipt: dict) -> None:
    """Build → upkeep, once and one way. The build's requirements stay where
    they are as history (no cycle id, so no cycle counts them); cycle 1 opens
    now and R-00 reopens, so the CEO's first act in upkeep is the same as an
    Operate project's first act in any cycle: plan it — the standing promises
    above all."""
    from yaaf.core.models import FactoryPhase

    project.factory_phase = FactoryPhase.UPKEEP
    project.status_reason = (f"built: {receipt['met']} requirement(s) true; "
                             "now in upkeep")
    last = session.execute(
        select(func.max(Cycle.ordinal)).where(Cycle.project_id == project.id)
    ).scalar_one() or 0
    cycle = Cycle(id=ids.new_id(ids.CYCLE), project_id=project.id, ordinal=last + 1)
    session.add(cycle)
    session.flush()
    from yaaf.server import upkeep

    upkeep.write_promises(session, project, cycle)
    plan = policy.plan_requirement(session, project.id)
    if plan is not None and plan.status == RequirementStatus.MET:
        plan.status = RequirementStatus.PENDING
        plan.met_at = None
        plan.cycle_id = cycle.id
        policy.record_requirement_event(
            session, plan, RequirementStatus.PENDING, "platform",
            note="built and handed over; upkeep cycle 1 plans fresh",
            from_status=RequirementStatus.MET)
    notify(session, WAKE_CHANNEL, project.id)


@router.post("/projects/{project_id}/reopen", dependencies=[authority.STEER])
def reopen_project(project_id: str, session: Session = Depends(db)) -> dict:
    """Undo a completion, within REOPEN_DAYS. Completing is safe to automate
    only because it can be taken back: the project runs again, the CEO is told
    something is missing and to ask what, and it will not close itself again
    until scope has moved — a reopened delivery is not the same one twice."""
    project = _get_project(session, project_id)
    if project.status != ProjectStatus.COMPLETED:
        raise HTTPException(status_code=409, detail="only a completed project reopens")
    completed_at = session.execute(
        select(AuditLog.at).where(
            AuditLog.project_id == project.id,
            AuditLog.action.in_(("project.complete", "project.auto_complete")))
        .order_by(AuditLog.at.desc()).limit(1)
    ).scalar_one_or_none()
    if completed_at is not None:
        at = completed_at if completed_at.tzinfo else completed_at.replace(tzinfo=UTC)
        if utcnow() - at > timedelta(days=REOPEN_DAYS):
            raise HTTPException(
                status_code=409,
                detail=f"completed more than {REOPEN_DAYS} days ago; duplicate it to "
                       "carry on from where it stopped")
    # Reopening is a start like any other: the mailbox may have gone since.
    _refuse_without_mailbox(project)
    _refuse_without_coding_key(session, project)
    _refuse_past_a_wall(session, project)
    project.status = ProjectStatus.RUNNING
    project.status_reason = None
    from yaaf.core.models import Decision

    session.add(Decision(
        id=ids.new_id(ids.DECISION), project_id=project.id, by_user_id=_decider(project),
        subject="delivery reopened",
        body="Reopened by the chairman: something the delivery needs is still missing."))
    ceo = policy.ceo_of(session, project.id)
    if ceo is not None:
        session.add(Notice(
            id=ids.new_id(ids.NOTICE), project_id=project.id, agent_id=ceo.id,
            kind=NoticeKind.DELIVERY_REOPENED,
            body=("The chairman reopened this delivery after it completed: something is "
                  "still missing. Ask him in the boardroom what, then propose the "
                  "requirement that captures it. The project will not close itself "
                  "again until scope has moved.")))
    _audit(session, project.id, "project.reopen", "project", project.id, {})
    return {"id": project.id, "status": project.status}


@router.post("/projects/{project_id}/complete", dependencies=[authority.STEER])
def complete_project(project_id: str, session: Session = Depends(db)) -> dict:
    """The chairman confirms a delivery, now rather than when it would close
    itself (`complete_after_hours`; 0 leaves this button the only door).
    Refused with the same outstanding list the janitor checks, so the email
    and the refusal can never disagree."""
    from yaaf.server.janitor import delivery_outstanding

    project = _get_project(session, project_id)
    if not shape.ships_once(project):
        raise HTTPException(
            status_code=422,
            detail=("this Code Factory has already been built and handed over to "
                    "upkeep; it runs on cycles now." if shape.is_factory(project) else
                    "only a Deliver project completes: Explore is judged and stopped, "
                    "Operate finishes and starts again. A Code Factory completes its "
                    "build and carries on into upkeep."),
        )
    if project.status == ProjectStatus.COMPLETED:
        raise HTTPException(status_code=409, detail="already completed")
    outstanding = delivery_outstanding(session, project)
    if outstanding:
        raise HTTPException(
            status_code=409,
            detail="not everything is true yet — " + "; ".join(outstanding),
        )

    done = complete_delivery(session, project, by_user_id=_decider(project),
                             how="Confirmed complete by the chairman.")
    receipt, revoked, voided = done["receipt"], done["revoked_runs"], done["voided_approvals"]
    _audit(session, project.id, "project.complete", "project", project.id,
           {**receipt, "voided_approvals": voided})
    return {"id": project.id, "status": project.status, "receipt": receipt,
            "revoked_runs": revoked, "voided_approvals": voided}


class AgentPause(BaseModel):
    paused: bool


@router.post("/agents/{agent_id}/pause", dependencies=[authority.STEER])
def pause_agent(agent_id: str, body: AgentPause, session: Session = Depends(db)) -> dict:
    agent = session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="unknown agent")
    agent.status = "paused" if body.paused else "active"
    if body.paused:
        for run in session.execute(
            select(Run).where(Run.agent_id == agent.id, Run.status == RunStatus.RUNNING)
        ).scalars():
            run.token_revoked = True
    _audit(session, agent.project_id, "agent.pause", "agent", agent.id,
           {"paused": body.paused})
    return {"id": agent.id, "status": agent.status}


# ── boardroom ───────────────────────────────────────────────────────────────────


class BoardroomPost(BaseModel):
    body: str = Field(min_length=1, max_length=20_000)
    thread_id: str | None = None
    # One of an open ask's own options, picked with a click. 1 December 2026:
    # he clicked "Put it back to done" and the word rules read the line as a
    # hold ("leave it" is in the question's title), so the CEO asked him to say
    # "go". A pick among the CEO's own choices is a decision by construction.
    ask_id: str | None = None
    option: str | None = None


class ReadAs(BaseModel):
    label: str


@router.post("/projects/{project_id}/boardroom/messages/{message_id}/read_as",
             dependencies=[authority.STEER])
def boardroom_read_as(project_id: str, message_id: str, body: ReadAs,
                      session: Session = Depends(db)) -> dict:
    """His own reading of his own line, over the model's (yaaf.server.intent).
    "Order" lets the CEO act on it; anything else makes its reply talk only."""
    from yaaf.server import intent

    project = _get_project(session, project_id)
    message = session.get(Message, message_id)
    channel = session.get(Channel, message.channel_id) if message is not None else None
    if (message is None or message.project_id != project.id or channel is None
            or channel.kind != ChannelKind.BOARDROOM or not message.sender_user_id):
        raise HTTPException(status_code=404, detail="no message of yours by that id here")
    if body.label not in intent.LABELS:
        raise HTTPException(status_code=422, detail=(
            f"unknown reading '{body.label}' — one of {', '.join(intent.LABELS)}"))
    was = intent.stored(message)
    reading = intent.correct(message, body.label)
    _audit(session, project.id, "message.read_as", "message", message.id,
           {"was": was.label if was else None, "was_by": was.by if was else None,
            "now": reading.label})
    notify(session, WAKE_CHANNEL, project.id)
    return intent.label_line(reading)


@router.post("/projects/{project_id}/boardroom", dependencies=[authority.STEER])
def boardroom_post(
    project_id: str, body: BoardroomPost, session: Session = Depends(db)
) -> dict:
    project = _get_project(session, project_id)
    channel = session.execute(
        select(Channel).where(
            Channel.project_id == project.id, Channel.kind == ChannelKind.BOARDROOM
        )
    ).scalar_one()
    from yaaf.server import replies

    try:
        thread_id = replies.root_of(session, project.id, channel.id, body.thread_id)
    except replies.ThreadError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    # His answer to a question goes under the question.
    thread_id = thread_id or replies.question_answered(session, project.id, body.body)
    message = Message(
        id=ids.new_id(ids.MESSAGE),
        project_id=project.id,
        channel_id=channel.id,
        sender_user_id=_decider(project),
        thread_id=thread_id,
        body=body.body,
        created_at=utcnow(),
    )
    if body.ask_id is not None:
        _picked(session, project, message, body.ask_id, body.option)
    session.add(message)
    notify(session, WAKE_CHANNEL, project.id)
    # Whoever speaks has read the room up to what they said.
    unread.mark_boardroom_read(session, project, message.created_at)
    # Paused, nothing runs to answer him; the platform says why instead.
    paused.answer_while_paused(session, project, message)
    return {"id": message.id}


def _picked(session: Session, project: Project, message: Message, ask_id: str,
            option: str | None) -> None:
    """His click on one of an open ask's options: read as his approval, by him."""
    from yaaf.server import intent

    ask = session.get(Ask, ask_id)
    if ask is None or ask.project_id != project.id or ask.status != AskStatus.OPEN:
        raise HTTPException(status_code=409, detail="That question is no longer open.")
    if option is None or option not in (ask.options or []):
        raise HTTPException(status_code=422,
                            detail="Pick one of the question's own options, or write an answer.")
    intent.correct(message, "approval")


class BoardroomSeen(BaseModel):
    # The newest message the page actually showed, not "now": anything that
    # landed between that render and this call is still unread.
    until: datetime | None = None


@router.post("/projects/{project_id}/boardroom/seen", dependencies=[authority.READ])
def boardroom_seen(project_id: str, body: BoardroomSeen | None = None,
                   session: Session = Depends(db)) -> dict:
    """Move the reader's boardroom mark — the chat page calls this when its
    newest message is on screen. Per member; never moves backwards."""
    project = _get_project(session, project_id)
    marked = unread.mark_boardroom_read(session, project, body.until if body else None)
    return {"ok": marked, "boardroom_unread": unread.boardroom_unread(session, project)}


class RehearseIn(BaseModel):
    # The same object `POST /admin/projects` takes, or a whole setup file with
    # it under a `project` key. Nothing is created here — it is handed to a
    # throwaway process that builds its own database and throws it away.
    spec: dict
    days: int = Field(default=30, ge=1, le=90)
    usd_per_run: float | None = Field(default=None, ge=0)


#: The drill is CPU-bound and short (a few seconds). This is the wall it dies
#: at, so a pathological spec cannot pin a request worker.
REHEARSAL_TIMEOUT_S = 180


def _carry_library_roles(session: Session, spec: dict) -> dict:
    """Put a definition in the spec for every role it hires from this library.

    The drill builds its own throwaway database, so the live library is not
    there to hire from: a role resolves only if the spec carries it, or if the
    process happens to be sitting in a checkout with a `roles/` directory. The
    CLI usually is. The server never is — the image ships `yaaf/`, not
    `roles/` — so the dashboard's drill could not resolve a single library
    role, and every spec that hired one reported a project that would not
    start. That is the one verdict a fire drill must never get wrong.

    Definitions already carried win: a setup file describing a role this
    install has not got is exactly the case the carried copy exists for.
    """
    project = spec.get("project") if isinstance(spec.get("project"), dict) else spec
    if not isinstance(project, dict):
        return spec
    named = {project.get("ceo_role_slug") or "ceo"}
    named.update(team.get("role_slug") for team in (project.get("teams") or [])
                 if isinstance(team, dict) and team.get("role_slug"))
    # A spec asking for an independent read with no reader on its roster is
    # refused, and the refusal lists the reviewing roles it could hire. In the
    # drill those come from the drill's own library — which held only the roles
    # the spec named — so it told the chairman none were installed and to seed
    # a library that had nine. Carry the reviewers too, so it names them.
    constitution = project.get("constitution") if isinstance(project.get("constitution"),
                                                            dict) else {}
    if constitution.get("deliverable_review") == "independent_read":
        named.update(session.execute(
            select(Role.slug).where(Role.category == REVIEW_CATEGORY)).scalars())
    carried = [r for r in (spec.get("roles") or []) if isinstance(r, dict)]
    missing = named - {r.get("slug") for r in carried} - {None}
    if not missing:
        return spec
    out = list(carried)
    for slug in sorted(missing):
        role = session.execute(select(Role).where(Role.slug == slug)).scalar_one_or_none()
        if role is None:
            continue  # the drill reports it unresolved, which is the truth
        version = session.execute(
            select(RoleVersion)
            .where(RoleVersion.role_id == role.id)
            .order_by(RoleVersion.version.desc())
            .limit(1)
        ).scalar_one()
        out.append({
            "slug": role.slug,
            "name": role.name,
            "is_ceo_role": role.is_ceo_role,
            "category": role.category,
            "domains": role.domains or [],
            "description": version.description,
            "system_prompt": version.system_prompt,
            "model": version.model,
            "effort": version.effort,
            # Roles no longer own MCP servers; an old pinned version carrying
            # the key would 422 on the way into the drill's library.
            "tool_permissions": {k: v for k, v in (version.tool_permissions or {}).items()
                                 if k != "mcp_servers"},
            "secret_scopes": version.secret_scopes,
        })
    return {**spec, "roles": out}


@router.post("/rehearse", dependencies=[authority.SIGNED_IN])
def rehearse(body: RehearseIn, session: Session = Depends(db)) -> dict:
    """Run a spec as a project for nothing, and report what happened.

    **In a subprocess, always.** The drill re-points the process-global engine
    in :mod:`yaaf.core.db` at a throwaway SQLite file, and doing that inside
    the API process would re-point the *server* — every request after it would
    be answered from a scratch database. So the work happens in
    `python -m yaaf.rehearsal`, which owns its own globals and takes them to
    the grave. The drill also asserts its database is the file it created and
    refuses to start otherwise, so the isolation is checked at both ends.

    The spec travels on a temp file rather than argv: it can be tens of
    kilobytes, and a process list is not a place to put a chairman's goal.

    So does one more thing the child could not otherwise know: what this
    install already has wired. The drill has no live database on purpose, so
    left to itself it reports "Slack not exercised" identically whether a
    workspace is connected or not — and a chairman who had connected one was
    being told to go and attach it. This is the one place that holds both a
    live session and the drill, so it reads the facts here and hands them over
    as data. See :mod:`yaaf.rehearsal.install`.
    """
    import json as jsonlib
    import subprocess
    import sys
    import tempfile
    from pathlib import Path

    from yaaf.rehearsal import install as install_facts

    with tempfile.TemporaryDirectory(prefix="yaaf-rehearse-") as tmp:
        spec_path = Path(tmp) / "spec.json"
        spec_path.write_text(jsonlib.dumps(_carry_library_roles(session, body.spec)))
        argv = [sys.executable, "-m", "yaaf.rehearsal", str(spec_path),
                "--json", "--days", str(body.days)]
        try:
            install_path = Path(tmp) / "install.json"
            install_path.write_text(jsonlib.dumps(install_facts.collect(session)))
            argv += ["--install", str(install_path)]
        except Exception:  # pragma: no cover - the verdict is not worth a footnote
            # The wiring note is a courtesy; the drill's verdict is the product.
            # Without it the report says nothing either way about Slack, which
            # is what it said before this existed.
            log.warning("rehearsal: could not read this install's wiring",
                        exc_info=True)
        if body.usd_per_run:
            argv += ["--usd-per-run", str(body.usd_per_run)]
        # The child never reads this, because the drill points itself at the
        # file it creates — it is set anyway so that a future code path which
        # DID read it could not reach the live database by accident.
        env = {**os.environ, "YAAF_DATABASE_URL": f"sqlite:///{tmp}/unused.db"}
        try:
            done = subprocess.run(argv, capture_output=True, text=True,
                                  timeout=REHEARSAL_TIMEOUT_S, env=env, check=False)
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(
                status_code=504,
                detail=(f"the rehearsal did not finish within {REHEARSAL_TIMEOUT_S}s. "
                        "That is itself a finding — something in this spec does not "
                        "settle."),
            ) from exc
    if not done.stdout.strip():
        raise HTTPException(
            status_code=500,
            detail=f"the rehearsal produced nothing: {(done.stderr or '')[-500:]}")
    try:
        return jsonlib.loads(done.stdout)
    except ValueError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"the rehearsal produced unreadable output: {done.stdout[:300]}",
        ) from exc


class BriefingSeen(BaseModel):
    # The mark is normally "now", but a client that rendered a briefing a
    # moment ago should stamp the window IT showed rather than the instant the
    # button was pressed — otherwise anything that landed while the panel was
    # on screen is silently swallowed.
    until: datetime | None = None


@router.post("/projects/{project_id}/briefing/seen", dependencies=[authority.READ])
def briefing_seen(project_id: str, body: BriefingSeen | None = None,
                  session: Session = Depends(db)) -> dict:
    """Move the chairman's read mark for one project.

    Deliberately an explicit act, not a side effect of fetching the briefing:
    the desk polls, and a mark that moved on every poll would mean the window
    was always empty and "since you were last here" would never survive a tab
    left open. Nothing else in the system reads this column, so a wrong stamp
    costs one window of narrative and no governance.
    """
    project = _get_project(session, project_id)
    at = (body.until if body and body.until else None)
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    stamped = briefing.mark_read(session, project, at)
    return {"ok": stamped, "project_id": project.id,
            "last_briefed_at": (at or utcnow()).isoformat() if stamped else None}


class HealthAck(BaseModel):
    sig: str = Field(min_length=1, max_length=40)
    ack: bool = True


class SetupAction(BaseModel):
    action: Literal["skip", "unskip", "close", "reopen"]
    step: str | None = Field(default=None, max_length=64)  # "cred:<id>" for a promised credential


@router.post("/projects/{project_id}/setup", dependencies=[authority.STEER])
def setup_action(project_id: str, body: SetupAction, session: Session = Depends(db)) -> dict:
    """Skip or bring back one setup step, or close or reopen the checklist.
    Steering, not reading: the list is the project's, so putting it away puts
    it away for everyone who opens the project."""
    from yaaf.server import checklist

    project = _get_project(session, project_id)
    try:
        out = checklist.act(session, project, body.action, body.step, acting.user_id())
    except checklist.Refused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _audit(session, project.id, f"setup.{body.action}", "project", project.id,
           {"step": body.step} if body.step else None)
    return out


@router.post("/projects/{project_id}/health/ack", dependencies=[authority.READ])
def health_ack(project_id: str, body: HealthAck, session: Session = Depends(db)) -> dict:
    """Put one health-card suggestion away for the person reading — or, with
    `ack: false`, bring it back.

    Advice only. A finding with status `fail` is something broken, and hiding
    it would let the badge say "healthy" over a project that cannot run; it
    stays on the card until it is fixed. Per member, like the briefing's mark,
    so one reader tidying their card never silences anybody else's.

    Put-away findings that are no longer on the card are dropped on every
    write, so a finding that clears and later comes back is news again rather
    than something somebody decided about months ago.
    """
    from yaaf.server.api.observe import project_health
    from yaaf.server.briefing import reading_member

    project = _get_project(session, project_id)
    member = reading_member(session, project)
    if member is None:
        raise HTTPException(
            status_code=409,
            detail="Only a member of this project has a health card of their own to tidy.")
    current = {c["sig"]: c for c in project_health(project.id, session=session)["checks"]}
    check = current.get(body.sig)
    if body.ack:
        if check is None:
            raise HTTPException(
                status_code=404,
                detail="That finding is no longer on the card — it has cleared or changed.")
        if check["status"] != "warn":
            raise HTTPException(
                status_code=409,
                detail="Only a suggestion can be put away. A problem stays on the card "
                       "until it is fixed.")
    acks = {sig: ack for sig, ack in (member.health_acks or {}).items() if sig in current}
    if body.ack:
        acks[body.sig] = {"key": check["key"], "at": utcnow().isoformat()}
    else:
        acks.pop(body.sig, None)
    # A fresh dict, not an edit in place: a JSON column only notices assignment.
    member.health_acks = acks
    return {"ok": True, "sig": body.sig, "acked": body.ack}


# ── approvals, hypotheses, amendments, threads ─────────────────────────────────


class ApprovalDecision(BaseModel):
    approve: bool
    note: str = Field(default="", max_length=4000)
    # A brief only: his own wording, edited on the card before he confirmed.
    # Confirming the CEO's draft word for word is the usual case; fixing one
    # number on it should not take a round trip through the boardroom.
    brief: dict | None = None
    # A capacity request only: the number he is raising the dial to, when it is
    # not the one the CEO asked for.
    to: float | None = None


def _apply_decision(session: Session, approval: Approval, project: Project,
                    approve: bool, note: str, notice_body: str,
                    audit_detail: dict | None = None,
                    his_words: str | None = None) -> None:
    """ONE implementation of "an approval is decided": status, timestamps,
    the requester's wake notice, the audit row, the wake, and his note held
    for the CEO's answer. decide_approval and fulfill_need both land here, so
    decision semantics can never fork. `his_words` is the note as he typed it,
    when `note` carries a platform suffix as well."""
    from yaaf.server import chairman_notes

    approval.status = ApprovalStatus.APPROVED if approve else ApprovalStatus.DENIED
    approval.decided_at = utcnow()
    approval.decision_note = note
    approval.decided_by_user_id = _decider(project)
    held = chairman_notes.record(
        session, approval.project_id, "approval", approval.id,
        f"{'Approved' if approve else 'Declined'}: {approval.title}",
        note if his_words is None else his_words, user_id=approval.decided_by_user_id)
    if held is not None:
        notice_body += (f" Answer his note with note_answer(note_id='{held.id}'): one line "
                        "he reads under it, and whether it applies from now on.")
    session.add(
        Notice(
            id=ids.new_id(ids.NOTICE),
            project_id=approval.project_id,
            agent_id=approval.requested_by_agent_id,
            kind=NoticeKind.APPROVAL_DECIDED,
            body=notice_body,
        )
    )
    _audit(session, approval.project_id, "approval.decide", "approval", approval.id,
           {"approve": approve, **(audit_detail or {})})
    notify(session, WAKE_CHANNEL, approval.project_id)


class ApprovalExtend(BaseModel):
    days: int = Field(ge=1, le=30)
    reason: str = Field(min_length=3, max_length=500)


@router.post("/approvals/{approval_id}/extend", dependencies=[authority.STEER])
def extend_approval(
    approval_id: str, body: ApprovalExtend, session: Session = Depends(db)
) -> dict:
    """Move a pending approval's deadline out. For the receiver that could not
    reach the chairman — the clock should not run while nobody could see it.
    The nag re-arms so the new deadline gets its own chase."""
    approval = session.get(Approval, approval_id)
    if approval is None:
        raise HTTPException(status_code=404, detail="unknown approval")
    if approval.status != ApprovalStatus.PENDING:
        raise HTTPException(status_code=409, detail=f"approval already {approval.status}")
    now = utcnow()
    was = approval.expires_at
    approval.expires_at = max(approval.expires_at, now) + timedelta(days=body.days)
    approval.nag_sent_at = None
    _audit(session, approval.project_id, "approval.extend", "approval", approval.id,
           {"days": body.days, "reason": body.reason,
            "from": was.isoformat(), "to": approval.expires_at.isoformat()})
    return {"id": approval.id, "expires_at": approval.expires_at.isoformat()}


@router.post("/approvals/{approval_id}/decide", dependencies=[authority.STEER])
def decide_approval(
    approval_id: str, body: ApprovalDecision, session: Session = Depends(db)
) -> dict:
    approval = session.get(Approval, approval_id)
    if approval is None:
        raise HTTPException(status_code=404, detail="unknown approval")
    if approval.status != ApprovalStatus.PENDING:
        raise HTTPException(status_code=409, detail=f"approval already {approval.status}")
    project = session.get(Project, approval.project_id)
    if approval.kind == ApprovalKind.BRIEF:
        return _decide_brief(session, approval, project, body)
    if approval.kind == ApprovalKind.CAPACITY and approval.capacity:
        return _decide_capacity(session, approval, project, body)
    if approval.kind == ApprovalKind.TOOL_PERMISSION and approval.tool_permission:
        return _decide_tool_permission(session, approval, project, body)
    if approval.kind == ApprovalKind.RELEASE:
        from yaaf.server import releases

        _apply_decision(
            session, approval, project, body.approve, body.note,
            notice_body=(f"The chairman {'approved' if body.approve else 'refused'} "
                         f"'{approval.title}'" + (f": {body.note}" if body.note else ".")))
        release = releases.decided(session, project, approval, body.approve, body.note)
        return {"id": approval.id, "status": approval.status,
                "release": releases.view(release) if release else None}
    if approval.kind == ApprovalKind.ASSIST and approval.change:
        return _decide_change_assist(session, approval, project, body)
    if approval.kind == ApprovalKind.ASSIST and approval.flag:
        return _decide_flag_assist(session, approval, project, body)
    if body.approve and approval.kind == ApprovalKind.TOOL_REQUEST and approval.grant:
        # A one-call grant past a denied tool. Retired: a yes would let nothing
        # through (the gateway reads only the switch), and saying it did would
        # be the platform telling him and the agent something untrue.
        grant = approval.grant
        raise HTTPException(
            status_code=409,
            detail=f"One-call approvals are retired: {grant.get('source')}.{grant.get('tool')} "
                   "is denied, and a denied tool fails every time. To let it be called, allow "
                   "the tool in Settings → Data sources. Decline this one.")
    _apply_decision(
        session, approval, project, body.approve, body.note,
        notice_body=(f"Approval '{approval.title}' was "
                     f"{'APPROVED' if body.approve else 'DENIED'}"
                     + (f": {body.note}" if body.note else ".")),
    )
    out = {"id": approval.id, "status": approval.status}
    if body.approve and approval.kind == ApprovalKind.SPEND:
        session.flush()
        offer = policy.spend_precedent(session, project.id, effective(session, project.id))
        if offer is not None:
            out["offer"] = {**offer, "project_id": project.id}
    return out


def _decide_change_assist(session: Session, approval: Approval, project: Project,
                          body: ApprovalDecision) -> dict:
    """His yes on an assist that asks for his yes on a change IS that yes, on
    the commit he was asked about. A push since then is a commit he has not
    seen: the yes is recorded, the change is not approved, and both of them are
    told so rather than told it went through."""
    from yaaf.core.models import Change, ChangeStatus
    from yaaf.server import changes

    bound = approval.change or {}
    change = session.get(Change, bound.get("change_id"))
    approved_change, why = None, None
    if body.approve:
        if change is None or change.status not in (ChangeStatus.OPEN, ChangeStatus.READY):
            why = f"change #{bound.get('number')} is no longer open"
        elif change.head_sha != bound.get("sha"):
            why = (f"change #{change.number} has a newer commit than the one you were "
                   "asked about; approve that one on the Changes tab")
        else:
            approved_change = changes.chairman_approve(session, project, change)
    said = (f" Change #{bound.get('number')} is approved on commit {str(bound.get('sha'))[:7]}."
            if approved_change else f" Change #{bound.get('number')} is NOT approved: {why}."
            if body.approve else "")
    _apply_decision(
        session, approval, project, body.approve, body.note,
        notice_body=(f"Approval '{approval.title}' was "
                     f"{'APPROVED' if body.approve else 'DENIED'}"
                     + (f": {body.note}" if body.note else ".") + said),
        audit_detail={"change": bound, "change_approved": bool(approved_change)})
    return {"id": approval.id, "status": approval.status,
            "change": approved_change["change"] if approved_change else None,
            **({"change_not_approved": why} if why else {})}


def _decide_flag_assist(session: Session, approval: Approval, project: Project,
                        body: ApprovalDecision) -> dict:
    """His yes on an assist that asks him to answer a flag IS that answer —
    the same one the flag's own answer box gives, in his words or the
    request's."""
    from yaaf.server import flags as flag_lib

    flag = session.get(Flag, (approval.flag or {}).get("flag_id"))
    closed, why = False, None
    if body.approve:
        if flag is None or flag.status != FlagStatus.RAISED:
            why = "the flag is no longer waiting on an answer"
        else:
            flag_lib.acknowledge(session, project, flag,
                                 body.note or f"Yes, to: {approval.title[:300]}")
            _audit(session, flag.project_id, "flag.ack", "flag", flag.id,
                   {"kind": flag.kind, "status": flag.status, "via_approval": approval.id})
            closed = flag.status == FlagStatus.RESOLVED
    said = (" The flag is answered and closed." if closed
            else f" The flag is NOT answered: {why}." if body.approve and why else "")
    _apply_decision(
        session, approval, project, body.approve, body.note,
        notice_body=(f"Approval '{approval.title}' was "
                     f"{'APPROVED' if body.approve else 'DENIED'}"
                     + (f": {body.note}" if body.note else ".") + said),
        audit_detail={"flag": approval.flag, "flag_closed": closed})
    return {"id": approval.id, "status": approval.status, "flag_closed": closed,
            **({"flag_not_answered": why} if why else {})}


def _decide_brief(session: Session, approval: Approval, project: Project,
                  body: ApprovalDecision) -> dict:
    """Confirming a brief IS the change: the goal is replaced, the standing
    orders land in every agent's prompt, and the chat session restarts onto
    them. Declining changes nothing, and his note is what the CEO re-drafts from."""
    from yaaf.server import brief as briefs
    from yaaf.server.notify import boardroom_line

    if not body.approve:
        _apply_decision(session, approval, project, False, body.note,
                        notice_body=("The chairman did not confirm your draft of the brief"
                                     + (f": {body.note}" if body.note else ".")
                                     + " The brief in force is unchanged. If he told you "
                                     "what is wrong, re-draft from that."))
        return {"id": approval.id, "status": approval.status}
    draft = {**(approval.brief or {}), **(body.brief or {})}
    if "goal" not in draft:
        raise HTTPException(status_code=422, detail="This brief carries no text to apply.")
    edited = body.brief is not None and any(
        draft.get(k) != (approval.brief or {}).get(k)
        for k in ("goal", "standing_orders", "retired"))
    try:
        applied = briefs.apply(
            session, project, draft,
            how=("The chairman confirmed your brief"
                 + (", after editing it — read his wording, not your draft."
                    if edited else ".")))
    except briefs.BriefError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    approval.brief = {**draft, **applied}
    _apply_decision(session, approval, project, True, body.note,
                    notice_body="The brief is confirmed and in force"
                                + (f": {body.note}" if body.note else "."),
                    audit_detail={"edited": edited})
    boardroom_line(session, project.id,
                   "✅ Brief confirmed. Every agent works from it from its next run"
                   + (", with your edits" if edited else "") + ".")
    return {"id": approval.id, "status": approval.status, "brief": applied}


def _decide_capacity(session: Session, approval: Approval, project: Project,
                     body: ApprovalDecision) -> dict:
    """Approving a capacity request IS raising the dial, through the ordinary
    amendment path so it is versioned, audited and disclosed like every other
    rule change. Sixteen were approved before this and none moved anything."""
    from yaaf.server.notify import boardroom_line

    ask = approval.capacity or {}
    rule = ask["rule"]
    dial = ConstitutionDoc.model_fields[rule].title or rule
    if not body.approve:
        _apply_decision(session, approval, project, False, body.note,
                        notice_body=(f"The chairman kept “{dial}” where it is"
                                     + (f": {body.note}" if body.note else ".")
                                     + " Plan for the cap you have."))
        return {"id": approval.id, "status": approval.status}
    current = getattr(effective(session, project.id), rule)
    to = body.to if body.to is not None else ask["to"]
    if isinstance(current, int) and not isinstance(current, bool) and float(to).is_integer():
        to = int(to)
    if to <= current:
        # He raised it himself while this waited, or chose a number at or below
        # today's. Saying yes moves nothing down: lowering a dial is an amendment
        # he makes on purpose, never the side effect of approving a raise.
        moved = f"“{dial}” is already {current:g}, so nothing changed."
    else:
        _amend(project.id, AmendmentIn(
            reason=f"Approved the CEO's capacity request: {approval.title}"[:500],
            changes={rule: to}), session, his_words=False)
        moved = f"“{dial}” is now {to:g} (was {current:g}), in force now."
    edited = body.to is not None and float(body.to) != float(ask["to"])
    _apply_decision(session, approval, project, True, body.note,
                    notice_body=(f"The chairman approved your capacity request. {moved}"
                                 + (f" He chose {to:g}, not the {ask['to']:g} you asked "
                                    "for." if edited else "")
                                 + (f" His note: {body.note}" if body.note else "")),
                    audit_detail={"rule": rule, "from": current, "to": to,
                                  "edited": edited})
    boardroom_line(session, project.id, f"📈 {moved}")
    return {"id": approval.id, "status": approval.status, "rule": rule, "to": to}


def _decide_tool_permission(session: Session, approval: Approval, project: Project,
                            body: ApprovalDecision) -> dict:
    """Approving the CEO's request IS moving the tool — through the same
    function his own tick uses, recorded as his decision. Declining moves
    nothing; the tool stays exactly where it was while the request waited."""
    from yaaf.server import datasource_tools
    from yaaf.server.notify import boardroom_line

    ask = approval.tool_permission or {}
    named = f"{ask.get('source')}.{ask.get('tool')}"
    actor = acting.current()
    if body.approve and actor is not None and (actor.via or "").startswith("mcp:"):
        # The request was written by a model; a yes must not be too. His own
        # Claude reads the CEO's case as the CEO wrote it, and a permission is
        # the one thing here a persuasive paragraph must not be able to move.
        raise HTTPException(
            status_code=403,
            detail=f"Allowing or denying {named} is decided by a person, in the "
                   "dashboard (Inbox, or Settings → Data sources) — not through a model "
                   "client. Declining it here is fine.")
    if not body.approve:
        _apply_decision(session, approval, project, False, body.note,
                        notice_body=(f"The chairman left {named} "
                                     f"{str(ask.get('from', '')).upper()}"
                                     + (f": {body.note}" if body.note else ".")
                                     + " Plan around it as it is."))
        return {"id": approval.id, "status": approval.status}
    try:
        moved = datasource_tools.set_permission(
            session, project, ask["source"], ask["tool"], ask["to"], decided_by="approval",
            user_id=acting.user_id())
    except LookupError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"{exc} any more, so there is nothing to allow or deny — decline it.",
        ) from exc
    state = "allowed" if ask["to"] == ToolPermission.ALLOW else "denied"
    _audit(session, project.id, "data_source.permission", "data_source", ask["source"],
           {**moved, "approval_id": approval.id})
    _apply_decision(session, approval, project, True, body.note,
                    notice_body=(f"The chairman approved your request: {named} is now "
                                 f"{state.upper()} for every agent given {ask['source']}, "
                                 "in force on the next call."
                                 + (f" His note: {body.note}" if body.note else "")),
                    audit_detail={"source": ask["source"], "tool": ask["tool"],
                                  "from": moved["from"], "to": moved["to"]})
    boardroom_line(session, project.id, f"🔧 {named} is now {state}.")
    return {"id": approval.id, "status": approval.status, **moved}


@router.get("/projects/{project_id}/accounts", dependencies=[authority.READ])
def list_accounts(project_id: str, session: Session = Depends(db)) -> list[dict]:
    """The account registry: everything the project answers to out in the
    world. Record-only by decision — winding down is the CEO's call while the
    project runs, and the chairman's reading when he stops it for good."""
    from yaaf.core.models import Account

    _get_project(session, project_id)
    rows = session.execute(
        select(Account).where(Account.project_id == project_id)
        .order_by(Account.created_at)
    ).scalars()
    return [{"id": a.id, "service": a.service, "username": a.username,
             "owner": a.owner, "credential_name": a.credential_name,
             "url": a.url, "requirement_id": a.requirement_id, "note": a.note,
             "created_at": a.created_at.isoformat()} for a in rows]


class AgentSchedule(BaseModel):
    # "HH:MM" in the constitution's timezone, or null to clear.
    daily_at: str | None = Field(default=None, pattern="^([01]?\\d|2[0-3]):[0-5]\\d$")


@router.patch("/agents/{agent_id}/schedule", dependencies=[authority.STEER])
def set_agent_schedule(
    agent_id: str, body: AgentSchedule, session: Session = Depends(db)
) -> dict:
    """A per-agent daily wake — the CEO's standup generalized to any agent
    (stage E). Fires through the same heartbeat dedup and wake-rate brakes;
    every firing is still a paid model call, which is why it is the
    chairman's to set."""
    agent = session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="unknown agent")
    was = agent.daily_at
    agent.daily_at = body.daily_at
    _audit(session, agent.project_id, "agent.schedule", "agent", agent.id,
           {"name": agent.name, "was": was, "now": body.daily_at})
    return {"id": agent.id, "name": agent.name, "daily_at": agent.daily_at}


class AgentSeat(BaseModel):
    # Each field the body names is set; null puts the seat back on its role's.
    # A field the body leaves out is left as it is, so changing the model does
    # not quietly drop an effort somebody chose for this seat last month.
    model: str | None = Field(default=None, max_length=128)
    effort: str | None = Field(default=None, pattern=_EFFORT_PATTERN)
    harness: str | None = Field(default=None, max_length=32)


@router.patch("/agents/{agent_id}/seat", dependencies=[authority.STEER])
def set_agent_seat(agent_id: str, body: AgentSeat, session: Session = Depends(db)) -> dict:
    """What one person runs on — model, effort, harness — after the project
    exists. Creation, add-team and a clone were the only doors onto a seat's
    overrides, so moving one agent off a model meant a new role version for the
    whole team, or a new team.

    The same check every other seat door runs (`refuse_unrunnable_seats`), so a
    seat cannot be moved onto a model its project does not pay for, a harness
    that cannot withhold what its role withholds, or an effort the model does
    not take. A run already in flight keeps what it was leased on; the seat
    changes from its next run."""
    agent = session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="unknown agent")
    named = body.model_fields_set
    if not named:
        raise HTTPException(status_code=422, detail="nothing to change: name a model, "
                                                    "an effort or a harness")
    model = (body.model or "").strip() or None
    if "model" in named and model and (bad := catalog.valid_ref(model)):
        raise HTTPException(status_code=422, detail=f"{agent.name}'s model: {bad}")
    was = {"model": agent.model_override, "effort": agent.effort_override,
           "harness": agent.harness_override}
    if "model" in named:
        agent.model_override = model
    if "effort" in named:
        agent.effort_override = body.effort
    if "harness" in named:
        # A harness's old name is still understood, and never stored again.
        agent.harness_override = canonical_harness((body.harness or "").strip() or None)
    session.flush()
    refuse_unrunnable_seats(session, _get_project(session, agent.project_id), [agent])
    now = {"model": agent.model_override, "effort": agent.effort_override,
           "harness": agent.harness_override}
    _audit(session, agent.project_id, "agent.seat", "agent", agent.id,
           {"name": agent.name, "was": was, "now": now})
    return {"id": agent.id, "name": agent.name, **now}


@router.post("/agents/{agent_id}/seat/check", dependencies=[authority.STEER])
def check_agent_seat(agent_id: str, body: AgentSeat, session: Session = Depends(db)) -> dict:
    """What `set_agent_seat` would say to this move, said before it is made —
    every problem, not only the first, and the efforts the seat could take.
    The seat dialog asks as the choice changes, so the credential, the price
    and the search backend a move needs are all in view before Save, and Save
    is one motion. Nothing is changed."""
    from yaaf.server.seat_checks import seat_problems

    agent = session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="unknown agent")
    named = body.model_fields_set
    model = (body.model or "").strip() or None
    if "model" in named and model and (bad := catalog.valid_ref(model)):
        return {"problems": [{"kind": "model", "text": bad}], "efforts": list(catalog.EFFORTS),
                "effort_fit": None}
    was = (agent.model_override, agent.effort_override, agent.harness_override)
    with session.no_autoflush:
        try:
            if "model" in named:
                agent.model_override = model
            if "effort" in named:
                agent.effort_override = body.effort
            if "harness" in named:
                agent.harness_override = canonical_harness((body.harness or "").strip() or None)
            found = seat_problems(session, _get_project(session, agent.project_id), agent)
        finally:
            agent.model_override, agent.effort_override, agent.harness_override = was
    return {"problems": [p._asdict() for p in found.problems], "efforts": list(found.efforts),
            "effort_fit": found.fit}


class NeedFulfillIn(BaseModel):
    secret_name: str = Field(min_length=2, max_length=120)
    value: str = Field(min_length=1)
    roles: list[str] = Field(min_length=1)
    note: str = Field(default="", max_length=4000)
    # "I need a Google service account" is one of the needs agents actually
    # file, and the answer to it is a file. Set this and `value` is base64 of
    # its bytes; the granted roles get the path. Pass "" to have it named here.
    filename: str | None = Field(default=None, max_length=120)


@router.post("/approvals/{approval_id}/fulfill", dependencies=[authority.STEER])
def fulfill_need(
    approval_id: str, body: NeedFulfillIn, session: Session = Depends(db)
) -> dict:
    """One motion: store the credential, scope the roles, approve the need.

    The needs loop's whole point — 'I need AWS, give me a key' should cost the
    chairman one form, not a form plus a settings hunt plus remembering to
    answer the approval. The stored value never appears anywhere again; the
    CEO is told the env-var name and who received it."""
    approval = session.get(Approval, approval_id)
    if approval is None:
        raise HTTPException(status_code=404, detail="unknown approval")
    if approval.kind != "tool_request":
        raise HTTPException(status_code=422,
                            detail="only a need (kind=tool_request) is fulfillable "
                                   "with a credential; decide other kinds normally")
    if approval.status != ApprovalStatus.PENDING:
        raise HTTPException(status_code=409, detail=f"approval already {approval.status}")
    try:
        policy.check_roles_on_project(session, approval.project_id, body.roles)
    except policy.Refusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    project = _get_project(session, approval.project_id)
    # The hint MUST be the runner's own mapping — a second normalization once
    # announced a variable that did not exist.
    env_var = env_var_name(body.secret_name)
    if is_reserved(env_var):
        raise HTTPException(
            status_code=422,
            detail=f"'{body.secret_name}' would be injected as {env_var}, and YAAF_* "
                   "belongs to the platform inside a sandbox. Pick another name")
    filename = None
    if body.filename is not None:
        try:
            body_bytes = credential_files.decode(body.value)
            filename = credential_files.check_filename(
                body.filename.strip()
                or credential_files.default_filename(env_var, body_bytes))
        except credential_files.BadCredentialFile as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    elif credential_files.looks_like_a_file(body.value):
        raise HTTPException(
            status_code=422,
            detail=f"'{body.secret_name}' looks like the contents of a file, not a "
                   "value. Send it as a file credential (set `filename`) and the roles "
                   "receive the path to it, which is what the tooling expects")
    secret = _upsert_project_secret(
        session, project.id, body.secret_name, body.value, body.roles, filename=filename)
    holds = (f"the environment variable {env_var}, which holds the PATH of a file the "
             f"platform writes into their sandbox ({filename})" if filename
             else f"the environment variable {env_var}")
    _apply_decision(
        session, approval, project, True,
        (body.note or "fulfilled") + f" [credential: {secret.name}]",
        notice_body=(f"Your need '{approval.title}' was FULFILLED: the credential "
                     f"'{secret.name}' now reaches roles {', '.join(body.roles)} as "
                     f"{holds} on their next run."
                     + (f" His note: {body.note}" if body.note else "")),
        audit_detail={"fulfilled": True, "secret_name": secret.name,
                      "roles": body.roles, "filename": filename},
        his_words=body.note,
    )
    return {"id": approval.id, "status": approval.status,
            "secret_name": secret.name, "env_var_hint": env_var,
            "filename": secret.filename, "roles": body.roles}


class HypothesisExtend(BaseModel):
    new_kill_date: datetime
    reason: str = Field(min_length=10)


@router.post("/hypotheses/{hypothesis_id}/extend", dependencies=[authority.STEER])
def extend_hypothesis(
    hypothesis_id: str, body: HypothesisExtend, session: Session = Depends(db)
) -> dict:
    row = session.get(Hypothesis, hypothesis_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown hypothesis")
    if row.extended_once:
        raise HTTPException(
            status_code=409,
            detail="a hypothesis is extended at most once; after that it dies or is replaced",
        )
    if body.new_kill_date <= utcnow():
        raise HTTPException(status_code=422, detail="new_kill_date must be in the future")
    row.kill_date = body.new_kill_date
    row.status = HypothesisStatus.ACTIVE
    row.extended_once = True
    row.extension_reason = body.reason
    # Stored and shown to nobody, until now: the CEO is the one running the bet.
    _his_words(session, _get_project(session, row.project_id), "hypothesis", row.id,
               f"Extended the bet to {body.new_kill_date:%Y-%m-%d}: {row.statement[:200]}",
               body.reason)
    # Unblock tasks the expiry froze.
    for task in session.execute(
        select(Task).where(Task.hypothesis_id == row.id, Task.status == "blocked")
    ).scalars():
        if task.blocked_reason == "hypothesis_expired":
            task.status = "ready"
            task.blocked_reason = None
            policy.record_task_event(session, task, "ready", "user:chairman",
                                     note="hypothesis extended", from_status="blocked")
    _audit(session, row.project_id, "hypothesis.extend", "hypothesis", row.id,
           {"new_kill_date": body.new_kill_date.isoformat(), "reason": body.reason})
    notify(session, WAKE_CHANNEL, row.project_id)
    return {"id": row.id, "kill_date": row.kill_date.isoformat(), "extended_once": True}


class AmendmentIn(BaseModel):
    reason: str = Field(min_length=10)
    changes: dict



@router.get("/constitution/schema", dependencies=[authority.SIGNED_IN])
def constitution_schema() -> list[dict]:
    """Every rule the constitution holds, described well enough to render an
    editor from. Derived from the model itself, so a field added to
    ConstitutionDoc is editable the moment it exists — the settings page used to
    carry its own list of six, and the rules a stuck project actually needs to
    change were not on it."""
    schema = ConstitutionDoc.model_json_schema()
    fields = []
    for key, spec in schema["properties"].items():
        # `str | None` fields arrive as anyOf; the real type is the non-null arm.
        arms = spec.get("anyOf") or [spec]
        typed = next((a for a in arms if a.get("type") != "null"), arms[0])
        group = spec.get("group", "Other")
        theme = GROUP_THEMES.get(group, "Other")
        fields.append({
            "key": key,
            "label": spec.get("title") or key.replace("_", " "),
            "help": spec.get("description", ""),
            "group": group,
            # The tab this rule sits under. Groups are the taxonomy; themes are
            # the navigation, and both are decided here so the editor never
            # keeps a list of its own to go stale. The rank rides along because
            # declaration order puts work discipline first, and the tab a stuck
            # project opens is Money.
            "theme": theme,
            "theme_rank": THEME_ORDER.index(theme) if theme in THEME_ORDER else len(THEME_ORDER),
            "type": typed.get("type", "string"),
            "minimum": typed.get("minimum", typed.get("exclusiveMinimum")),
            "maximum": typed.get("maximum", typed.get("exclusiveMaximum")),
            "choices": spec.get("choices"),
            # What the rule would be if nobody had touched it — the editor
            # marks anything that differs, so "what is this project actually
            # running under" is a glance instead of a diff against the docs.
            "default": spec.get("default"),
        })
    return fields


# ── overruns: the conversation after a budget turns out to be wrong ─────────────


class OverrunDecision(BaseModel):
    """Carry on, hold the line, or change the work.

    `new_budget` lets the decision and the correction be one motion, because
    "fine, carry on at that level" and "and here is the budget that reflects
    it" are the same thought, and splitting them across two screens is how a
    budget stays wrong for another month.
    """

    outcome: str = Field(pattern="^(continue|hold|revise)$")
    note: str = Field(min_length=1, max_length=4000)
    new_budget: float | None = Field(default=None, ge=0)


@router.get("/projects/{project_id}/overruns", dependencies=[authority.READ])
def list_overruns(project_id: str, session: Session = Depends(db)) -> dict:
    """Every month that went past its plan, newest first, with the platform's
    breakdown, the CEO's account and your decision — the whole conversation in
    one place, which is what makes the budget converge rather than drift."""
    from yaaf.core.models import BudgetOverrun

    project = _get_project(session, project_id)
    rows = session.execute(
        select(BudgetOverrun).where(BudgetOverrun.project_id == project.id)
        .order_by(BudgetOverrun.period.desc())
    ).scalars().all()
    return {"overruns": [{
        "id": o.id,
        "period": o.period.date().isoformat(),
        "unit": o.unit,
        "budget": o.budget,
        "spent": o.final_spent if o.final_spent is not None else o.spent_at_crossing,
        "over_by": round((o.final_spent or o.spent_at_crossing) - o.budget, 2),
        "crossed_at": o.crossed_at.isoformat(),
        "breakdown": o.breakdown,
        "ceo_account": o.ceo_account,
        "accounted_at": o.accounted_at.isoformat() if o.accounted_at else None,
        "outcome": o.outcome,
        "chairman_note": o.chairman_note,
        "decided_at": o.decided_at.isoformat() if o.decided_at else None,
    } for o in rows]}


@router.post("/overruns/{overrun_id}/decide", dependencies=[authority.STEER])
def decide_overrun(
    overrun_id: str, body: OverrunDecision, session: Session = Depends(db)
) -> dict:
    """Rule on a month that went over, and correct the budget while you are here."""
    from yaaf.core.models import BudgetOverrun, OverrunOutcome

    overrun = session.get(BudgetOverrun, overrun_id)
    if overrun is None:
        raise HTTPException(status_code=404, detail="no such overrun")
    if overrun.outcome != OverrunOutcome.PENDING:
        raise HTTPException(
            status_code=409,
            detail=f"that overrun is already decided ({overrun.outcome}).")
    project = _get_project(session, overrun.project_id)
    overrun.outcome = body.outcome
    overrun.chairman_note = body.note.strip()
    overrun.decided_at = utcnow()
    overrun.decided_by_user_id = _decider(project)
    _his_words(session, project, "overrun", overrun.id,
               f"Ruled {body.outcome} on the {overrun.period:%B} overrun", body.note)

    raised = None
    if body.new_budget is not None:
        # Through the ordinary amendment path, so it is audited, versioned and
        # disclosed to the CEO like every other rule change. A budget moved by
        # a side door is a budget the CEO cannot see move.
        key = ("monthly_usd_cap" if project.billing_mode == "api_key"
               else "monthly_token_cap")
        amendment = AmendmentIn(
            reason=f"After the {overrun.period:%B} overrun: {body.note.strip()[:300]}",
            changes={key: body.new_budget},
        )
        raised = _amend(project.id, amendment, session, his_words=False)

    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=project.id, actor="chairman",
        action="overrun.decided", entity="budget_overrun", entity_id=overrun.id,
        detail={"outcome": body.outcome, "new_budget": body.new_budget,
                "note": overrun.chairman_note[:500]},
    ))
    _notice_ceo(
        session, project.id, NoticeKind.BUDGET_WARNING,
        f"The chairman ruled on the {overrun.period:%B} overrun: "
        f"{body.outcome.upper()}.\n\n{overrun.chairman_note}\n\n"
        + ("The budget moved with it — plan against the new number."
           if body.new_budget is not None else
           "The budget is unchanged. Plan against it as it stands."),
    )
    return {"id": overrun.id, "outcome": overrun.outcome,
            "budget_amended": raised is not None}


@router.get("/projects/{project_id}/budget-advice", dependencies=[authority.READ])
def budget_advice(project_id: str, session: Session = Depends(db)) -> dict:
    """What the settled months say the budget should be.

    The learning half: "over time we learn what the actual cost is and we
    adjust the budgets accordingly". Sized to the worst normal month rather
    than the average one, and widened by stakes — a budget exists to cover the
    month you would not want to be caught short in.
    """
    from yaaf.server import budget as budget_lib

    project = _get_project(session, project_id)
    cons = effective(session, project.id)
    advice = budget_lib.proposed_budget(session, project, cons)
    if advice is None:
        return {"known": False,
                "why": "no settled month has finished yet, so there is nothing "
                       "measured to size a budget from."}
    return {"known": True, **advice}


# ── measurement windows: funding a question instead of arguing about it ─────────


class SpendWindowIn(BaseModel):
    """What the chairman funds. The question is required, because a window
    without one is a larger cap with extra steps."""

    question: str = Field(min_length=10, max_length=2000)
    allowance: float = Field(gt=0)
    days: float = Field(gt=0, le=365)
    checkpoint_hours: float = Field(default=168.0, gt=0)


class SpendWindowPatch(BaseModel):
    """Adjusting along the way — the chairman's own condition for agreeing to
    this. Every field optional; every change appended to `adjustments`."""

    allowance: float | None = Field(default=None, gt=0)
    extend_days: float | None = Field(default=None)
    checkpoint_hours: float | None = Field(default=None, gt=0)
    reason: str = Field(min_length=1, max_length=2000)


@router.post("/projects/{project_id}/spend-window", dependencies=[authority.STEER])
def open_spend_window(
    project_id: str, body: SpendWindowIn, session: Session = Depends(db)
) -> dict:
    """Fund a period to find out what something costs.

    The chairman's, not the CEO's — it is his money and his appetite, and the
    absence of any way to express that appetite is what produced three
    contradictory estimates in two hours. The CEO can ask for one in the
    boardroom; only this route opens it.
    """
    from yaaf.core.models import SpendWindow, SpendWindowStatus
    from yaaf.server import spendwindow

    project = _get_project(session, project_id)
    if spendwindow.open_window(session, project.id) is not None:
        raise HTTPException(
            status_code=409,
            detail="A measurement window is already open on this project. Two "
                   "overlapping answers to 'what does this cost' is the state this "
                   "replaces — adjust the open one or stop it first.",
        )
    now = utcnow()
    window = SpendWindow(
        id=ids.new_id(ids.SPEND_WINDOW),
        project_id=project.id,
        question=body.question.strip(),
        allowance=body.allowance,
        unit="usd" if project.billing_mode == "api_key" else "tokens",
        started_at=now,
        ends_at=now + timedelta(days=body.days),
        checkpoint_hours=body.checkpoint_hours,
        status=SpendWindowStatus.OPEN,
        opened_by_user_id=_decider(project),
        adjustments=[],
    )
    session.add(window)
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=project.id, actor="chairman",
        action="spend_window.opened", entity="spend_window", entity_id=window.id,
        detail={"allowance": body.allowance, "days": body.days,
                "question": window.question[:500]},
    ))
    _notice_ceo(
        session, project.id, NoticeKind.BUDGET_WARNING,
        f"The chairman funded a measurement window: {window.allowance:,.0f} "
        f"{window.unit} over {body.days:g} days, to answer — {window.question}\n\n"
        "This is not a bigger cap. It is a question he is paying to have "
        "ANSWERED, and the platform writes the answer from the ledger when it "
        "closes; you do not. Until then: do the work the mandate asks for at the "
        "pace it deserves rather than the pace that feels safe, and when he asks "
        "what it will cost, show him the measured days so far and say plainly "
        "what is still unknown. A confident estimate you cannot support is the "
        "thing this window exists to stop.",
    )
    session.flush()
    return {"id": window.id, "ends_at": window.ends_at.isoformat(),
            "allowance": window.allowance, "unit": window.unit}


@router.patch("/projects/{project_id}/spend-window", dependencies=[authority.STEER])
def adjust_spend_window(
    project_id: str, body: SpendWindowPatch, session: Session = Depends(db)
) -> dict:
    """Change the allowance, the end date or the checkpoint, mid-flight.

    "As long as we can adjust along the way based on our findings" was the
    condition attached to funding one of these at all, so the adjustment is a
    first-class verb rather than a delete-and-recreate — and every one lands on
    the record, because an adjustable number nobody can audit is not a budget.
    """
    from yaaf.server import spendwindow

    project = _get_project(session, project_id)
    window = spendwindow.open_window(session, project.id)
    if window is None:
        raise HTTPException(status_code=404, detail="no measurement window is open")
    before = {"allowance": window.allowance, "ends_at": window.ends_at.isoformat(),
              "checkpoint_hours": window.checkpoint_hours}
    if body.allowance is not None:
        window.allowance = body.allowance
    if body.extend_days is not None:
        window.ends_at = window.ends_at + timedelta(days=body.extend_days)
    if body.checkpoint_hours is not None:
        window.checkpoint_hours = body.checkpoint_hours
    entry = {
        "at": utcnow().isoformat(), "reason": body.reason.strip(),
        "from": before,
        "to": {"allowance": window.allowance, "ends_at": window.ends_at.isoformat(),
               "checkpoint_hours": window.checkpoint_hours},
    }
    window.adjustments = [*(window.adjustments or []), entry]
    _his_words(session, project, "spend_window", window.id,
               "Adjusted the measurement window", body.reason)
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=project.id, actor="chairman",
        action="spend_window.adjusted", entity="spend_window", entity_id=window.id,
        detail=entry,
    ))
    _notice_ceo(
        session, project.id, NoticeKind.BUDGET_WARNING,
        f"The chairman adjusted the measurement window. Reason: {entry['reason']}\n\n"
        f"It now allows {window.allowance:,.0f} {window.unit} and ends "
        f"{window.ends_at:%Y-%m-%d}. The question it is answering has not changed.",
    )
    return {"id": window.id, "adjustments": len(window.adjustments), **entry["to"]}


@router.post("/projects/{project_id}/spend-window/stop", dependencies=[authority.STEER])
def stop_spend_window(project_id: str, session: Session = Depends(db)) -> dict:
    """End it early. The findings are still written — a window stopped on day
    four measured four days, and four measured days beat any estimate."""
    from yaaf.core.models import SpendWindowStatus
    from yaaf.server import spendwindow

    project = _get_project(session, project_id)
    window = spendwindow.open_window(session, project.id)
    if window is None:
        raise HTTPException(status_code=404, detail="no measurement window is open")
    spendwindow.close(session, window, "the chairman ended it early",
                      status=SpendWindowStatus.STOPPED)
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=project.id, actor="chairman",
        action="spend_window.stopped", entity="spend_window", entity_id=window.id,
        detail=window.findings or {},
    ))
    return {"id": window.id, "findings": window.findings}


@router.get("/projects/{project_id}/spend-window", dependencies=[authority.READ])
def read_spend_window(project_id: str, session: Session = Depends(db)) -> dict:
    """The live window and where it stands, or the last one that closed."""
    from yaaf.core.models import SpendWindow
    from yaaf.server import spendwindow

    project = _get_project(session, project_id)
    window = spendwindow.open_window(session, project.id)
    if window is not None:
        return {"open": True, **spendwindow.progress(session, window),
                "adjustments": window.adjustments or []}
    last = session.execute(
        select(SpendWindow).where(SpendWindow.project_id == project.id)
        .order_by(SpendWindow.created_at.desc()).limit(1)
    ).scalars().first()
    if last is None:
        return {"open": False, "window": None}
    return {"open": False, "window": {
        "id": last.id, "question": last.question, "status": last.status,
        "closed_at": last.closed_at.isoformat() if last.closed_at else None,
        "close_reason": last.close_reason, "findings": last.findings,
        "adjustments": last.adjustments or []}}


def _apply_craft_lift(session: Session, project_id: str, cons: ConstitutionDoc) -> list[str]:
    """Re-hire the producing seats after `stakes` moved, and say whose.

    Without this the dial is a dial only at creation: amending `stakes` to
    `high` changed the budget headroom and the tone of one paragraph and left
    every seat on whatever the shared library said — which is the exact
    complaint the rule was written to answer, one door along.

    It only ever raises, and it only touches a seat carrying no override at
    all. A NULL override is the platform's own "nobody has said anything about
    this seat"; anything else was either the chairman's answer or an earlier
    lift's, and neither is this amendment's to overwrite. That also makes it
    one-way: lowering `stakes` again does not demote, because the stamp on the
    row is no longer distinguishable from a choice somebody made.
    """
    if cons.stakes != "high":
        return []
    lifted = []
    rows = session.execute(
        select(Agent, Role.slug, RoleVersion)
        .join(Team, Team.id == Agent.team_id)
        .join(RoleVersion, RoleVersion.id == Team.role_version_id)
        .join(Role, Role.id == RoleVersion.role_id)
        .where(Agent.project_id == project_id, Agent.kind != AgentKind.CEO)
    ).all()
    for agent, slug, version in rows:
        if agent.model_override or agent.effort_override:
            continue
        model, effort = _craft_lift(session, slug, version, cons)
        if model or effort:
            agent.model_override = model
            agent.effort_override = effort
            lifted.append(agent.name)
    return sorted(lifted)


@router.post("/projects/{project_id}/amendments", dependencies=[authority.STEER])
def amend_constitution(
    project_id: str, body: AmendmentIn, session: Session = Depends(db)
) -> dict:
    return _amend(project_id, body, session, his_words=True)


def _amend(project_id: str, body: AmendmentIn, session: Session, *,
           his_words: bool) -> dict:
    """`his_words=False` for an amendment the platform writes the reason of —
    approving a capacity request, ruling on an overrun — where his own note is
    recorded on that decision instead, so it is said once."""
    project = _get_project(session, project_id)
    # A rule may not be amended into a state the roster cannot keep. Creation
    # refuses this; amendment is the other door onto the same rule, and a rule
    # that holds at one door and not the other is a rule the chairman can set
    # and then watch do nothing. There is no route that removes a team, so the
    # roster only ever grows — which is why this is the last door to close.
    if (body.changes.get("deliverable_review") == "independent_read"
            and not _read_is_impossible(session, project.id)):
        _refuse_without_review_seat(session, _project_role_slugs(session, project.id))
    try:
        amendments = propose_amendment(
            session, project.id, _decider(project), body.reason, body.changes,
        )
    except Exception as exc:  # invalid overlay
        raise HTTPException(status_code=422, detail=f"invalid amendment: {exc}") from exc
    if not amendments:
        raise HTTPException(status_code=422, detail="the amendment changes nothing")
    if his_words:
        _his_words(session, project, "amendment", amendments[0].id,
                   f"Changed {', '.join(sorted(body.changes))}", body.reason)
    applied_now = amendments  # nothing waits; the split existed for the cooling-off
    for amendment in amendments:
        _audit(session, project.id, "constitution.amend", "amendment", amendment.id,
               {"changes": amendment.changes,
                "effective_at": amendment.effective_at.isoformat(),
                "applied_now": True})
        # The audit row is now the whole accountability story, so it is also
        # worth an operator log line: the rulebook moving is not a routine edit.
        log.warning("constitution amended: project=%s changes=%s reason=%s",
                    project.slug, amendment.changes, amendment.reason)
    if shape.is_factory(project) and shape.runs_on_cycles(project):
        # The upkeep promises are these rules written down; rewrite them now.
        from yaaf.server import upkeep

        upkeep.write_promises(session, project, policy.current_cycle(session, project.id))
    # Disclosed in this call, since it is in force in this call.
    ceo = policy.ceo_of(session, project.id)
    for amendment in applied_now:
        if ceo is not None:
            session.add(Notice(
                id=ids.new_id(ids.NOTICE), project_id=project.id, agent_id=ceo.id,
                kind=NoticeKind.CONSTITUTION_AMENDED,
                body=(f"The chairman amended the constitution (reason: {amendment.reason}). "
                      f"Changes now in force: {amendment.changes}. Plan accordingly."),
            ))
    # `stakes` is the one amended rule that changes the roster rather than a
    # number, so it has to be applied here too — the dial reads as live on the
    # Settings screen and bought nothing after creation.
    lifted = _apply_craft_lift(session, project.id, effective(session, project.id))

    # Name the fields rather than a category: a note that lists what you just
    # changed cannot go stale the way a note about which bucket it fell in did.
    # In the settings page's own words: this note is the toast he reads there.
    changed_now = sorted({rule_label(k) for a in applied_now for k in a.changes})
    note_parts = [f"In force NOW: {'; '.join(changed_now)}."]
    if lifted:
        note_parts.append(
            f"Re-hired on a stronger model or deeper reasoning: {', '.join(lifted)}.")
    return {
        "amendments": [
            {"id": a.id, "effective_at": a.effective_at.isoformat(), "applied_now": True}
            for a in amendments
        ],
        "note": " ".join(note_parts) + " Everything is disclosed to the CEO.",
    }


class BriefRead(BaseModel):
    goal: str = Field(min_length=10, max_length=20_000)
    billing_secret_id: str | None = None


@router.post("/brief/bar", dependencies=[authority.SIGNED_IN])
def read_the_bar(body: BriefRead, session: Session = Depends(db)) -> dict:
    """How good the work has to be, read from a brief that has no project yet.

    The form asks this once, when the chairman leaves the brief, and shows the
    answer as one line with the phrase it rests on. Read on the credential he
    chose so the call is paid by what will pay the project; the cost is one
    Fast-model call, about a cent, and is not booked to a project that does not
    exist yet. Where no model can be called the word rules answer, labelled.
    """
    secret = session.get(Secret, body.billing_secret_id) if body.billing_secret_id else None
    if secret is not None and (secret.kind != "billing" or secret.hidden_at is not None):
        # Not `assigned_credential`: that locks the row, and this holds it
        # across a model call. The same two refusals, without the lock.
        raise HTTPException(status_code=422, detail="that credential cannot pay for a reading")
    reading = bar_reading.read_brief(session, body.goal, secret)
    return {**reading.as_dict(), "rules": bar_reading.settle(reading)}


@router.post("/projects/{project_id}/job-budget/keep", dependencies=[authority.STEER])
def keep_monthly_budget(project_id: str, session: Session = Depends(db)) -> dict:
    """Answer the job-budget row with "keep": this finishing project stays on
    its monthly budget, on purpose. Switching is an ordinary amendment; keeping
    changes no rule, so it is recorded, and the row stays away for good."""
    from yaaf.core.constitution import has_job_budget

    project = _get_project(session, project_id)
    if has_job_budget(effective(session, project.id).model_dump()):
        raise HTTPException(status_code=409,
                            detail="This project already has a budget for the whole job.")
    _audit(session, project.id, "job_budget.keep", "project", project.id, {})
    return {"ok": True}


@router.post("/projects/{project_id}/upkeep-budget/keep", dependencies=[authority.STEER])
def keep_job_budget_in_upkeep(project_id: str, session: Session = Depends(db)) -> dict:
    """Answer the upkeep-budget row with "keep": this kept project stays on the
    budget for the whole job — a fixed pot for its upkeep too — on purpose."""
    _get_project(session, project_id)
    _audit(session, project_id, "upkeep_budget.keep", "project", project_id, {})
    return {"ok": True}


@router.post("/projects/{project_id}/tempo/keep", dependencies=[authority.STEER])
def keep_tempo(project_id: str, session: Session = Depends(db)) -> dict:
    """Answer the pace row with "keep": this pace on this rhythm is on purpose.

    The other answer, switching, is an ordinary amendment. Keeping changes no
    rule, so there is nothing to amend; it is recorded instead, and the row
    stays away for every chair until the cycle or the pace moves.
    """
    from yaaf.core.constitution import tempo_name

    project = _get_project(session, project_id)
    rules = effective(session, project.id).model_dump()
    tempo = tempo_name(rules)
    if tempo is None:
        raise HTTPException(status_code=409,
                            detail="This project's pace is set rule by rule, not by a card, "
                                   "so there is no pace to keep.")
    _audit(session, project.id, "tempo.keep", "project", project.id,
           {"cycle_frequency": rules["cycle_frequency"], "tempo": tempo})
    return {"ok": True, "tempo": tempo, "cycle_frequency": rules["cycle_frequency"]}


def _amendment_status(a: Amendment) -> str:
    if a.applied_constitution_id:
        return "applied"
    if a.cancelled_at:
        return "cancelled"
    return "pending"


@router.get("/projects/{project_id}/amendments", dependencies=[authority.READ])
def list_amendments(project_id: str, session: Session = Depends(db)) -> list[dict]:
    project = _get_project(session, project_id)
    rows = session.execute(
        select(Amendment)
        .where(Amendment.project_id == project.id)
        .order_by(Amendment.created_at.desc())
    ).scalars()
    return [
        {
            "id": a.id,
            "reason": a.reason,
            "changes": a.changes,
            "status": _amendment_status(a),
            "proposed_at": a.created_at.isoformat(),
            "effective_at": a.effective_at.isoformat(),
            "disclosed": a.disclosed_at is not None,
        }
        for a in rows
    ]


@router.post("/amendments/{amendment_id}/cancel", dependencies=[authority.STEER])
def cancel_amendment(amendment_id: str, session: Session = Depends(db)) -> dict:
    """Cancels an amendment that has not landed yet. New amendments take effect
    the moment they are saved, so nothing reaches this any more — it stays for
    the ones written while the cooling-off still existed, which are the only
    rows that can still be pending. To undo a change that is already in force,
    amend it back."""
    row = session.get(Amendment, amendment_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown amendment")
    if _amendment_status(row) != "pending":
        raise HTTPException(
            status_code=409, detail=f"amendment is {_amendment_status(row)}, not pending"
        )
    row.cancelled_at = utcnow()
    _audit(session, row.project_id, "constitution.amendment_cancel", "amendment", row.id)
    return {"id": row.id, "status": "cancelled"}


@router.post("/threads/{message_id}/unfreeze", dependencies=[authority.STEER])
def unfreeze_thread(message_id: str, session: Session = Depends(db)) -> dict:
    root = session.get(Message, message_id)
    if root is None:
        raise HTTPException(status_code=404, detail="unknown message")
    root.frozen_at = None
    _audit(session, root.project_id, "thread.unfreeze", "message", root.id)
    return {"thread_id": root.id, "frozen": False}


# ── evidence spot-audit & secrets ──────────────────────────────────────────────


class EvidenceAudit(BaseModel):
    ok: bool
    note: str = Field(default="", max_length=4000)


def _notice_ceo(session: Session, project_id: str, kind: str, body: str) -> None:
    ceo = policy.ceo_of(session, project_id)
    if ceo is not None:
        session.add(
            Notice(id=ids.new_id(ids.NOTICE), project_id=project_id, agent_id=ceo.id,
                   kind=kind, body=body)
        )


def _his_words(session: Session, project: Project, kind: str, source_id: str,
               about: str, text: str | None) -> None:
    """What he typed on this door: said in the boardroom as his, and held until
    the CEO answers it. A notice alone was read by whichever lane got there
    first and was gone after a day; the boardroom is the record every lane of
    the CEO reads. `chairman_notes.DOORS` names every route that calls this."""
    from yaaf.server import chairman_notes

    chairman_notes.record(session, project.id, kind, source_id, about, text,
                          user_id=_decider(project))


@router.post("/evidence/{evidence_id}/audit", dependencies=[authority.STEER])
def audit_evidence(
    evidence_id: str, body: EvidenceAudit, session: Session = Depends(db)
) -> dict:
    row = session.get(Evidence, evidence_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown evidence")
    row.verification = VerificationStatus.VERIFIED if body.ok else VerificationStatus.FAILED
    row.verifier_notes = ((row.verifier_notes or "") + f"\n[chairman audit] {body.note}").strip()
    _his_words(session, _get_project(session, row.project_id), "evidence", row.id,
               f"{'Passed' if body.ok else 'Failed'} the evidence: {row.description[:200]}",
               body.note)
    _audit(session, row.project_id, "evidence.audit", "evidence", row.id, {"ok": body.ok})
    if not body.ok:
        _notice_ceo(
            session, row.project_id, NoticeKind.AUDIT_FAILED,
            f"A chairman spot-audit FAILED evidence '{row.description[:120]}' "
            f"(by {row.created_by_agent_id or 'connector'}). That agent's evidence stream "
            "is suspect: re-verify its recent claims before trusting them in planning.",
        )
    return {"id": row.id, "verification": row.verification}


class TaskAudit(BaseModel):
    ok: bool
    note: str = Field(default="", max_length=4000)


@router.post("/tasks/{task_id}/audit", dependencies=[authority.STEER])
def audit_task(task_id: str, body: TaskAudit, session: Session = Depends(db)) -> dict:
    """Completions join the spot-audit sample alongside evidence rows: LLM
    reviewers approve nearly everything, so the chairman's verdict is recorded
    on the task itself."""
    row = session.get(Task, task_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown task")
    if row.status != TaskStatus.DONE:
        raise HTTPException(status_code=409, detail="only completed tasks can be audited")
    row.audit_status = "passed" if body.ok else "failed"
    row.audit_note = body.note or None
    _his_words(session, _get_project(session, row.project_id), "task", row.id,
               f"{'Passed' if body.ok else 'Failed'} the completion of {row.title[:200]}",
               body.note)
    _audit(session, row.project_id, "task.audit", "task", row.id, {"ok": body.ok})
    if not body.ok:
        _notice_ceo(
            session, row.project_id, NoticeKind.AUDIT_FAILED,
            f"A chairman spot-audit FAILED the completion of '{row.title[:120]}' "
            f"(completed by {row.claimed_by_agent_id}). Its claimed result does not hold; "
            "treat that agent's completions as suspect and re-check what depended on this.",
        )
    return {"id": row.id, "audit_status": row.audit_status}


class HeadsUpAck(BaseModel):
    note: str = Field(default="", max_length=4000)


@router.post("/heads_up/{heads_up_id}/ack", dependencies=[authority.STEER])
def acknowledge_heads_up(heads_up_id: str, body: HeadsUpAck,
                         session: Session = Depends(db)) -> dict:
    """He saw it. Nothing was waiting on this, so nothing moves but the CEO's
    knowledge that he did — and his note, if he wrote one, held for an answer.

    Opening a heads-up in the Inbox notes it: it asked for nothing, so reading
    it was the whole of his part, and a "Noted" button was one more click per
    message he had asked to receive. A reply can follow on a heads-up already
    noted — it carries the note, and nothing else changes."""
    from yaaf.core.models import HeadsUp
    from yaaf.server import chairman_notes
    from yaaf.server import heads_up as heads

    row = session.get(HeadsUp, heads_up_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown heads-up")
    if row.acknowledged_at is not None and not body.note.strip():
        raise HTTPException(status_code=409, detail="already noted")
    if row.acknowledged_at is None:
        heads.acknowledge(session, row)
    held = chairman_notes.record(session, row.project_id, "heads_up", row.id,
                                 f"Noted: {row.title}", body.note,
                                 user_id=_decider(_get_project(session, row.project_id)))
    if held is not None:
        # Only a note is worth a wake. A bare "seen" rides the next run.
        _notice_ceo(session, row.project_id, NoticeKind.HEADS_UP_NOTED,
                    f"The chairman noted your heads-up '{row.title}' and wrote: "
                    f"{held.body} Answer it with note_answer(note_id='{held.id}').")
    return heads.row(row, chairman_notes.row(held) if held else None)


class FlagAck(BaseModel):
    note: str = Field(default="", max_length=4000)


@router.post("/flags/{flag_id}/ack", dependencies=[authority.STEER])
def acknowledge_flag(flag_id: str, body: FlagAck, session: Session = Depends(db)) -> dict:
    """The chairman answering a flag the CEO raised.

    Until this existed the only flag-mutating route on the whole platform was
    the CEO's own `POST /agent/flags/raise`. The chairman's desk drew every
    raised flag under "needs you" with nothing to press, and the kinds nothing
    auto-resolves stayed there for good.

    Only a RAISED flag can be acknowledged. An OPEN one is news the CEO has not
    brought him yet — the count of those is the whole reason the mechanism is
    trustworthy, so letting it be cleared from here would let a chairman quietly
    absolve a CEO of speaking. That is a 409, not a silent no-op.
    """
    from yaaf.server import flags as flag_lib

    flag = session.get(Flag, flag_id)
    if flag is None:
        raise HTTPException(status_code=404, detail="unknown flag")
    if flag.status != FlagStatus.RAISED:
        raise HTTPException(
            status_code=409,
            detail=(f"only a raised flag can be acknowledged; this one is {flag.status}. "
                    "An open flag is the CEO's to raise in the boardroom first."),
        )
    project = session.get(Project, flag.project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="unknown project")
    from yaaf.server import chairman_notes

    flag_lib.acknowledge(session, project, flag, body.note)
    _audit(session, flag.project_id, "flag.ack", "flag", flag.id,
           {"kind": flag.kind, "status": flag.status})
    held = chairman_notes.record(session, flag.project_id, "flag", flag.id,
                                 f"Noted: {flag.summary[:300]}", body.note,
                                 user_id=_decider(project))
    _notice_ceo(
        session, flag.project_id, NoticeKind.FLAG_ACKNOWLEDGED,
        f"The chairman answered the {flag.kind.replace('_', ' ')} flag you raised"
        + (f": {flag.acknowledgement}" if flag.acknowledgement else " and said nothing further.")
        + (" It is closed." if flag.status == FlagStatus.RESOLVED else
           " The condition is still true, so the flag stays open — what closes it is the "
           "arithmetic turning, not this.")
        + (f" Answer his note with note_answer(note_id='{held.id}')." if held else ""),
    )
    return {"id": flag.id, "status": flag.status,
            "acknowledged_at": flag.acknowledged_at.isoformat()}


class AuditSampleDecision(BaseModel):
    ok: bool
    note: str = Field(default="", max_length=4000)


@router.post("/audit_samples/{sample_id}/decide", dependencies=[authority.STEER])
def decide_audit_sample(
    sample_id: str, body: AuditSampleDecision, session: Session = Depends(db)
) -> dict:
    """The chairman's verdict on a drawn sample. Failing one lands on the
    task's audit fields and in the CEO's next pack — the same disclosure path
    as every other governance event. Passing one is recorded and life goes on.
    An expired sample takes no verdict: the moment passed, and pretending
    otherwise would make the coverage line lie."""
    row = session.get(AuditSample, sample_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown audit sample")
    if row.status != AuditSampleStatus.PENDING:
        raise HTTPException(
            status_code=409,
            detail=f"this sample is {row.status}; only a pending one takes a verdict.",
        )
    task = session.get(Task, row.task_id)
    row.status = AuditSampleStatus.PASSED if body.ok else AuditSampleStatus.FAILED
    row.decided_at = utcnow()
    row.note = body.note or None
    _his_words(session, _get_project(session, row.project_id), "audit_sample", row.id,
               f"{'Passed' if body.ok else 'Failed'} the sampled close of "
               f"{task.title[:200] if task is not None else 'a task'}", body.note)
    if task is not None:
        task.audit_status = "passed" if body.ok else "failed"
        task.audit_note = body.note or None
        if not body.ok:
            _notice_ceo(
                session, row.project_id, NoticeKind.AUDIT_FAILED,
                f"The chairman audited a sampled close and it FAILED: "
                f"'{task.title[:200]}'. His note: {body.note[:1000] or '(none)'}\n"
                "The task stays done — sampling never reopens work by itself — but "
                "this is on the record, it will be on the next review, and a pattern "
                "of failed samples is how a project loses the benefit of the doubt.",
            )
    _audit(session, row.project_id, "audit_sample.decide", "audit_sample", row.id,
           {"task_id": row.task_id, "ok": body.ok})
    return {"id": row.id, "status": row.status}


# ── requirements: the chairman owns scope ───────────────────────────────────────


@router.get("/projects/{project_id}/requirements", dependencies=[authority.READ])
def list_requirements(project_id: str, session: Session = Depends(db)) -> list[dict]:
    project = _get_project(session, project_id)
    edges = list(session.execute(
        select(RequirementEdge).where(RequirementEdge.project_id == project.id)
    ).scalars())
    blocked_by: dict[str, list[str]] = {}
    for edge in edges:
        blocked_by.setdefault(edge.to_requirement_id, []).append(edge.from_requirement_id)
    rows = session.execute(
        select(Requirement)
        .where(Requirement.project_id == project.id)
        .order_by(Requirement.stage, Requirement.key)
    ).scalars()
    return [
        {
            "id": r.id, "key": r.key, "statement": r.statement, "meta": r.meta,
            "status": r.status,
            "stage": r.stage, "acceptance_test": r.acceptance_test,
            "est_runs": r.est_runs, "actual_runs": r.actual_runs,
            "failure_load": r.failure_load,
            "depends_on": blocked_by.get(r.id, []),
            "proposed_by_agent_id": r.proposed_by_agent_id,
            "accepted_at": r.accepted_at.isoformat() if r.accepted_at else None,
            "met_at": r.met_at.isoformat() if r.met_at else None,
            "check_output": r.check_output,
            "cut_reason": r.cut_reason,
        }
        for r in rows
    ]


class RequirementDecision(BaseModel):
    stage: int | None = Field(default=None, ge=1, le=50)
    note: str = Field(default="", max_length=4000)


# ── apply helpers: one mutation, two hands ─────────────────────────────────────
#
# Each scope verb has exactly one implementation, called by the chairman's
# route here and — when the constitution's authority dial grants the verb —
# by the CEO's self-exercise route in the agent API. The actor string keeps
# the record honest about whose hand moved; `notify` is False when the CEO
# acted itself (a notice telling the CEO what the CEO just did is noise —
# the chairman's digest carries it instead). Every helper raises
# policy.Refusal; the admin routes translate to HTTPException, the agent
# route lets it count as a refusal like any other.


def apply_accept(session: Session, project: Project, row: Requirement, actor: str,
                 stage: int | None, note: str, by_user: str | None,
                 notify: bool = True) -> dict:
    policy.check_requirement_accept(row)
    from_status = row.status
    row.status = RequirementStatus.PENDING
    row.accepted_by_user_id = by_user
    row.accepted_at = utcnow()
    if stage is not None:
        row.stage = stage
    policy.record_requirement_event(session, row, RequirementStatus.PENDING, actor,
                                    note=note or None, from_status=from_status)
    _audit(session, row.project_id, "requirement.accept", "requirement", row.id,
           {"key": row.key, "stage": row.stage, "actor": actor})
    if notify:
        _notice_ceo(
            session, row.project_id, NoticeKind.GOAL_CHANGED,
            f"The chairman ACCEPTED {row.key} into scope: {row.statement[:400]}\n"
            f"Stage {row.stage}. It is now something you may create work for, and it "
            "counts toward what has to be true before this project is finished.",
        )
    return {"id": row.id, "key": row.key, "status": row.status, "stage": row.stage}


def apply_cut(session: Session, project: Project, row: Requirement, actor: str,
              reason: str, notify: bool = True) -> dict:
    policy.check_requirement_cut(row)
    from_status = row.status
    row.status = RequirementStatus.CUT
    row.cut_reason = reason
    row.cut_at = utcnow()
    policy.record_requirement_event(session, row, RequirementStatus.CUT, actor,
                                    note=reason, from_status=from_status)
    _audit(session, row.project_id, "requirement.cut", "requirement", row.id,
           {"key": row.key, "reason": reason, "actor": actor})
    if notify:
        _notice_ceo(
            session, row.project_id, NoticeKind.GOAL_CHANGED,
            f"The chairman CUT {row.key} from scope: {row.statement[:300]}\n"
            f"His reason: {reason[:1000]}\nStop work on it. Anything that depended on "
            "it is now unblocked — a cut requirement counts as settled, not as pending "
            "forever.",
        )
    return {"id": row.id, "key": row.key, "status": row.status}


def apply_reopen(session: Session, project: Project, row: Requirement, actor: str,
                 reason: str, notify: bool = True) -> dict:
    policy.check_requirement_reopen(row)
    from_status = row.status
    row.status = RequirementStatus.PENDING
    row.met_at = None
    row.met_by_run_id = None
    row.check_output = None
    row.cut_reason = None
    row.cut_at = None
    policy.record_requirement_event(session, row, RequirementStatus.PENDING, actor,
                                    note=f"reopened: {reason[:500]}",
                                    from_status=from_status)
    _audit(session, row.project_id, "requirement.reopen", "requirement", row.id,
           {"key": row.key, "was": from_status, "reason": reason, "actor": actor})
    if notify:
        _notice_ceo(
            session, row.project_id, NoticeKind.GOAL_CHANGED,
            f"{row.key} was REOPENED (it was {from_status}): {row.statement[:300]}\n"
            f"Reason: {reason[:800]}\nIt is scope again — its stage reopened with it, "
            "so plan for it before anything staged later.",
        )
    return {"id": row.id, "key": row.key, "status": row.status, "was": from_status}


def apply_restage(session: Session, project: Project, row: Requirement, actor: str,
                  stage: int, reason: str, notify: bool = True) -> dict:
    policy.check_requirement_restage(row)
    was = row.stage
    if stage == was:
        raise policy.Refusal(f"{row.key} is already in stage {was}.", status_code=409)
    row.stage = stage
    policy.record_requirement_event(
        session, row, row.status, actor,
        note=f"restaged {was} → {stage}: {reason[:500]}", from_status=row.status)
    _audit(session, row.project_id, "requirement.restage", "requirement", row.id,
           {"key": row.key, "from_stage": was, "to_stage": stage,
            "reason": reason, "actor": actor})
    if notify:
        _notice_ceo(
            session, row.project_id, NoticeKind.GOAL_CHANGED,
            f"{row.key} moved from stage {was} to stage {stage}: {reason[:800]}\n"
            "The open stage is derived, so the order of work may just have changed — "
            "re-read the plan before creating tasks.",
        )
    return {"id": row.id, "key": row.key, "stage": row.stage, "was": was}


def apply_reestimate(session: Session, project: Project, row: Requirement, actor: str,
                     est_runs: int, reason: str, notify: bool = True) -> dict:
    policy.check_requirement_reestimate(row)
    was = row.est_runs
    if row.est_runs_first is None:
        row.est_runs_first = was
    row.est_runs = est_runs
    policy.record_requirement_event(
        session, row, row.status, actor,
        note=f"reestimated {was} → {est_runs} runs: {reason[:500]}",
        from_status=row.status)
    _audit(session, row.project_id, "requirement.reestimate", "requirement", row.id,
           {"key": row.key, "from_est": was, "to_est": est_runs,
            "first_est": row.est_runs_first, "reason": reason, "actor": actor})
    if notify:
        _notice_ceo(
            session, row.project_id, NoticeKind.GOAL_CHANGED,
            f"{row.key} is now estimated at {est_runs} runs (was {was}): "
            f"{reason[:800]}\nThe plan arithmetic reads the new number; the bias "
            "ratio still scores the original.",
        )
    return {"id": row.id, "key": row.key, "est_runs": row.est_runs,
            "est_runs_first": row.est_runs_first, "was": was}


def apply_reword(session: Session, project: Project, row: Requirement, actor: str,
                 statement: str, reason: str, notify: bool = True) -> dict:
    if row.status in policy.CLOSED_REQUIREMENT_STATUSES:
        raise policy.Refusal(
            f"{row.key} is {row.status}; settled scope is history. Add a new "
            "requirement instead of editing what already happened.",
            status_code=409,
        )
    old = row.statement
    row.statement = statement.strip()
    policy.record_requirement_event(
        session, row, row.status, actor,
        note=f"reworded: {reason[:500]}", from_status=row.status)
    _audit(session, project.id, "requirement.reword", "requirement", row.id,
           {"key": row.key, "reason": reason, "actor": actor})
    if notify:
        _notice_ceo(
            session, project.id, NoticeKind.GOAL_CHANGED,
            f"The chairman REWORDED {row.key}.\nWas: {old[:300]}\nIs now: "
            f"{row.statement[:300]}\nHis reason: {reason[:500]}\nThe key, estimate "
            "and history are unchanged — read the new wording before working it.",
        )
    return {"id": row.id, "key": row.key, "statement": row.statement}


def apply_verdict(session: Session, project: Project, row: Requirement, actor: str,
                  ok: bool, note: str, notify: bool = True) -> dict:
    if row.status != RequirementStatus.CHECKING:
        raise policy.Refusal(
            f"{row.key} is {row.status}; only a requirement awaiting a verdict can "
            "take one.",
            status_code=409,
        )
    note = (note or "").strip()
    # A rejection with no reason is a dead end: everything downstream — what the
    # CEO rebuilds, and whether already-accepted stages have to be redone — is
    # read from this note and nothing else.
    if not ok and not note:
        raise policy.Refusal(
            "A rejection needs a reason. Everything that happens next is built from it: "
            "the CEO decides what to rebuild, and whether stages already accepted have "
            "to be redone, by reading this and nothing else. 'Not met' on its own is a "
            "dead end.",
            status_code=422,
        )
    from_status = row.status
    if ok:
        row.status = RequirementStatus.MET
        row.met_at = utcnow()
        row.check_output = note or "observable confirmed"
        policy.record_requirement_event(session, row, RequirementStatus.MET, actor,
                                        note=note or None, from_status=from_status)
    else:
        row.status = RequirementStatus.IN_PROGRESS
        row.failure_load += 1
        # On the requirement, not only in a notice: a notice is consumed by the
        # first run that reads it and is then gone, but the reason a deliverable
        # was rejected has to still be there on the tenth run of the rework, and
        # on the chairman's own screen next to the thing he rejected.
        row.check_output = f"{policy.VERDICT_REJECTED}{note}"[:policy.VERDICT_NOTE_CAP]
        policy.record_requirement_event(session, row, RequirementStatus.IN_PROGRESS,
                                        actor, note=note, from_status=from_status)
        if notify:
            _notice_ceo(
                session, row.project_id, NoticeKind.AUDIT_FAILED,
                f"The chairman looked at {row.key} and it does NOT hold. This is what he "
                f"said, in full:\n\n{note}\n\n"
                f"{row.key} is back in progress and you may create work for it right now — "
                "nothing is blocking you and nothing is waiting on him. Before you do, work "
                "through his words in this order:\n"
                f"1. What does {row.key} itself have to rebuild to meet them?\n"
                "2. Do requirements you already settled have to be redone? Defects usually "
                "surface at the last deliverable and are made further upstream — if what he "
                "says invalidates an earlier stage, that stage is wrong too. Settled scope "
                "is history here: a met requirement cannot be reopened or reworded by "
                "anyone. Propose a NEW requirement at that earlier stage instead. The moment "
                "he accepts it the open stage drops back to it by itself, and the later "
                "stages freeze until it settles — which is the correct order to rebuild in.\n"
                "3. Then create the work, and say in the boardroom what you concluded at "
                "steps 1 and 2 so he can see the shape of the rebuild before it runs.\n"
                f"Only he can change what {row.key} asks for. If his words move the bar "
                "rather than the work, say so in the boardroom rather than quietly building "
                "to a different one.",
            )
    _audit(session, row.project_id, "requirement.verdict", "requirement", row.id,
           {"key": row.key, "ok": ok, "actor": actor})
    return {"id": row.id, "key": row.key, "status": row.status}


def apply_edge_remove(session: Session, project: Project, actor: str,
                      from_requirement_id: str, to_requirement_id: str,
                      reason: str, notify: bool = True) -> dict:
    edge = session.execute(
        select(RequirementEdge).where(
            RequirementEdge.from_requirement_id == from_requirement_id,
            RequirementEdge.to_requirement_id == to_requirement_id,
        )
    ).scalar_one_or_none()
    if edge is None:
        raise policy.Refusal("no such dependency edge", status_code=404)
    source = session.get(Requirement, edge.from_requirement_id)
    target = session.get(Requirement, edge.to_requirement_id)
    session.delete(edge)
    _audit(session, edge.project_id, "requirement.unsequence", "requirement",
           target.id if target else edge.to_requirement_id,
           {"from": source.key if source else edge.from_requirement_id,
            "to": target.key if target else edge.to_requirement_id,
            "reason": reason, "actor": actor})
    if notify:
        _notice_ceo(
            session, edge.project_id, NoticeKind.GOAL_CHANGED,
            f"The dependency {source.key if source else '?'} → "
            f"{target.key if target else '?'} was removed: {reason[:800]}\n"
            f"{target.key if target else 'The blocked requirement'} no longer waits "
            "for it.",
        )
    return {"removed": True,
            "from": source.key if source else None, "to": target.key if target else None}


@router.post("/requirements/{requirement_id}/accept", dependencies=[authority.STEER])
def accept_requirement(
    requirement_id: str, body: RequirementDecision, session: Session = Depends(db)
) -> dict:
    """Scope becomes scope here — or, under `plan_authority: ceo`, through the
    CEO's own hand in the agent API; both run this same apply helper.

    Under the default dial the CEO proposes and only the chairman accepts:
    remaining ÷ velocity is a number about the CEO's work, and a CEO that could
    accept its own requirements would own both sides of its own scoreboard.
    The dial is the chairman's to set, and turning it is an amendment on the
    record — authority is granted, never seized.
    """
    row = session.get(Requirement, requirement_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown requirement")
    project = _get_project(session, row.project_id)
    try:
        out = apply_accept(session, project, row,
                           acting.stamp(),
                           body.stage, body.note, _decider(project))
        _his_words(session, project, "requirement", row.id,
                   f"Accepted {row.key}: {row.statement[:200]}", body.note)
        return out
    except policy.Refusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


class RequirementCut(BaseModel):
    reason: str = Field(min_length=5, max_length=4000)


@router.post("/requirements/{requirement_id}/cut", dependencies=[authority.STEER])
def cut_requirement(
    requirement_id: str, body: RequirementCut, session: Session = Depends(db)
) -> dict:
    """Cutting is how a date is met when the work will not fit. It is the
    chairman's lever, never the CEO's — the party being measured does not get
    to shrink the thing it is measured against."""
    row = session.get(Requirement, requirement_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown requirement")
    project = _get_project(session, row.project_id)
    try:
        out = apply_cut(session, project, row,
                        acting.stamp(), body.reason)
        _his_words(session, project, "requirement", row.id,
                   f"Cut {row.key}: {row.statement[:200]}", body.reason)
        return out
    except policy.Refusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


class RequirementVerdict(BaseModel):
    ok: bool
    # Long on purpose. A rejection is the whole brief for the rework that
    # follows it — the chairman who found six methodology defects in a report
    # has six paragraphs to write, and a field that clips him at a tweet turns
    # the most valuable thing he does all week into "it doesn't".
    note: str = Field(default="", max_length=10_000)


@router.post("/requirements/{requirement_id}/verdict", dependencies=[authority.STEER])
def requirement_verdict(
    requirement_id: str, body: RequirementVerdict, session: Session = Depends(db)
) -> dict:
    """The chairman's answer on an *observable* acceptance test.

    A command test is run by the platform and needs nobody. An observable one
    names something a script cannot check — "the memo reads well" — so somebody
    has to look. That somebody is never the agent whose work it judges, which
    is why this route is here and not in the agent API.

    A rejection STICKS. The requirement goes back to in-progress and stays
    there until new work closes under it; the janitor will not park it in front
    of the chairman again on its own. For a while it did — the guard that stops
    an unchanged workspace being re-tested keyed on the platform's checker, and
    an observable never reaches the checker — so pressing "not met" was undone
    fifteen seconds later, every time, and the button did nothing a chairman
    could see. See `janitor._work_closed_since_last_check`.
    """
    row = session.get(Requirement, requirement_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown requirement")
    project = _get_project(session, row.project_id)
    try:
        out = apply_verdict(session, project, row,
                            acting.stamp(), body.ok, body.note)
        _his_words(session, project, "requirement", row.id,
                   f"{'Met' if body.ok else 'Not met'}: {row.key}: {row.statement[:200]}",
                   body.note)
        return out
    except policy.Refusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


# ── the missing verbs: reopen, restage, reestimate, unsequence ──────────────────
#
# Stage A of the CEO Charter. Until these existed, MET and
# CUT were terminal for every principal including the chairman, a stage could
# never be moved, an estimate could never honestly grow, and an edge was a
# one-way ratchet. Each verb writes a requirement_event, so history is
# recorded, never rewritten — and because the open stage is derived
# (min(stage) over open requirements), reopening a requirement reopens its
# stage with zero extra machinery.


class RequirementReopen(BaseModel):
    reason: str = Field(min_length=5, max_length=4000)


@router.post("/requirements/{requirement_id}/reopen", dependencies=[authority.STEER])
def reopen_requirement(
    requirement_id: str, body: RequirementReopen, session: Session = Depends(db)
) -> dict:
    """The undo that never existed: a wrong verdict or a premature cut stops
    being permanent. The settlement stays in the event log; the requirement
    returns to PENDING and its stage reopens by derivation."""
    row = session.get(Requirement, requirement_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown requirement")
    project = _get_project(session, row.project_id)
    try:
        out = apply_reopen(session, project, row,
                           acting.stamp(), body.reason)
        _his_words(session, project, "requirement", row.id,
                   f"Reopened {row.key}: {row.statement[:200]}", body.reason)
        return out
    except policy.Refusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


class RequirementRestage(BaseModel):
    stage: int = Field(ge=1, le=50)
    reason: str = Field(min_length=5, max_length=4000)


@router.post("/requirements/{requirement_id}/restage", dependencies=[authority.STEER])
def restage_requirement(
    requirement_id: str, body: RequirementRestage, session: Session = Depends(db)
) -> dict:
    """Move an open requirement to a different stage. 'This should have been
    stage 1' finally has an expression."""
    row = session.get(Requirement, requirement_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown requirement")
    project = _get_project(session, row.project_id)
    try:
        out = apply_restage(session, project, row,
                            acting.stamp(),
                            body.stage, body.reason)
        _his_words(session, project, "requirement", row.id,
                   f"Moved {row.key} to stage {body.stage}", body.reason)
        return out
    except policy.Refusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


class RequirementReestimate(BaseModel):
    est_runs: int = Field(ge=1, le=10_000)
    reason: str = Field(min_length=5, max_length=4000)


@router.post("/requirements/{requirement_id}/reestimate", dependencies=[authority.STEER])
def reestimate_requirement(
    requirement_id: str, body: RequirementReestimate, session: Session = Depends(db)
) -> dict:
    """Revise est_runs with the revision on the record. The plan arithmetic
    reads the new number; the bias multiplier is always scored against the
    FIRST estimate, so honesty about work growing gets a channel and
    lowballing still cannot be laundered."""
    row = session.get(Requirement, requirement_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown requirement")
    project = _get_project(session, row.project_id)
    try:
        out = apply_reestimate(session, project, row,
                               acting.stamp(),
                               body.est_runs, body.reason)
        _his_words(session, project, "requirement", row.id,
                   f"Re-estimated {row.key} at {body.est_runs} runs", body.reason)
        return out
    except policy.Refusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


class EdgeRemove(BaseModel):
    from_requirement_id: str
    to_requirement_id: str
    reason: str = Field(min_length=5, max_length=4000)


@router.post("/requirement_edges/remove", dependencies=[authority.IN_HANDLER])
def remove_requirement_edge(body: EdgeRemove, session: Session = Depends(db)) -> dict:
    """Unsequence: dependency edges stop being a one-way ratchet. The cycle
    check still guards every add; removal needs no check beyond existing."""
    source = session.get(Requirement, body.from_requirement_id)
    project = _get_project(session, source.project_id) if source else None
    if project is not None:
        authority.require_here(session, project, authority.Level.STEER)
    try:
        if project is None:
            raise policy.Refusal("no such dependency edge", status_code=404)
        out = apply_edge_remove(session, project, acting.stamp(),
                                body.from_requirement_id, body.to_requirement_id,
                                body.reason)
        target = session.get(Requirement, body.to_requirement_id)
        _his_words(session, project, "requirement", source.id,
                   f"Let {source.key} start without waiting on "
                   f"{target.key if target is not None else 'its dependency'}", body.reason)
        return out
    except policy.Refusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


# ── the review: six levers, each recorded with a reason ─────────────────────────


class ChairmanRequirementIn(BaseModel):
    statement: str = Field(min_length=10, max_length=2000)
    acceptance_test: dict
    stage: int = Field(default=1, ge=1, le=50)
    est_runs: int = Field(ge=1, le=10_000)
    note: str = Field(default="", max_length=4000)


@router.post("/projects/{project_id}/requirements", dependencies=[authority.STEER])
def add_requirement(
    project_id: str, body: ChairmanRequirementIn, session: Session = Depends(db)
) -> dict:
    """The ADD lever, also usable outside a review: chairman-authored scope,
    accepted at birth because acceptance is his act and this is him acting.
    The last design only let him delete — 'alter requirements' includes
    adding one. His adds carry est_runs like everyone else's: the feasibility
    arithmetic does not care whose idea the work was."""
    project = _get_project(session, project_id)
    if not policy.requires_requirements(project):
        raise HTTPException(
            status_code=422,
            detail="An Explore project has no requirements, by design — its shape is "
                   "bets and evidence.",
        )
    try:
        policy.validate_success_test(effective(session, project.id), body.acceptance_test)
    except policy.Refusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    cycle = policy.current_cycle(session, project.id)
    requirement = Requirement(
        id=ids.new_id(ids.REQUIREMENT),
        project_id=project.id,
        cycle_id=cycle.id if cycle is not None else None,
        key=policy.next_requirement_key(session, project.id),
        statement=body.statement.strip(),
        acceptance_test=body.acceptance_test,
        status=RequirementStatus.PENDING,
        stage=body.stage,
        est_runs=body.est_runs,
        est_runs_first=body.est_runs,
        accepted_by_user_id=_decider(project),
        accepted_at=utcnow(),
    )
    session.add(requirement)
    session.flush()
    policy.record_requirement_event(session, requirement, RequirementStatus.PENDING,
                                    acting.stamp(),
                                    note=body.note or "chairman-authored",
                                    from_status=None)
    _audit(session, project.id, "requirement.add", "requirement", requirement.id,
           {"key": requirement.key, "stage": requirement.stage,
            "est_runs": requirement.est_runs})
    _his_words(session, project, "requirement", requirement.id,
               f"Added {requirement.key}: {requirement.statement[:200]}", body.note)
    _notice_ceo(
        session, project.id, NoticeKind.GOAL_CHANGED,
        f"The chairman ADDED {requirement.key} to scope himself: "
        f"{requirement.statement[:400]}\nStage {requirement.stage}, estimated "
        f"{requirement.est_runs} runs. It is accepted — plan for it. If it breaks the "
        "arithmetic, the plan gate will say so and that conversation is his to have "
        "with himself; yours is to sequence it honestly.",
    )
    return {"id": requirement.id, "key": requirement.key,
            "status": requirement.status, "stage": requirement.stage}


class RequirementReword(BaseModel):
    statement: str = Field(min_length=10, max_length=2000)
    reason: str = Field(min_length=5, max_length=4000)


@router.post("/requirements/{requirement_id}/reword", dependencies=[authority.STEER])
def reword_requirement(
    requirement_id: str, body: RequirementReword, session: Session = Depends(db)
) -> dict:
    """The REWORD lever: the statement moves, the identity does not — key,
    estimate, history and failure load stay put, so a reword can never be
    used to launder a struggling requirement into a fresh-looking one."""
    row = session.get(Requirement, requirement_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown requirement")
    project = _get_project(session, row.project_id)
    try:
        out = apply_reword(session, project, row,
                           acting.stamp(),
                           body.statement, body.reason)
        _his_words(session, project, "requirement", row.id,
                   f"Reworded {row.key}: {row.statement[:200]}", body.reason)
        return out
    except policy.Refusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


def _lever_effect_basis(session: Session, project: Project) -> dict:
    """What a lever can visibly move: the projected finish, the open scope,
    and the monthly cap. Read before and after the pull, so the decision
    carries what it changed on the record and not only what was pressed."""
    from yaaf.core.constitution import effective
    from yaaf.server import budget as budget_lib
    from yaaf.server.velocity import commitment_projection

    cons = effective(session, project.id)
    projected = None
    if policy.live_commitment(session, project.id) is not None:
        projection = commitment_projection(session, project, cons)
        projected = (projection["projected_done_at"].date().isoformat()
                     if projection.get("known") else None)
    cap, unit = budget_lib.budget_of(project, cons)
    open_scope = len([r for r in policy.scope_requirements(session, project.id)
                      if r.status in policy.OPEN_REQUIREMENT_STATUSES])
    return {"projected": projected, "open": open_scope, "cap": cap, "unit": unit}


def _lever_effect(before: dict, after: dict) -> str | None:
    parts: list[str] = []
    if before["projected"] != after["projected"]:
        parts.append(f"projected finish {before['projected'] or '—'} → "
                     f"{after['projected'] or '—'}")
    if before["open"] != after["open"]:
        parts.append(f"{before['open']} → {after['open']} requirements open")
    if before["cap"] != after["cap"]:
        parts.append(f"monthly cap {before['cap']:,.0f} → {after['cap']:,.0f} {after['unit']}")
    return "; ".join(parts) or None


class ReviewLeverIn(BaseModel):
    kind: str = Field(pattern="^(cut|add|reword|move_date|raise_budget|accept_slip)$")
    reason: str = Field(min_length=5, max_length=4000)
    requirement_id: str | None = None
    statement: str | None = None
    acceptance_test: dict | None = None
    stage: int = Field(default=1, ge=1, le=50)
    est_runs: int | None = Field(default=None, ge=1, le=10_000)
    deliver_by: datetime | None = None
    amount: float | None = Field(default=None, gt=0)


def _lever_needs(body: ReviewLeverIn, *fields: str) -> None:
    missing = [f for f in fields if getattr(body, f) in (None, "")]
    if missing:
        raise HTTPException(
            status_code=422,
            detail=f"the {body.kind} lever needs {', '.join(missing)}",
        )


@router.post("/reviews/{review_id}/lever", dependencies=[authority.STEER])
def pull_review_lever(
    review_id: str, body: ReviewLeverIn, session: Session = Depends(db)
) -> dict:
    """One lever, pulled: the action happens through the SAME routes it would
    outside a review — cut, add, reword, move, amend — and the pull is
    recorded on the review with the chairman's reason, so acting and
    accounting cannot drift apart. accept_slip is the sixth: an explicit
    'the date stands and I know it will slip', which is a decision, not an
    absence of one."""
    review = session.get(Review, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="unknown review")
    if review.status != ReviewStatus.OPEN:
        raise HTTPException(
            status_code=409,
            detail=f"review #{review.number} is {review.status}; the next meeting is "
                   "the place for new decisions.",
        )
    project = _get_project(session, review.project_id)
    before = _lever_effect_basis(session, project)

    if body.kind == "cut":
        _lever_needs(body, "requirement_id")
        result = cut_requirement(body.requirement_id,
                                 RequirementCut(reason=body.reason), session)
        detail = f"cut {result['key']}"
    elif body.kind == "add":
        _lever_needs(body, "statement", "acceptance_test", "est_runs")
        result = add_requirement(
            project.id,
            ChairmanRequirementIn(statement=body.statement,
                                  acceptance_test=body.acceptance_test,
                                  stage=body.stage, est_runs=body.est_runs,
                                  note=body.reason),
            session)
        detail = f"added {result['key']} (stage {body.stage}, {body.est_runs} runs)"
    elif body.kind == "reword":
        _lever_needs(body, "requirement_id", "statement")
        result = reword_requirement(
            body.requirement_id,
            RequirementReword(statement=body.statement, reason=body.reason), session)
        detail = f"reworded {result['key']}"
    elif body.kind == "move_date":
        _lever_needs(body, "deliver_by")
        commitment = policy.live_commitment(session, project.id)
        if commitment is None:
            raise HTTPException(status_code=409,
                                detail="no live commitment — there is no date to move")
        result = move_commitment(
            commitment.id,
            CommitmentMove(deliver_by=body.deliver_by, reason=body.reason), session)
        detail = f"moved the date to {result['deliver_by'][:10]}"
    elif body.kind == "raise_budget":
        _lever_needs(body, "amount")
        changes = ({"monthly_usd_cap": body.amount}
                   if project.billing_mode == "api_key"
                   else {"monthly_token_cap": int(body.amount)})
        amend_constitution(project.id,
                           AmendmentIn(reason=body.reason, changes=changes), session)
        detail = f"raised the monthly cap to {body.amount:,.0f}"
    else:  # accept_slip
        detail = "accepted the slip"
        # The other levers are said by the route each one runs through.
        _his_words(session, project, "review", review.id,
                   f"Accepted the slip at review #{review.number}", body.reason)
        _notice_ceo(
            session, project.id, NoticeKind.GOAL_CHANGED,
            f"At review #{review.number} the chairman ACCEPTED THE SLIP: "
            f"{body.reason[:800]}\nThe date stands; if scope is frozen it stays "
            "frozen. This is him choosing lateness over churn — deliver.",
        )

    session.flush()
    effect = _lever_effect(before, _lever_effect_basis(session, project))
    review.decisions = [*(review.decisions or []),
                        {"kind": body.kind, "reason": body.reason,
                         "detail": detail, "effect": effect,
                         "at": utcnow().isoformat()}]
    _audit(session, project.id, "review.lever", "review", review.id,
           {"number": review.number, "kind": body.kind, "detail": detail})
    return {"review": review.number, "recorded": detail,
            "decisions": len(review.decisions)}


class ReviewClose(BaseModel):
    note: str = Field(default="", max_length=4000)


@router.post("/reviews/{review_id}/close", dependencies=[authority.STEER])
def close_review(
    review_id: str, body: ReviewClose, session: Session = Depends(db)
) -> dict:
    """The meeting ends. Closing with zero decisions is itself a decision —
    'no change' on the record beats an open meeting aging into a hole — and
    everything decided is disclosed to the CEO in one summary notice."""
    review = session.get(Review, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="unknown review")
    if review.status != ReviewStatus.OPEN:
        raise HTTPException(status_code=409,
                            detail=f"review #{review.number} is already {review.status}")
    project = _get_project(session, review.project_id)
    decisions = finish_review(session, project, review, by_user_id=_decider(project),
                              note=body.note)
    _his_words(session, project, "review", review.id,
               f"Closed review #{review.number}", body.note)
    _audit(session, project.id, "review.close", "review", review.id,
           {"number": review.number, "decisions": len(decisions)})
    return {"id": review.id, "number": review.number, "status": review.status,
            "decisions": decisions}


class ReviewSay(BaseModel):
    body: str = Field(min_length=1, max_length=20_000)


@router.post("/reviews/{review_id}/say", dependencies=[authority.STEER])
def say_on_review(review_id: str, body: ReviewSay, session: Session = Depends(db)) -> dict:
    """Say something back on the open meeting. It is a boardroom message —
    the same room, the same CEO wake — kept in one thread per meeting so the
    meeting's record is a thread and not the whole room, and so the reserve
    replies it may spend have an edge. The CEO answers in the thread; up to
    `review_replies` of its answers ride the governance reserve."""
    review = session.get(Review, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="unknown review")
    if review.status != ReviewStatus.OPEN:
        raise HTTPException(
            status_code=409,
            detail=f"review #{review.number} is {review.status}; say it in the boardroom, "
                   "or at the next meeting.",
        )
    project = _get_project(session, review.project_id)
    channel = session.execute(
        select(Channel).where(Channel.project_id == project.id,
                              Channel.kind == ChannelKind.BOARDROOM)
    ).scalar_one()
    message = Message(
        id=ids.new_id(ids.MESSAGE),
        project_id=project.id,
        channel_id=channel.id,
        sender_user_id=_decider(project),
        thread_id=review.thread_id,
        body=body.body,
        created_at=utcnow(),
    )
    session.add(message)
    if review.thread_id is None:
        review.thread_id = message.id
    notify(session, WAKE_CHANNEL, project.id)
    unread.mark_boardroom_read(session, project, message.created_at)
    paused.answer_while_paused(session, project, message)
    _audit(session, project.id, "review.say", "review", review.id,
           {"number": review.number, "message_id": message.id})
    return {"id": message.id, "thread_id": review.thread_id}


def finish_review(session: Session, project: Project, review: Review, *,
                  by_user_id: str | None, note: str = "") -> list:
    """Close the meeting and tell the CEO what it decided. One implementation
    for his Close and for the janitor closing a green review nobody needed."""
    review.status = ReviewStatus.CLOSED
    review.closed_at = utcnow()
    review.closed_by_user_id = by_user_id
    decisions = review.decisions or []
    summary = ("; ".join(f"{d['kind']}: {d['detail']} — {d['reason'][:120]}"
                         for d in decisions)
               if decisions else "no changes — the plan stands as it is")
    # The learning loop: on an Operate project the review writes the cycle's
    # narrative — platform-composed from the frozen numbers, the CEO's own
    # words, and the chairman's decisions. The next cycle's pack carries the
    # last three of these verbatim.
    if shape.runs_on_cycles(project):
        cycle = policy.current_cycle(session, project.id)
        if cycle is not None:
            numbers = review.numbers or {}
            block = (
                f"[review #{review.number}, {utcnow():%Y-%m-%d}] "
                f"pace {numbers.get('velocity', {}).get('per_week_3w')}/wk; "
                f"{numbers.get('scope', {}).get('met_since_last_review')} met since "
                f"last review; decisions: {summary}."
                + (f"\nThe CEO's variance narrative: {review.narrative}"
                   if review.narrative else "\nNo variance narrative was filed.")
            )
            cycle.narrative = ((cycle.narrative + "\n\n") if cycle.narrative else "") + block
    _notice_ceo(
        session, project.id, NoticeKind.GOAL_CHANGED,
        f"Review #{review.number} is closed. Decisions: {summary}."
        + (f" His closing note: {note[:500]}" if note else "")
        + " Each will be shown at the next review beside what it bought."
        + (" Your next-period list is on the record; the next meeting opens "
           "with it, marked item by item." if review.report else ""),
    )
    return decisions


# ── the commitment: the chairman owns the date ──────────────────────────────────


def _get_commitment(session: Session, commitment_id: str) -> Commitment:
    row = session.get(Commitment, commitment_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown commitment")
    return row


def _freeze_commitment_basis(session: Session, project: Project, row: Commitment,
                             cons: ConstitutionDoc) -> None:
    """Record what the promise was made under, and project from it fresh. The
    janitor's three re-validation triggers diff against exactly this."""
    from yaaf.server.velocity import commitment_projection

    scope_keys = policy.commitment_scope_keys(session, project.id)
    scope = [r for r in policy.scope_requirements(session, project.id)
             if r.key in set(scope_keys)]
    row.constitution_version = effective_version(session, project.id)
    row.scope_snapshot = scope_keys
    projection = commitment_projection(session, project, cons)
    row.projected_done_at = (projection["projected_done_at"]
                             if projection["known"] else None)
    row.projection = {
        "constitution_version": row.constitution_version,
        "scope_keys": scope_keys,
        "failure_load": sum(r.failure_load for r in scope),
        "method": projection.get("method"),
        "note": projection.get("basis") or projection.get("why"),
    }


class CommitmentAccept(BaseModel):
    # The chairman's own date, if he wants one other than the projection the
    # CEO proposed. His to write — the constraint runs on agents, not on him.
    deliver_by: datetime | None = None
    note: str = Field(default="", max_length=4000)


@router.post("/commitments/{commitment_id}/accept", dependencies=[authority.STEER])
def accept_commitment(
    commitment_id: str, body: CommitmentAccept, session: Session = Depends(db)
) -> dict:
    """The promise becomes a promise here and nowhere else.

    Acceptance freezes two things — the constitution version and the scope
    keys in force — so that later drift is detectable rather than deniable.
    From this moment the janitor recomputes the projection continuously and
    walks the status itself; nobody, including the chairman, edits it by hand.
    """
    row = _get_commitment(session, commitment_id)
    project = _get_project(session, row.project_id)
    try:
        policy.check_commitment_accept(row)
    except policy.Refusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    if body.deliver_by is not None:
        deliver_by = body.deliver_by
        if deliver_by.tzinfo is None:
            from datetime import UTC
            deliver_by = deliver_by.replace(tzinfo=UTC)
        if deliver_by <= utcnow():
            raise HTTPException(
                status_code=422,
                detail="deliver_by is in the past — a promise that starts breached "
                       "is not a promise.",
            )
        row.deliver_by = deliver_by
    cons = effective(session, project.id)
    row.status = CommitmentStatus.ACCEPTED
    row.accepted_by_user_id = _decider(project)
    row.accepted_at = utcnow()
    _freeze_commitment_basis(session, project, row, cons)
    _his_words(session, project, "commitment", row.id,
               f"Accepted the commitment for {row.deliver_by:%Y-%m-%d}", body.note)
    _audit(session, project.id, "commitment.accept", "commitment", row.id,
           {"deliver_by": row.deliver_by.isoformat(),
            "constitution_version": row.constitution_version,
            "scope": row.scope_snapshot})
    _notice_ceo(
        session, project.id, NoticeKind.COMMITMENT_ACCEPTED,
        f"The chairman ACCEPTED the commitment: {len(row.scope_snapshot)} "
        f"requirement(s) by {row.deliver_by:%Y-%m-%d}."
        + (f" His note: {body.note[:500]}" if body.note else "")
        + " From here the platform recomputes the projection continuously. If it "
          "slips past the date, new scope freezes and he is emailed — the way to "
          "keep the promise is to finish things, not to say reassuring words about "
          "them.",
    )
    return {"id": row.id, "status": row.status,
            "deliver_by": row.deliver_by.isoformat(),
            "constitution_version": row.constitution_version,
            "scope_snapshot": row.scope_snapshot}


class CommitmentDecline(BaseModel):
    reason: str = Field(min_length=5, max_length=4000)


@router.post("/commitments/{commitment_id}/decline", dependencies=[authority.STEER])
def decline_commitment(
    commitment_id: str, body: CommitmentDecline, session: Session = Depends(db)
) -> dict:
    """A proposal the chairman does not want is removed, with his reason on the
    record and in front of the CEO. Only proposals — a live promise is not
    something to disappear; move its date or cut its scope instead."""
    row = _get_commitment(session, commitment_id)
    if row.status != CommitmentStatus.PROPOSED:
        raise HTTPException(
            status_code=409,
            detail=f"This commitment is {row.status}; only a proposal can be declined. "
                   "A live promise is changed by moving the date or cutting scope, "
                   "never by deleting it.",
        )
    project = _get_project(session, row.project_id)
    _audit(session, project.id, "commitment.decline", "commitment", row.id,
           {"reason": body.reason, "deliver_by": row.deliver_by.isoformat()})
    _his_words(session, project, "commitment", row.id,
               f"Declined the commitment for {row.deliver_by:%Y-%m-%d}", body.reason)
    _notice_ceo(
        session, project.id, NoticeKind.GOAL_CHANGED,
        f"The chairman DECLINED the proposed commitment ({row.deliver_by:%Y-%m-%d}). "
        f"His reason: {body.reason[:1000]}\nNothing binds. Keep working the plan; "
        "propose again when the arithmetic has changed enough to answer him.",
    )
    session.delete(row)
    return {"declined": commitment_id}


class CommitmentMove(BaseModel):
    deliver_by: datetime
    reason: str = Field(min_length=5, max_length=4000)


@router.post("/commitments/{commitment_id}/move", dependencies=[authority.STEER])
def move_commitment(
    commitment_id: str, body: CommitmentMove, session: Session = Depends(db)
) -> dict:
    """The chairman moves the date — the release valve on a promise that
    stopped holding, and one of the six levers the stage-7 review will offer.
    Recorded with his reason, disclosed to the CEO, re-projected on the spot
    so at_risk/breached lift (or persist) immediately rather than on the next
    janitor tick."""
    row = _get_commitment(session, commitment_id)
    if row.status not in policy.LIVE_COMMITMENT_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"This commitment is {row.status}; only a live one has a date to move.",
        )
    project = _get_project(session, row.project_id)
    deliver_by = body.deliver_by
    if deliver_by.tzinfo is None:
        from datetime import UTC
        deliver_by = deliver_by.replace(tzinfo=UTC)
    old = row.deliver_by
    row.deliver_by = deliver_by
    _his_words(session, project, "commitment", row.id,
               f"Moved the date from {old:%Y-%m-%d} to {deliver_by:%Y-%m-%d}", body.reason)
    _audit(session, project.id, "commitment.move", "commitment", row.id,
           {"from": old.isoformat(), "to": deliver_by.isoformat(),
            "reason": body.reason})
    _notice_ceo(
        session, project.id, NoticeKind.GOAL_CHANGED,
        f"The chairman MOVED the commitment date: {old:%Y-%m-%d} → "
        f"{deliver_by:%Y-%m-%d}. His reason: {body.reason[:1000]}\nThe projection is "
        "being re-checked against the new date; a freeze lifts only if the "
        "arithmetic now fits inside it.",
    )
    # Re-walk the status now, through the same producer the janitor uses.
    from yaaf.server import janitor

    janitor.check_commitments(session, project, effective(session, project.id))
    return {"id": row.id, "status": row.status,
            "deliver_by": row.deliver_by.isoformat()}


class SecretIn(BaseModel):
    project_id: str | None = None
    name: str = Field(min_length=2, max_length=120)
    # Omit value to update role grants only — no re-pasting to change access.
    value: str | None = Field(default=None, min_length=1)
    # Omitted means "unchanged" on an update and "nobody" on a create. It used
    # to default to [] on both, so rotating a key — sending only its new value,
    # which is what the Settings eye-and-save did — silently took it away from
    # every role that had it, and the first anyone heard was an agent's 401.
    role_scopes: list[str] | None = None
    # "secret" or "plain"; omitted keeps it (and creates "secret"). See
    # Secret.visibility for why the axis exists at all.
    visibility: Literal["secret", "plain"] | None = None
    # Fixed at creation; omit on update. "billing" credentials refuse role
    # grants — they are injected everywhere by the billing path, so a grant
    # would hand agents the raw model credential under a second name.
    kind: str | None = Field(default=None, pattern="^(service|billing)$")
    # Set => this credential is a FILE and `value` is base64 of its bytes. The
    # granted role's variable then holds the path the sandbox wrote it to.
    # Fixed at creation for the same reason `kind` is: a credential that
    # silently changed shape would break every role already using it. Pass ""
    # to accept a name derived from the credential's own name.
    filename: str | None = Field(default=None, max_length=120)


@router.get("/secrets", dependencies=[authority.IN_HANDLER])
def list_secrets(project_id: str | None = None, session: Session = Depends(db)) -> list[dict]:
    """Names and scopes. The list is polled every few seconds, so a secret's
    value never rides it — reading one is a deliberate act, and has its own
    endpoint.

    Two things do ride it, and only to a caller who could press the eye
    anyway: a *plain* value whole, because the chairman said it is not a
    secret, and a secret's last four characters, which is how a person tells
    two keys apart and matches one against the provider's own dashboard
    (Stripe and OpenAI print the same four). Neither is shown to an observer,
    and the MCP surface strips both. A value shorter than twelve characters
    gets no hint at all: four of eight is half a password.

    One project's to any of its members; every project's, and the platform's
    own, to the instance admin alone."""
    stmt = select(Secret)
    if project_id is not None:
        authority.require_here(session, project_id, authority.Level.READ)
        stmt = stmt.where(Secret.project_id == project_id)
    else:
        authority.require_admin_here(session)
    rows = list(session.execute(stmt.order_by(Secret.created_at)).scalars())
    readers = {p: _may_read_values(session, p) for p in {r.project_id for r in rows}}
    return [_secret_row(s, readers[s.project_id]) for s in rows]


def _may_read_values(session: Session, project_id: str | None) -> bool:
    """Whether this caller could reveal this project's values — the same test
    the reveal route applies, asked without refusing."""
    try:
        _require_secret_steer(session, project_id)
    except HTTPException:
        return False
    return True


def _secret_row(s: Secret, may_read: bool) -> dict:
    from yaaf.core.crypto import decrypt

    row = {"id": s.id, "name": s.name, "project_id": s.project_id,
           "role_scopes": s.role_scopes, "kind": s.kind, "filename": s.filename,
           "visibility": s.visibility or "secret",
           "created_at": s.created_at.isoformat() if s.created_at else None,
           "updated_at": (s.updated_at or s.created_at).isoformat()
           if (s.updated_at or s.created_at) else None}
    # Billing credentials are rotated, never read — not even four characters.
    if not may_read or s.llm_mode is not None or s.kind == "billing":
        return row
    try:
        value = decrypt(s.ciphertext)
    except Exception:  # an undecryptable row still lists; the reveal says why
        return row
    if s.filename:
        with contextlib.suppress(credential_files.BadCredentialFile):
            row["size_bytes"] = len(credential_files.decode(value))
    elif row["visibility"] == "plain":
        row["value"] = value
    elif len(value) >= 12:
        row["hint"] = value[-4:]
    return row


def _secret_owner(session: Session, project_id: str | None, name: str) -> str | None:
    """What owns this secret, in words, when it is not the chairman's own:
    a data source's address or token, or a Slack token. Those are edited where
    they live and stay masked, so a person reading "plain" never mistakes one
    for an ordinary setting."""
    source = _data_source_owning(session, project_id, name)
    if source is not None:
        return f"data source '{source}'"
    project = session.get(Project, project_id) if project_id else None
    slack = ((project.integrations or {}).get("slack") or {}) if project else {}
    if name in {slack.get(k) for k in ("bot_token_secret", "signing_secret",
                                       "app_token_secret") if slack.get(k)}:
        return "the Slack bridge"
    mail = ((project.integrations or {}).get("mail") or {}) if project else {}
    if mail.get("password_secret") and name == mail["password_secret"]:
        return "the project mailbox"
    return None


@router.get("/secrets/{secret_id}/value", dependencies=[authority.IN_HANDLER])
def reveal_secret(secret_id: str, session: Session = Depends(db)) -> dict:
    """Whoever may change a credential reads it back.

    A project's credential is its chairman's and co-chairs' to read, because
    they can already overwrite it, and hiding a value from the people who set
    it costs a debugging session every time a data source will not mount. A
    platform credential is the instance admin's, who can read it out of
    Postgres anyway. So values are *visually* masked in the UI and fetched only
    when the eye is pressed — one press, one call, one audit row.

    This is a `/admin` route. Agents authenticate against `/agent/*` with
    per-run tokens and cannot reach it; what a role receives is still decided
    solely by `Secret.role_scopes` at lease time, and a role is still told
    variable names only. Nothing about the agent side changes here.
    """
    from yaaf.core.crypto import decrypt

    row = session.get(Secret, secret_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown secret")
    _require_secret_steer(session, row.project_id)
    if row.llm_mode is not None:
        # The one value that pays for every project on it. A project secret is
        # the chairman's to read back; this one is rotated, never read.
        raise HTTPException(
            status_code=422,
            detail="LLM credential values are never shown back — rotate it in Settings "
                   "if you no longer have it",
        )
    _audit(session, row.project_id, "secret.reveal", "secret", row.id, {"name": row.name})
    if row.filename:
        # A file credential is stored as base64. Hand back the text when the
        # bytes are text — which is nearly always, a key file being JSON or PEM
        # — because that is the value the chairman recognises. When they are
        # not, say so: a screenful of base64 debugs nothing, and pretending it
        # is the credential is worse than admitting the eye cannot help here.
        try:
            body = credential_files.decode(decrypt(row.ciphertext))
        except credential_files.BadCredentialFile:
            # Only a hand-edited row gets here. Say what is wrong with it rather
            # than answering a deliberate read with a 500.
            raise HTTPException(
                status_code=422,
                detail=f"'{row.name}' is marked as a file but its stored value is not "
                       "base64 of one — store it again to repair it") from None
        try:
            return {"id": row.id, "name": row.name, "filename": row.filename,
                    "value": body.decode()}
        except UnicodeDecodeError:
            return {"id": row.id, "name": row.name, "filename": row.filename,
                    "value": None, "binary": True, "size_bytes": len(body)}
    return {"id": row.id, "name": row.name, "value": decrypt(row.ciphertext)}


#: What each write to a secret means, as the drawer's history says it.
_SECRET_HISTORY = ("secret.create", "secret.rotate", "secret.rescope", "secret.visibility",
                   "secret.reveal", "credential.scope")


@router.get("/secrets/{secret_id}/history", dependencies=[authority.IN_HANDLER])
def secret_history(secret_id: str, session: Session = Depends(db)) -> list[dict]:
    """Who did what to one credential, newest first, in sentences.

    Every row here was already in the audit log; this is that log read back
    for one credential, because "who gave Data this key, and when did anyone
    last look at it" is the question asked while debugging, and the answer was
    on the record and nowhere on screen. It includes every reveal, so it is
    for the people who may reveal — the same test the eye applies. A need
    fulfilled through the Inbox is on the approval, not the secret, and is
    found by the name it stored."""
    row = session.get(Secret, secret_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown secret")
    _require_secret_steer(session, row.project_id)
    entries = list(session.execute(
        select(AuditLog).where(AuditLog.entity == "secret", AuditLog.entity_id == row.id,
                               AuditLog.action.in_(_SECRET_HISTORY))
    ).scalars())
    if row.project_id is not None:
        entries += [
            a for a in session.execute(
                select(AuditLog).where(AuditLog.project_id == row.project_id,
                                       AuditLog.action == "approval.decide")
            ).scalars()
            if (a.detail or {}).get("secret_name") == row.name
        ]
    entries.sort(key=lambda a: a.at, reverse=True)
    names = _actor_names(session, [a.actor for a in entries])
    # Grants are stored as role slugs; a person reads them as the teams they
    # hired. A slug nobody here runs any more stays a slug, which is the truth.
    teams: dict[str, list[str]] = {}
    if row.project_id is not None:
        from yaaf.server.staffing import team_role_slug

        for team in session.execute(select(Team).where(Team.project_id == row.project_id)
                                    .order_by(Team.created_at)).scalars():
            slug = team_role_slug(session, team)
            if slug:
                teams.setdefault(slug, []).append(team.name)
        ceo = policy.ceo_of(session, row.project_id)
        version = session.get(RoleVersion, ceo.role_version_id) if ceo else None
        role = session.get(Role, version.role_id) if version else None
        if role is not None:
            teams.setdefault(role.slug, []).append("CEO")
    label = {slug: " + ".join(named) for slug, named in teams.items()}
    return [{"at": a.at.isoformat(), "action": a.action, "by": names.get(a.actor, "yaaf"),
             "what": _secret_history_line(a.action, a.detail or {}, label), "reason":
             (a.detail or {}).get("reason")} for a in entries[:100]]


def _actor_names(session: Session, stamps: list[str]) -> dict[str, str]:
    """`user:…` / `agent:…` stamps to the names a person recognises, with the
    door kept when it was not the person's own hand."""
    out: dict[str, str] = {}
    for stamp in set(stamps):
        base, _, via = stamp.partition(" via ")
        kind, _, ident = base.partition(":")
        name = None
        if kind == "user":
            user = session.get(User, ident)
            name = user.display_name if user else None
        elif kind == "agent":
            agent = session.get(Agent, ident)
            name = agent.name if agent else None
        if name:
            out[stamp] = f"{name} (via {via.split(':', 1)[-1]})" if via else name
    return out


def _secret_history_line(action: str, detail: dict, label: dict[str, str]) -> str:
    def named(slugs) -> str:
        return ", ".join(label.get(s, s) for s in slugs) or "nobody"

    roles = named(detail.get("role_scopes") or detail.get("now") or [])
    if action == "secret.create":
        return f"Added it for {roles}"
    if action == "secret.rotate":
        return "Replaced the value"
    if action == "secret.reveal":
        return "Revealed the value"
    if action == "secret.visibility":
        return ("Made it a plain value" if detail.get("visibility") == "plain"
                else "Made it a secret")
    if action == "approval.decide":
        given = named(detail.get("roles") or [])
        return f"Stored it to fulfil an agent's request, for {given}"
    if "was" not in detail:  # written before rescopes recorded what they replaced
        return f"Set who gets it: {roles}"
    was = set(detail.get("was") or [])
    now = set(detail.get("role_scopes") or detail.get("now") or [])
    gave, took = sorted(now - was), sorted(was - now)
    if not gave and not took:
        return "Saved it unchanged"
    parts = ([f"gave it to {named(gave)}"] if gave else []) + \
            ([f"took it from {named(took)}"] if took else [])
    line = "; ".join(parts)
    return line[:1].upper() + line[1:]  # not .capitalize(): it lowercases the team names


@router.delete("/secrets/{secret_id}", dependencies=[authority.IN_HANDLER])
def delete_secret(secret_id: str, session: Session = Depends(db)) -> dict:
    """Remove a credential outright. Refused for the two kinds that something
    else owns: the credential the project is actively paying with, and a data
    source's address or token (delete the source and both go together)."""
    row = session.scalar(select(Secret).where(Secret.id == secret_id).with_for_update())
    if row is None:
        raise HTTPException(status_code=404, detail="unknown secret")
    _require_secret_steer(session, row.project_id)
    from yaaf.core.project_credentials import projects_using

    if projects_using(session, row.id):
        raise HTTPException(
            status_code=409,
            detail="This credential is assigned to a project. Reassign all projects before deleting it",
        )
    source = _data_source_owning(session, row.project_id, row.name)
    if source is not None:
        raise HTTPException(
            status_code=422,
            detail=f"'{row.name}' belongs to data source '{source}' — delete the data "
                   "source instead and its address and token go with it",
        )
    session.delete(row)
    _audit(session, row.project_id, "secret.delete", "secret", row.id, {"name": row.name})
    return {"deleted": row.name}


@router.post("/projects/{project_id}/webhook_secrets", dependencies=[authority.STEER])
def provision_webhook_secrets(project_id: str, session: Session = Depends(db)) -> dict:
    """Generate the signing secrets for the inbound evidence connectors. The
    secrets live only in project.integrations — never in a role scope — so no run
    ever holds them, which is what makes webhook evidence unforgeable by
    agents."""
    project = _get_project(session, project_id)
    github_secret = pysecrets.token_hex(32)
    generic_secret = pysecrets.token_hex(32)
    # Merge, never clobber: integrations also carries the runtime, Slack mapping, etc.
    project.integrations = {
        **(project.integrations or {}),
        "github_webhook_secret": github_secret,
        "webhook_secret": generic_secret,
    }
    _audit(session, project.id, "webhook_secrets.provision", "project", project.id,
           {"keys": ["github_webhook_secret", "webhook_secret"]})
    return {
        "github_webhook_secret": github_secret,
        "webhook_secret": generic_secret,
        "note": "Shown once: point your senders at these now. Recovering them "
                "later means regenerating, which invalidates the old ones.",
    }


class GithubAttach(BaseModel):
    # A bare name ("widget") creates a private repo under the platform token's
    # user; "owner/repo" attaches an existing one after verifying access.
    repo: str = Field(min_length=1, max_length=200, pattern=r"^[\w.-]+(/[\w.-]+)?$")


class EnvironmentIn(BaseModel):
    deploy: str = Field(min_length=3, max_length=2000)
    health_url: str = Field(pattern=r"^https?://", max_length=2000)
    # Previews only: the page photographed for the reviewer ("{number}" is the
    # change). Unset, the health URL's site root.
    page_url: str | None = Field(default=None, pattern=r"^https?://", max_length=2000)


class EnvironmentsIn(BaseModel):
    production: EnvironmentIn | None = None
    staging: EnvironmentIn | None = None
    # One per change, before review: the deploy command reads YAAF_CHANGE_NUMBER
    # and YAAF_BRANCH, and "{number}" in the health URL is the change's number.
    preview: EnvironmentIn | None = None


@router.put("/projects/{project_id}/environments", dependencies=[authority.STEER])
def set_environments(project_id: str, body: EnvironmentsIn,
                     session: Session = Depends(db)) -> dict:
    """Where a Code Factory's software runs: per environment, the command the
    platform deploys with and the URL its canary guard reads. Wiring, not a
    rule — the credentials the command needs are secrets granted to the
    reserved scope "deploy", which no seat's role can be."""
    project = _get_project(session, project_id)
    if not shape.is_factory(project):
        raise HTTPException(status_code=422,
                            detail="environments belong to a Code Factory project")
    environments = {name: env.model_dump() for name, env in
                    (("production", body.production), ("staging", body.staging),
                     ("preview", body.preview)) if env}
    project.integrations = {**(project.integrations or {}), "environments": environments}
    _audit(session, project.id, "project.environments", "project", project.id,
           {"names": sorted(environments)})
    return {"environments": environments}


@router.post("/changes/{change_id}/approve", dependencies=[authority.STEER])
def approve_change(change_id: str, session: Session = Depends(db)) -> dict:
    """The chairman's own yes on a Code Factory change that touches a path he
    said needs a person — on the commit in front of him, not on the branch."""
    from yaaf.core.models import Change
    from yaaf.server import changes

    change = session.get(Change, change_id)
    if change is None:
        raise HTTPException(status_code=404, detail="unknown change")
    project = _get_project(session, change.project_id)
    try:
        return changes.chairman_approve(session, project, change)
    except policy.Refusal as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post("/projects/{project_id}/github", dependencies=[authority.STEER])
def attach_github(project_id: str, body: GithubAttach, session: Session = Depends(db)) -> dict:
    """Provision the project's private GitHub workspace repo. The platform
    token does the creating and the runner's one-time clone; it never enters a
    sandbox — agents push with their own role-scoped secret."""
    from yaaf.server import github

    project = _get_project(session, project_id)
    return github.connect(session, project, body.repo)


class PushTokenIn(BaseModel):
    token: str = Field(min_length=8, max_length=400)


def _push_roles(session: Session, project: Project) -> list[str]:
    """The roles on this project whose definition asks for the `github`
    credential — the seats that push branches."""
    from yaaf.core.models import Agent, Role, RoleVersion, Team

    rows = session.execute(
        select(Role.slug, RoleVersion.secret_scopes)
        .join(RoleVersion, RoleVersion.role_id == Role.id)
        .join(Team, Team.role_version_id == RoleVersion.id)
        .where(Team.project_id == project.id)
    ).all() + session.execute(
        select(Role.slug, RoleVersion.secret_scopes)
        .join(RoleVersion, RoleVersion.role_id == Role.id)
        .join(Agent, Agent.role_version_id == RoleVersion.id)
        .where(Agent.project_id == project.id)
    ).all()
    return sorted({slug for slug, scopes in rows if "github" in (scopes or [])})


@router.get("/projects/{project_id}/factory/setup", dependencies=[authority.READ])
def factory_setup(project_id: str, session: Session = Depends(db)) -> dict:
    """What a Code Factory needs wired before its first change can merge, each
    with whether it is. The screens show it as one strip, because each of
    these used to fail somewhere only an agent's run log said."""
    from yaaf.server import github

    project = _get_project(session, project_id)
    if not shape.is_factory(project):
        raise HTTPException(status_code=422, detail="setup belongs to a Code Factory project")
    integrations = project.integrations or {}
    push = _project_secret(session, project.id, "github")
    needed = _push_roles(session, project)
    granted = sorted(set(push.role_scopes or []) & set(needed)) if push else []
    last_hook = session.execute(
        select(func.max(AuditLog.at)).where(AuditLog.project_id == project.id,
                                                    AuditLog.action == "webhook.github")
    ).scalar_one_or_none()
    return {
        "platform_token": github.platform_token(session) is not None,
        "repo": project.github_repo,
        "repo_wanted": integrations.get("repo_wanted"),
        "repo_wanted_error": integrations.get("repo_wanted_error"),
        "branch_protection": integrations.get("branch_protection"),
        "push_token": {"set": push is not None, "granted": granted,
                       "missing": sorted(set(needed) - set(granted))},
        "notifications": {"hook": integrations.get("github_hook"),
                          "last_delivery_at": last_hook.isoformat() if last_hook else None,
                          "polled_every_s": changes_poll_every_s()},
        "environments": sorted((integrations.get("environments") or {}).keys()),
    }


def changes_poll_every_s() -> int:
    from yaaf.server import changes

    return changes.POLL_EVERY_S


@router.put("/projects/{project_id}/factory/push-token", dependencies=[authority.STEER])
def set_push_token(project_id: str, body: PushTokenIn, session: Session = Depends(db)) -> dict:
    """The key the seats push branches with, stored as the project's `github`
    credential and granted to every role here that pushes. Checked against the
    repo first: a key that cannot push used to be found out by an engineer's
    failed push, read by nobody."""
    from yaaf.server import github

    project = _get_project(session, project_id)
    if not shape.is_factory(project):
        raise HTTPException(status_code=422, detail="this belongs to a Code Factory project")
    token = body.token.strip()
    if project.github_repo:
        try:
            response = github._request("GET", f"/repos/{project.github_repo}", token)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502,
                                detail=f"could not reach GitHub: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise HTTPException(status_code=422, detail=(
                f"GitHub refused this key for {project.github_repo} "
                f"({response.status_code}). It needs access to that repo."))
        if not (response.json().get("permissions") or {}).get("push"):
            raise HTTPException(status_code=422, detail=(
                f"This key can read {project.github_repo} but not push to it. Give it "
                "write access to contents (and workflows, so a seat can set up CI)."))
    roles = _push_roles(session, project)
    _upsert_project_secret(session, project.id, "github", token, roles)
    _audit(session, project.id, "factory.push_token", "project", project.id, {"roles": roles})
    return {"granted": roles}


# ── slack: what this project inherits, and its rooms ────────────────────────────


@router.get("/projects/{project_id}/slack", dependencies=[authority.READ])
def project_slack(project_id: str, session: Session = Depends(db)) -> dict:
    """This project's effective Slack wiring and where each field came from.

    The settings screen needs the *sources*, not just the values: a chairman
    looking at an empty "bot token" box has no way to tell "not configured"
    from "inherited from the workspace you set up once" — and those are
    opposite situations. Token values never appear; only their provenance.
    """
    from yaaf.server.slack import settings as slack_settings

    project = _get_project(session, project_id)
    own = slack_settings.project_config(project) or {}
    effective = slack_settings.resolve(session, project)
    team_names = {
        team.id: team.name
        for team in session.execute(select(Team).where(Team.project_id == project.id)).scalars()
    }
    rooms: list[dict] = []
    if effective is not None:
        keys = [str(ChannelKind.BOARDROOM), str(ChannelKind.LEADERSHIP)]
        keys += [f"team:{team_id}" for team_id in team_names]
        for key in keys:
            rooms.append({
                "key": key,
                "label": slack_settings.room_label(key, team_names),
                "expected_name": slack_settings.channel_name(
                    effective.channel_prefix, key, team_names),
                "channel_id": effective.channel_map.get(key),
            })
    return {
        "enabled": effective is not None,
        "global_configured": slack_settings.is_configured(session),
        "can_mirror": bool(effective and effective.can_mirror),
        "can_receive": bool(effective and effective.can_receive),
        "sources": effective.sources if effective else {},
        "chairman_slack_user": effective.chairman_slack_user if effective else "",
        "channel_prefix": effective.channel_prefix if effective else project.slug,
        "channel_visibility": (effective.channel_visibility if effective
                               else platform.DEFAULT_SLACK_VISIBILITY),
        # The secret NAMES this project overrides with, so the UI can offer to
        # rotate them. Never the values.
        "overrides": {
            key: own.get(key)
            for key in ("bot_token_secret", "signing_secret", "app_token_secret")
        },
        "rooms": rooms,
        "events_url": f"/webhooks/slack/{project.id}",
    }


@router.post("/projects/{project_id}/slack/channels", dependencies=[authority.STEER])
def provision_slack_channels(project_id: str, session: Session = Depends(db)) -> dict:
    """Create every Slack room this project is missing and say what they are.

    This is the "and now the rest" half of provisioning: creating a project
    makes only its boardroom, and this makes leadership and every team room
    besides. Idempotent: rooms already mapped are left alone, and a name Slack
    says is taken is adopted rather than duplicated. Run it after adding a
    team, or on a project that predates the workspace being configured.
    """
    from yaaf.server.slack import provision as slack_provision

    project = _get_project(session, project_id)
    result = slack_provision.provision(session, project)
    if not result["channels"] and not result["ok"]:
        raise HTTPException(status_code=422, detail=result["detail"])
    _audit(session, project.id, "slack.provision_channels", "project", project.id,
           {"channels": [{"key": row["key"], "name": row["name"],
                          "created": row["created"]} for row in result["channels"]]})
    return result


# ── email: the project mailbox ──────────────────────────────────────────────────


class MailboxIn(BaseModel):
    """The whole mailbox, every save. The password alone may be left out, to
    keep the stored one — re-typing a password to add a recipient is how
    people end up pasting the wrong one."""

    enabled: bool = True
    address: str = Field(min_length=3, max_length=320)
    display_name: str = Field(default="", max_length=120)
    smtp_host: str = Field(min_length=1, max_length=255)
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_security: Literal["starttls", "ssl"] = "starttls"
    imap_host: str = Field(min_length=1, max_length=255)
    imap_port: int = Field(default=993, ge=1, le=65535)
    imap_folder: str = Field(default="INBOX", min_length=1, max_length=200)
    username: str = Field(min_length=1, max_length=320)
    password: str | None = Field(default=None, min_length=1, max_length=1000)
    recipients: list[str] = Field(default_factory=list, max_length=100)
    verify_sender: bool = True
    # Whether a listed sender may write first. Omitted, it keeps what was
    # saved, and a new mailbox takes it from the project: on when the
    # project's work runs through email, off otherwise.
    accept_new: bool | None = None


_HOST = re.compile(r"^[A-Za-z0-9.-]+$")


def _mailbox_view(session: Session, project: Project) -> dict:
    from yaaf.server.mail import service as mail
    from yaaf.server.mail import settings as mail_settings

    config = dict(mail_settings.project_config(project) or {})
    secret = config.get("password_secret")
    return {
        "configured": bool(config),
        "enabled": mail_settings.enabled(project),
        "missing": mail_settings.missing(project) if config else [],
        "config": {k: v for k, v in config.items() if k != "password_secret"},
        "password_set": bool(secret and _project_secret(session, project.id, secret)),
        "status": mail.status(session, project),
        "recipients": mail.recipients(session, project),
        # The project's side of it: whether its work runs through email, and so
        # whether this screen is what stands between it and a start.
        "needs_mail": bool(project.needs_mail),
        "start_refusal": mail_settings.start_refusal(project),
        "start_state": mail_settings.start_state(project),
        "status_now": project.status,
    }


@router.get("/projects/{project_id}/mail", dependencies=[authority.READ])
def project_mailbox(project_id: str, session: Session = Depends(db)) -> dict:
    """The project's mailbox: its settings (never the password), how its inbox
    reads are going, and what is queued or failed."""
    return _mailbox_view(session, _get_project(session, project_id))


@router.put("/projects/{project_id}/mail", dependencies=[authority.STEER])
def put_project_mailbox(project_id: str, body: MailboxIn,
                        session: Session = Depends(db)) -> dict:
    """Give the project an email address the CEO can write from.

    Validated whole, here and nowhere else: the generic project PATCH refuses
    the `mail` key, because the recipient list is the rule that decides who
    the project may write to, and a rule written without being checked is a
    rule nobody can trust.
    """
    from yaaf.core.crypto import encrypt
    from yaaf.server.mail import settings as mail_settings

    project = _get_project(session, project_id)
    address = mail_settings.normalise(body.address)
    if address is None:
        raise HTTPException(status_code=422,
                            detail=f"{body.address!r} is not an email address")
    for label, host in (("SMTP", body.smtp_host), ("IMAP", body.imap_host)):
        if not _HOST.match(host.strip()):
            raise HTTPException(
                status_code=422,
                detail=f"the {label} server should be a host name like mail.example.com "
                       "— no scheme, port or path")
    recipients: list[str] = []
    for raw in body.recipients:
        normal = mail_settings.normalise(raw)
        if normal is None:
            raise HTTPException(status_code=422,
                                detail=f"{raw!r} on the recipient list is not an email address")
        if normal == address:
            raise HTTPException(
                status_code=422,
                detail="the project's own address cannot be on its recipient list — the "
                       "CEO would be answering itself")
        if normal not in recipients:
            recipients.append(normal)
    if body.smtp_security == "starttls" and body.smtp_port == 465:
        raise HTTPException(
            status_code=422,
            detail="port 465 speaks TLS from the first byte: choose security 'ssl' for it, "
                   "or port 587 for STARTTLS")

    name = mail_settings.PASSWORD_SECRET
    existing = _project_secret(session, project.id, name)
    if existing is not None and existing.kind != "mailbox":
        raise HTTPException(
            status_code=409,
            detail=f"this project already has a credential named '{name}' that is not the "
                   "mailbox's; rename it under Secrets & variables first")
    if body.password is not None:
        if existing is None:
            session.add(Secret(id=ids.new_id(ids.SECRET), project_id=project.id, name=name,
                               ciphertext=encrypt(body.password), role_scopes=[],
                               kind="mailbox"))
        else:
            existing.ciphertext = encrypt(body.password)
            existing.role_scopes = []
    elif existing is None:
        raise HTTPException(status_code=422,
                            detail="a new mailbox needs its password")

    was = mail_settings.recipients_of(project)
    previous = mail_settings.project_config(project) or {}
    accept_new = (body.accept_new if body.accept_new is not None
                  else bool(previous.get("accept_new", project.needs_mail)))
    config = {
        "enabled": body.enabled,
        "address": address,
        "display_name": body.display_name.strip(),
        "smtp_host": body.smtp_host.strip().lower(),
        "smtp_port": body.smtp_port,
        "smtp_security": body.smtp_security,
        "imap_host": body.imap_host.strip().lower(),
        "imap_port": body.imap_port,
        "imap_folder": body.imap_folder.strip(),
        "username": body.username.strip(),
        "password_secret": name,
        "recipients": recipients,
        "verify_sender": body.verify_sender,
        "accept_new": accept_new,
    }
    if config != {**(mail_settings.project_config(project) or {}), "enabled": body.enabled} \
            or body.password is not None:
        from yaaf.core.models import MailboxState

        state = session.get(MailboxState, project.id)
        if state is not None:
            state.last_test = None  # a changed mailbox is an untested one
    project.integrations = {**(project.integrations or {}), mail_settings.KEY: config}
    _audit(session, project.id, "mail.configure", "project", project.id,
           {"address": address, "enabled": body.enabled,
            "recipients_added": [r for r in recipients if r not in was],
            "recipients_removed": [r for r in was if r not in recipients],
            "verify_sender": body.verify_sender,
            "accept_new": accept_new,
            "password_changed": body.password is not None})
    session.flush()
    return _mailbox_view(session, project)


@router.delete("/projects/{project_id}/mail", dependencies=[authority.STEER])
def delete_project_mailbox(project_id: str, session: Session = Depends(db)) -> dict:
    """Take the project's mailbox away. Threads and messages stay on the
    record; what was still queued fails on the loop's next pass, visibly."""
    from yaaf.server.mail import settings as mail_settings

    project = _get_project(session, project_id)
    integrations = dict(project.integrations or {})
    config = integrations.pop(mail_settings.KEY, None)
    project.integrations = integrations
    secret = _project_secret(session, project.id, (config or {}).get("password_secret")
                             or mail_settings.PASSWORD_SECRET)
    if secret is not None and secret.kind == "mailbox":
        session.delete(secret)
    _audit(session, project.id, "mail.remove", "project", project.id,
           {"address": (config or {}).get("address")})
    return {"removed": config is not None}


@router.post("/projects/{project_id}/mail/test", dependencies=[authority.STEER])
def test_project_mailbox(project_id: str, session: Session = Depends(db)) -> dict:
    """Log in to both servers, send nothing. A wrong password belongs on this
    screen, not in the CEO's first failed delivery. Works on a mailbox that is
    switched off, so it can be checked before it goes live."""
    from yaaf.core.models import MailboxState
    from yaaf.server.mail import settings as mail_settings
    from yaaf.server.mail import wire

    project = _get_project(session, project_id)
    if mail_settings.project_config(project) is None:
        raise HTTPException(status_code=422, detail="this project has no mailbox to test")
    cfg = mail_settings.resolve(session, project, even_if_off=True)
    if cfg is None:
        raise HTTPException(
            status_code=422,
            detail="the mailbox is missing " + (", ".join(mail_settings.missing(project))
                                                or "a password that decrypts"))
    result = wire.check(cfg)
    state = session.get(MailboxState, project.id)
    if state is None:
        state = MailboxState(project_id=project.id, last_uid=0, ignored=0)
        session.add(state)
    state.last_test = {"at": utcnow().isoformat(), **result}
    _audit(session, project.id, "mail.test", "project", project.id, {"ok": result["ok"]})
    return result


@router.post("/projects/{project_id}/mail/threads/{mail_thread}/reopen",
             dependencies=[authority.STEER])
def reopen_mail_thread(project_id: str, mail_thread: str,
                       session: Session = Depends(db)) -> dict:
    """Unfreeze a thread the exchange limit stopped. Replies held while it was
    frozen go to the CEO; the limit counts afresh from now."""
    from yaaf.server.mail import service as mail

    _get_project(session, project_id)
    found = mail.reopen(session, project_id, mail_thread)
    if found is None:
        raise HTTPException(status_code=404, detail="unknown email thread")
    _audit(session, project_id, "mail.thread_reopen", "mail_thread", found.id,
           {"counterpart": found.counterpart})
    return {"thread_id": found.id, "frozen": False}


def _require_secret_steer(session: Session, project_id: str | None) -> None:
    """A project's credentials are its chairs' to change; the platform's own
    — project_id null — are the instance admin's."""
    if project_id is None:
        authority.require_admin_here(session)
    else:
        authority.require_here(session, project_id, authority.Level.STEER)


# ── promised credentials ────────────────────────────────────────────────────────


class CredentialCheckIn(BaseModel):
    service: str = Field(min_length=1, max_length=120)
    values: dict[str, str] = Field(default_factory=dict)
    check: dict | None = None


@router.post("/credential_checks", dependencies=[authority.SIGNED_IN])
def credential_check(body: CredentialCheckIn) -> dict:
    """Test values before a project exists, from the creation form's "Save and
    test". Nothing is stored. A suggested check runs under the same fence as
    everywhere (credential_checks.run_suggested)."""
    from yaaf.server import credential_checks

    result, _ = credential_checks.test(body.service, body.values, body.check)
    return result


class PromisesIn(BaseModel):
    promised: list[PromisedCredential] = Field(default_factory=list, max_length=12)


@router.post("/credential_promises/resolve", dependencies=[authority.SIGNED_IN])
def resolve_promises(body: PromisesIn) -> list[dict]:
    """The cards the creation form draws for a draft's promised credentials,
    before the project exists: the catalog's fields for a service yaaf knows,
    the Founder's suggestion (and its fenced check) for one it does not."""
    from yaaf.server import credential_checks
    from yaaf.server.credential_needs import _field

    out = []
    for item in body.promised:
        entry = credential_checks.known(item.service)
        if entry is not None:
            out.append({"service": entry.service, "label": entry.label, "purpose": item.purpose,
                        "known": True, "fields": [f.view("catalog") for f in entry.fields],
                        "check": None})
            continue
        try:
            check = credential_checks.validate(item.check)
        except credential_checks.Refused:
            check = None
        fields = [f for f in (_field(raw, "suggested") for raw in item.fields) if f]
        out.append({"service": item.service, "label": item.label or item.service,
                    "purpose": item.purpose, "known": False,
                    "fields": [{k: v for k, v in f.items() if k != "secret_id"} for f in fields],
                    "check": check})
    return out


class CredentialValuesIn(BaseModel):
    #: {field key: value}; a file field's value is base64 of its bytes.
    values: dict[str, str] = Field(default_factory=dict)
    #: {field key: file name}, for file fields.
    filenames: dict[str, str] = Field(default_factory=dict)
    #: Fields the chairman adds: [{key, label, secret}].
    add_fields: list[dict] = Field(default_factory=list, max_length=12)


def _need(session: Session, project_id: str, need_id: str):
    from yaaf.core.models import CredentialNeed

    need = session.get(CredentialNeed, need_id)
    if need is None or need.project_id != project_id:
        raise HTTPException(status_code=404, detail="no such promised credential on this project")
    return need


def _need_view(session: Session, project_id: str, need_id: str) -> dict:
    from yaaf.server import credential_needs

    project = session.get(Project, project_id)
    return next(n for n in credential_needs.view(session, project) if n["id"] == need_id)


@router.put("/projects/{project_id}/credential_needs/{need_id}", dependencies=[authority.STEER])
def save_credential_need(project_id: str, need_id: str, body: CredentialValuesIn,
                         session: Session = Depends(db)) -> dict:
    """Give a promised credential its values. Each is stored as an ordinary
    project secret (through put_secret, so every rule a secret obeys holds),
    granted to the roles the promise named. A service yaaf knows is tested at
    once; one it does not is "saved, not tested" until he runs the check."""
    from yaaf.server import credential_checks, credential_needs

    need = _need(session, project_id, need_id)
    if body.add_fields:
        credential_needs.add_fields(need, body.add_fields)
    roles = need.roles or sorted(policy.roles_on_project(session, project_id))
    keys = {f["key"]: f for f in need.fields}
    for key, value in body.values.items():
        f = keys.get(key)
        if f is None or not value:
            continue
        put_secret(SecretIn(project_id=project_id, name=key, value=value, role_scopes=roles,
                            kind="service",
                            filename=(body.filenames.get(key) or "") if f["file"] else None,
                            visibility=None if f["secret"] or f["file"] else "plain"), session)
    session.flush()
    held = credential_needs.values_of(session, need)
    # A field he added himself is an extra, not a requirement: an empty one
    # does not hold the credential back.
    if all(f["key"] in held for f in need.fields if f["origin"] != "user"):
        if credential_checks.known(need.service):
            credential_needs.run_check(session, need)
        elif need.status in ("needed", "waived"):
            need.status = "saved"
    _audit(session, project_id, "credential_need.save", "credential_need", need.id,
           {"service": need.service, "fields": sorted(body.values), "added": len(body.add_fields)})
    session.flush()
    return _need_view(session, project_id, need.id)


@router.post("/projects/{project_id}/credential_needs/{need_id}/check",
             dependencies=[authority.STEER])
def check_credential_need(project_id: str, need_id: str, session: Session = Depends(db)) -> dict:
    """Run its test now: the catalog's verified one, or the suggested call he
    was shown. Only on his press — a suggested call never runs on its own."""
    from yaaf.server import credential_needs

    need = _need(session, project_id, need_id)
    result = credential_needs.run_check(session, need)
    _audit(session, project_id, "credential_need.check", "credential_need", need.id,
           {"service": need.service, "ok": result["ok"], "kind": result["kind"]})
    session.flush()
    return _need_view(session, project_id, need.id)


@router.post("/secrets", dependencies=[authority.IN_HANDLER])
def put_secret(body: SecretIn, session: Session = Depends(db)) -> dict:
    from yaaf.core.crypto import encrypt

    _require_secret_steer(session, body.project_id)

    # The kind stays in the model's pattern so this sentence, not a validation
    # error, answers a chairman who reaches for the old door.
    if body.kind == "billing":
        raise HTTPException(
            status_code=422,
            detail="A secret's kind is fixed at creation. Manage LLM credentials in Settings, "
                   "then select one for the project",
        )

    # The platform owns YAAF_* inside a sandbox, and role credentials are merged
    # into the run's environment last — so a credential named `yaaf-api-token`
    # silently replaces the per-run token and the run loses the platform.
    if is_reserved(env_var_name(body.name)):
        raise HTTPException(
            status_code=422,
            detail=f"'{body.name}' would be injected as {env_var_name(body.name)}, and "
                   "YAAF_* belongs to the platform inside a sandbox — a credential on one "
                   "of those names would overwrite the run's own. Pick another name")

    # Most secrets are opaque strings nobody here can judge. A data source's
    # address is the exception: the runner refuses to mount anything that is
    # not a full URL, and that refusal only reaches the chairman inside an
    # agent's run summary, hours later. Judge it at the door instead — this is
    # the door an imported setup file comes through, credential by credential.
    value = body.value
    source = _data_source_using(session, body.project_id, body.name)
    if source is not None and value is not None:
        _parse_source_url(
            value,
            f"'{body.name}' is the address of data source '{source}' — it needs a full URL "
            "like https://host:3845/mcp, not a bare hostname or a token",
        )
        value = value.strip()  # a pasted trailing newline breaks the mount too

    existing = session.execute(
        select(Secret).where(Secret.project_id == body.project_id, Secret.name == body.name)
    ).scalar_one_or_none()
    # A file credential and a string one are stored differently (base64 vs the
    # value), so which one this is has to be settled before anything is
    # encrypted — and it is settled once, at creation.
    as_file = body.filename is not None or bool(existing and existing.filename)
    filename = existing.filename if existing else None
    if existing and body.filename is not None and not existing.filename:
        raise HTTPException(
            status_code=422,
            detail=f"a credential's shape is fixed at creation — '{body.name}' was stored "
                   "as a string; store a new file credential instead")
    if as_file and value is not None:
        try:
            decoded = credential_files.decode(value)
            filename = credential_files.check_filename(
                (body.filename or "").strip()
                or filename
                or credential_files.default_filename(env_var_name(body.name), decoded))
        except credential_files.BadCredentialFile as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    elif as_file and body.filename:
        try:
            filename = credential_files.check_filename(body.filename.strip())
        except credential_files.BadCredentialFile as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    elif value is not None and source is None and credential_files.looks_like_a_file(value):
        # The failure this replaces: a service-account JSON stored as a string
        # arrives as a variable holding JSON where the library expects a path,
        # and the error the agent reports names a missing file.
        raise HTTPException(
            status_code=422,
            detail=f"'{body.name}' looks like the contents of a file, not a value. Store "
                   "it as a file credential and agents receive the path to it: "
                   "`yaaf set-secret --from-file`, or the file picker in Settings")

    # Every path that writes role_scopes asks the same question, and this one
    # was not asking it at all: the Settings table offered all thirty-one
    # library roles and stored whichever were ticked, including roles this
    # project never hired.
    if body.role_scopes and set(body.role_scopes) & {"deploy", "preview"}:
        # The reserved Code Factory scope: the platform deploys production with
        # this credential, and no seat ever receives it — so it is granted to
        # "deploy" alone, never alongside a role.
        if len(set(body.role_scopes)) > 1:
            raise HTTPException(
                status_code=422,
                detail="a deploy credential is granted to 'deploy' or 'preview' alone; "
                       "adding a role would put its keys in that seat's sandbox")
    elif body.role_scopes:
        try:
            policy.check_roles_on_project(session, body.project_id, body.role_scopes)
        except policy.Refusal as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    if body.visibility == "plain":
        # A list row shows a plain value whole, so "plain" is refused wherever
        # whole would be wrong: a file (bytes, not a line of text), a
        # credential something else owns, and anything that pays for models.
        if as_file:
            raise HTTPException(
                status_code=422,
                detail=f"'{body.name}' is a file credential — the list shows its name and "
                       "size, never its contents, so it stays secret")
        owner = _secret_owner(session, body.project_id, body.name)
        if owner is not None:
            raise HTTPException(
                status_code=422,
                detail=f"'{body.name}' belongs to {owner} and stays masked — change it there")
        if body.project_id is None or (existing is not None and (
                existing.kind == "billing" or existing.llm_mode is not None)):
            raise HTTPException(
                status_code=422,
                detail="only a project's own service credentials can be plain values")

    if existing:
        if existing.llm_mode is not None:
            raise HTTPException(status_code=422, detail="Manage LLM credentials in Settings")
        if body.kind is not None and body.kind != existing.kind:
            raise HTTPException(
                status_code=422,
                detail="a secret's kind is fixed at creation — store a new secret instead",
            )
        if existing.kind == "mailbox" and body.role_scopes:
            # The project mailbox's password. Granting it would put the
            # project's SMTP login in a sandbox, and an agent holding it could
            # email anybody — the recipient list exists only because sending is
            # the platform's act, not the agent's.
            raise HTTPException(
                status_code=422,
                detail="the project mailbox's password cannot be granted to roles: the "
                       "platform sends the CEO's email itself, to the recipient list "
                       "only — an agent holding the login could write to anybody",
            )
        if existing.kind == "billing" and body.role_scopes:
            # Reachable only for the Founder's own platform row, which is
            # kind='billing' without an llm_mode. Still never role-granted.
            raise HTTPException(
                status_code=422,
                detail="billing credentials cannot be granted to roles: the billing path "
                       "already injects them into every run — a grant would hand agents "
                       "the raw model credential",
            )
        rotated = False
        if value is not None:
            existing.ciphertext = encrypt(value)
            existing.filename = filename  # a rotated file may be named differently
            rotated = True
        was = list(existing.role_scopes or [])
        if body.role_scopes is not None:
            existing.role_scopes = body.role_scopes
        was_visibility = existing.visibility or "secret"
        if body.visibility is not None:
            existing.visibility = body.visibility
        now = list(existing.role_scopes or [])
        if rotated:
            action = "secret.rotate"
        elif sorted(was) != sorted(now):
            action = "secret.rescope"
        elif was_visibility != existing.visibility:
            action = "secret.visibility"
        else:
            action = "secret.rescope"
        _audit(session, body.project_id, action, "secret", existing.id,
               {"name": existing.name, "role_scopes": now, "was": was,
                "visibility": existing.visibility, "was_visibility": was_visibility})
        return {"id": existing.id, "rotated": rotated, "role_scopes": existing.role_scopes,
                "filename": existing.filename, "visibility": existing.visibility}
    if value is None:
        raise HTTPException(status_code=422, detail="a new secret needs a value")
    kind = "service"  # the only kind this door creates; billing was refused above
    row = Secret(
        id=ids.new_id(ids.SECRET),
        project_id=body.project_id,
        name=body.name,
        ciphertext=encrypt(value),
        role_scopes=body.role_scopes or [],
        kind=kind,
        filename=filename,
        visibility=body.visibility or "secret",
    )
    session.add(row)
    _audit(session, body.project_id, "secret.create", "secret", row.id,
           {"name": body.name, "role_scopes": row.role_scopes, "kind": kind,
            "filename": filename, "visibility": row.visibility})
    return {"id": row.id, "rotated": False, "role_scopes": row.role_scopes, "kind": kind,
            "filename": row.filename, "visibility": row.visibility}


# ── MCP clients ─────────────────────────────────────────────────────────────────


class McpClientIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    # Always the person minting it. Kept so an older CLI that sends it still
    # works when it names you, and is refused when it names anybody else.
    chairman_email: str | None = None
    # At least one, because a token with no scope is a credential that exists
    # to be widened later — and widening is the failure mode this table exists
    # to make deliberate.
    scopes: list[str] = Field(min_length=1)


@router.post("/mcp_clients", dependencies=[authority.SIGNED_IN])
def create_mcp_client(body: McpClientIn, session: Session = Depends(db),
                      person: Person = Depends(person_auth)) -> dict:
    """Mint a token for a model client. The plaintext is shown once, here.

    This is the only place a person's authority is ever narrowed rather than
    copied: their own credential stays where it is, and what leaves is a
    scoped, revocable, attributable credential that names them.

    Only ever for yourself — an instance admin included. Running the box is
    not acting as the people on it, and a model holding a grant in somebody
    else's name would be exactly that.
    """
    from yaaf.core.tokens import mint_mcp
    from yaaf.server.identity import normalise_email

    unknown = sorted(set(body.scopes) - set(MCP_SCOPES))
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"unknown scope(s) {', '.join(unknown)}; valid: {', '.join(MCP_SCOPES)}",
        )
    if body.chairman_email and normalise_email(body.chairman_email) != person.email:
        raise HTTPException(
            status_code=403,
            detail="a model client acts for the person who mints it; sign in as them")
    chairman = session.get(User, person.id)

    plaintext, token_hash = mint_mcp()
    row = McpClient(
        id=ids.new_id(ids.MCP_CLIENT),
        name=body.name,
        user_id=chairman.id,
        scopes=sorted(set(body.scopes)),
    )
    session.add(row)
    session.flush()
    # A CLI token is one row in the same table an OAuth access token lands in,
    # with no expiry and no audience. One validation path serves both, so a
    # rule proven for the browser holds for the terminal.
    session.add(McpToken(
        id=ids.new_id(ids.MCP_TOKEN), client_id=row.id, kind="static",
        token_hash=token_hash,
    ))
    _audit(session, None, "mcp_client.create", "mcp_client", row.id,
           {"name": row.name, "scopes": row.scopes})
    return {
        "id": row.id,
        "name": row.name,
        "scopes": row.scopes,
        "token": plaintext,
        "note": "Store this now — only its hash is kept, and it is never shown again.",
    }


@router.get("/mcp_clients", dependencies=[authority.SIGNED_IN])
def list_mcp_clients(session: Session = Depends(db),
                     person: Person = Depends(person_auth)) -> list[dict]:
    """Your own clients — and, for an instance admin, everybody's, because
    revoking a departed colleague's laptop is running the box."""
    query = select(McpClient).order_by(McpClient.created_at)
    if not person.is_admin:
        query = query.where(McpClient.user_id == person.id)
    return [
        {"id": c.id, "name": c.name, "user_id": c.user_id, "scopes": c.scopes,
         "created_at": c.created_at, "last_used_at": c.last_used_at,
         "revoked_at": c.revoked_at}
        for c in session.execute(query).scalars()
    ]


@router.delete("/mcp_clients/{client_id}", dependencies=[authority.IN_HANDLER])
def revoke_mcp_client(client_id: str, session: Session = Depends(db),
                      person: Person = Depends(person_auth)) -> dict:
    """Revoke, never delete: the audit trail names this client forever, so the
    row it names has to survive to be readable."""
    row = session.get(McpClient, client_id)
    if row is None or not authority.owns(person, row.user_id, admin_may=True):
        raise HTTPException(status_code=404, detail="unknown MCP client")
    if row.revoked_at is None:
        row.revoked_at = utcnow()
        # And every token issued under it. Revoking the grant while its access
        # token still validates would be a button that looks like it worked.
        for token_row in session.execute(
                select(McpToken).where(McpToken.client_id == row.id)).scalars():
            token_row.revoked_at = token_row.revoked_at or utcnow()
        _audit(session, None, "mcp_client.revoke", "mcp_client", row.id, {"name": row.name})
    return {"id": row.id, "name": row.name, "revoked_at": row.revoked_at}
