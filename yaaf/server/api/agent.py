"""The agent-facing API — lana's plan.py/memory.py/slack.py, hardened.

Every endpoint authenticates a per-run token and enforces the constitution
through :mod:`yaaf.server.policy`. An agent cannot be talked out of rules it
never held: they live here, server-side, not in its prompt.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import re
import weakref
from datetime import datetime, timedelta
from typing import Literal

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from yaaf.core import ids, shape
from yaaf.core.constitution import ConstitutionDoc, effective, propose_amendment
from yaaf.core.db import notify
from yaaf.core.models import (
    Account,
    Agent,
    AgentKind,
    Approval,
    ApprovalKind,
    ApprovalStatus,
    AuditLog,
    Channel,
    ChannelKind,
    ChannelRead,
    Commitment,
    CommitmentStatus,
    Decision,
    Evidence,
    EvidenceKind,
    EvidenceProvenance,
    Hypothesis,
    HypothesisStatus,
    LedgerEntry,
    LedgerKind,
    Memory,
    Message,
    Project,
    ProjectMode,
    Recurrence,
    Requirement,
    RequirementEdge,
    RequirementStatus,
    ResultFor,
    Review,
    ReviewStatus,
    Role,
    RoleVersion,
    Run,
    RunKind,
    RunQueue,
    Secret,
    SideEffect,
    SideEffectStatus,
    SuccessTestKind,
    Suggestion,
    Task,
    TaskStatus,
    Team,
    ToolPermission,
    VerificationStatus,
    utcnow,
)
from yaaf.server import (
    acting,
    activity,
    datasource_tools,
    intent,
    policy,
    standing,
    typing_state,
    writing,
)
from yaaf.server.contextpack import _speaker
from yaaf.server.deps import RunContext, db, run_auth
from yaaf.server.notify import (
    Attention,
    chairman_notify,
    inbox_line,
    inbox_url,
    project_link,
)
from yaaf.server.policy import Correctable, Refusal
from yaaf.server.refs import ResolvingRoute
from yaaf.server.rows import approval_row, approval_undo, chairman_time


async def _the_agent_acts(ctx: RunContext = Depends(run_auth)) -> None:
    """Bind the run's agent as the actor for everything this request records.

    Most of this surface writes `agent:<id>` by hand, but a few verbs reach
    into the chairman's own helpers — a CEO hiring goes through `admin.add_team`,
    a directive through the scope verbs — and those read the actor from
    `yaaf.server.acting`. Before this, they found nothing bound and fell back to
    "user:admin", so the record said the chairman made every hire the CEO made.
    Async for the reason `identity.signed_in` gives.
    """
    acting.bind(acting.agent(ctx.agent.id))


#: What the talk lane may still do while his last word is not an order: answer
#: him, ask him, show it is typing, book what it spent, keep its own notes, say
#: a key is broken, answer his note. Data source calls go through, and the
#: gateway refuses a write tool itself. `/messages` is held to the boardroom
#: in `post_message`: telling the team to do something is acting.
TALK_OPEN_PATHS = frozenset({
    "/agent/typing", "/agent/chat_usage", "/agent/messages", "/agent/asks",
    "/agent/asks/close", "/agent/memory", "/agent/heads_up", "/agent/model-token",
    "/agent/credentials/report",
})
TALK_OPEN_PREFIXES = ("/agent/notes/", "/agent/mcp/")


def waits_for_his_word(session: Session, run: Run) -> intent.Standing | None:
    """Why the talk lane may not act now, or None: his newest line is not an
    order or an approval (yaaf.server.intent). Only the talk lane: a work run
    carries on with what was already decided. What he is talking about is held
    from every run, on the decision itself (`_not_while_he_decides`)."""
    from yaaf.server.dispatcher import TALK_RUN_KINDS

    if run.kind not in TALK_RUN_KINDS:
        return None
    standing = intent.standing(session, run.project_id, keep=True)
    return None if standing.acts else standing


def _talk_waits_for_his_word(request: Request, ctx: RunContext = Depends(run_auth),
                             session: Session = Depends(db)) -> None:
    """26 November 2026: he vented about the blog's pictures, and the CEO answered
    by drawing new ones on a paid key and uploading one to his site; he wrote
    "you may not change anything", and it drafted a new brief. In the talk lane
    a call that changes something waits for an order. The sandbox refuses the
    other half — scripts and file writes — on the same reading (chat_entry)."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    path = request.url.path
    if path in TALK_OPEN_PATHS or path.startswith(TALK_OPEN_PREFIXES):
        return
    held = waits_for_his_word(session, ctx.run)
    if held is not None:
        raise Refusal(intent.refusal(held), status_code=409)


# Every name an agent was handed (R-01, #12, a team, a colleague, a room) is
# swapped for the id it names before any route reads the request (refs.py).
router = APIRouter(route_class=ResolvingRoute,
                   dependencies=[Depends(_the_agent_acts), Depends(_talk_waits_for_his_word)])

WAKE_CHANNEL = "yaaf_wake"


def _task_view(task: Task) -> dict:
    return {
        "id": task.id,
        "team_id": task.team_id,
        "parent_task_id": task.parent_task_id,
        "assignee_agent_id": task.assignee_agent_id,
        "title": task.title,
        "goal": task.goal,
        "success_test": task.success_test,
        "produces_external_evidence": task.produces_external_evidence,
        "result_for": task.result_for or ResultFor.TEAM,
        "status": task.status,
        "blocked_reason": task.blocked_reason,
        **({"blocked_on": task.blocked_on} if task.blocked_on else {}),
        "claimed_by_agent_id": task.claimed_by_agent_id,
        "hypothesis_id": task.hypothesis_id,
        # What this work is FOR. Outside Explore a task must name a requirement,
        # and there was no read anywhere that returned one — so the only way to
        # supply the mandatory field was to guess an id and eat the 404.
        "requirement_id": task.requirement_id,
        "not_before": task.not_before.isoformat() if task.not_before else None,
    }


@router.get("/whoami")
def whoami(ctx: RunContext = Depends(run_auth), session: Session = Depends(db)) -> dict:
    team = None
    if ctx.agent.team_id:
        team = {"id": ctx.agent.team_id, "is_lead": policy.is_lead(session, ctx.agent)}
    return {
        "agent_id": ctx.agent.id,
        "name": ctx.agent.name,
        "kind": ctx.agent.kind,
        "project_id": ctx.project.id,
        "project_status": ctx.project.status,
        "team": team,
        "run_id": ctx.run.id,
    }


@router.post("/model-token")
def model_token(ctx: RunContext = Depends(run_auth), session: Session = Depends(db)) -> dict:
    """A fresh model token for a run whose provider is paid with a key file
    the control plane mints from (Vertex; yaaf.core.model_tokens). The run
    asks before its own expires; the key file itself never leaves here. Only
    for the provider the run was leased on, and only while it runs — a
    finished run's token is refused at the door like every other call."""
    from fastapi import HTTPException

    from yaaf.core import model_tokens, project_credentials
    from yaaf.core.crypto import decrypt
    from yaaf.runtimes.providers import PROVIDERS

    seller = PROVIDERS.get(ctx.run.provider or "")
    if seller is None or not seller.mints_tokens:
        raise HTTPException(status_code=409, detail="this run's model credential is a key, "
                                                    "not one that mints tokens")
    # The fallback counts as held here whether or not a failover is still on:
    # a run leased onto it during an outage keeps running after the billing
    # provider recovers, and its next token must not read as a dead key.
    secret = project_credentials.credential_for(session, ctx.project, seller.name,
                                                fallback=True, agent=ctx.agent)
    if secret is None:
        raise HTTPException(status_code=409, detail=f"this project no longer pays {seller.label}")
    try:
        token, expires = model_tokens.mint(seller.name, decrypt(secret.ciphertext))
    except model_tokens.MintError as exc:
        raise HTTPException(status_code=502 if exc.kind == "transient" else 409,
                            detail=str(exc)) from exc
    return {"token": token, "expires_at": int(expires)}


@router.get("/context")
def context_pack(ctx: RunContext = Depends(run_auth), session: Session = Depends(db)) -> dict:
    from yaaf.server.contextpack import build_context_pack

    return build_context_pack(session, ctx.run, ctx.agent, ctx.project)


# ── board & tasks ───────────────────────────────────────────────────────────────


@router.get("/board")
def board(ctx: RunContext = Depends(run_auth), session: Session = Depends(db)) -> dict:
    if ctx.agent.kind == "ceo":
        tasks = policy.open_top_level_tasks(session, ctx.project.id)
        done_recent = session.execute(
            select(Task)
            .where(
                Task.project_id == ctx.project.id,
                Task.parent_task_id.is_(None),
                Task.status.in_([TaskStatus.DONE, TaskStatus.KILLED]),
            )
            .order_by(Task.updated_at.desc())
            .limit(10)
        ).scalars()
    else:
        # Own team, plus anything anywhere waiting on a read this agent can
        # give. A reviewer sits on its own team by design, so a board filtered
        # to team_id showed it nothing — it was woken for work it could not
        # see, which is worse than not being woken at all.
        visible = Task.team_id == ctx.agent.team_id
        if policy.is_review_seat(session, ctx.agent):
            visible = or_(visible, and_(
                Task.status == TaskStatus.REVIEW,
                Task.claimed_by_agent_id != ctx.agent.id,
            ))
        tasks = session.execute(
            select(Task).where(
                Task.project_id == ctx.project.id,
                visible,
                Task.status.in_(policy.OPEN_TASK_STATUSES),
            )
        ).scalars()
        done_recent = session.execute(
            select(Task)
            .where(
                Task.team_id == ctx.agent.team_id,
                Task.status.in_([TaskStatus.DONE, TaskStatus.KILLED]),
            )
            .order_by(Task.updated_at.desc())
            .limit(10)
        ).scalars()
    return {
        "open": [_task_view(t) for t in tasks],
        "recently_closed": [_task_view(t) for t in done_recent],
    }


@router.get("/activity")
def activity_rollup(since: str = "today", until: str | None = None,
                    ctx: RunContext = Depends(run_auth),
                    session: Session = Depends(db)) -> dict:
    """Who spent the runs, and on what.

    Asked "who did those 15 runs today", a CEO with no way to look said
    "honestly, I can see the totals but not a name-by-name ledger", estimated
    six of its own, and had spent twelve. Every figure it needed was already in
    the database and on the chairman's own screen; no route carried it to the
    one agent being asked. This is that route.

    Scoped the way `/board` is: the CEO reads the project, a lead reads its own
    team, everyone else reads themselves. Nobody is handed a denominator they
    cannot account for — the totals narrow with the rows.
    """
    cons = effective(session, ctx.project.id)
    try:
        start, end, label = activity.resolve_window(cons.timezone, since, until)
    except activity.WindowError as exc:
        raise Correctable(str(exc), status_code=422) from exc

    if ctx.agent.kind == AgentKind.CEO:
        visible = None
    elif policy.is_lead(session, ctx.agent):
        visible = [a.id for a in policy.team_agents(session, ctx.agent.team_id)]
    else:
        visible = [ctx.agent.id]
    return {
        "window": label,
        **activity.roster_activity(session, ctx.project, start, end, agent_ids=visible),
    }


class TaskCreate(BaseModel):
    team_id: str
    title: str = Field(min_length=4, max_length=300)
    goal: str = Field(min_length=10, max_length=10_000)
    success_test: dict
    produces_external_evidence: bool = False
    # Who the result is written for. Absent on a subtask: its parent's.
    result_for: Literal["team", "chairman", "outside"] | None = None
    parent_task_id: str | None = None
    assignee_agent_id: str | None = None
    hypothesis_id: str | None = None
    requirement_id: str | None = None
    not_before: datetime | None = None


@router.post("/tasks")
def create_task(
    body: TaskCreate, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    cons = effective(session, ctx.project.id)
    requirement = None
    if body.requirement_id is not None:
        requirement = session.get(Requirement, body.requirement_id)
        if requirement is None or requirement.project_id != ctx.project.id:
            raise Correctable("Unknown requirement.", status_code=404)
    # A subtask inherits what its parent is for: a lead decomposing work cannot
    # quietly point half of it at something else.
    result_for = body.result_for
    if body.parent_task_id is not None:
        parent = session.get(Task, body.parent_task_id)
        if requirement is None and parent is not None and parent.requirement_id:
            requirement = session.get(Requirement, parent.requirement_id)
        # An assignment is written for whoever the work it serves is for,
        # unless the lead says otherwise (a teammate's piece of a chairman's
        # report is usually for the lead who assembles it).
        if result_for is None and parent is not None:
            result_for = parent.result_for
    policy.check_task_create(
        session,
        cons,
        ctx.project,
        ctx.agent,
        team_id=body.team_id,
        parent_task_id=body.parent_task_id,
        success_test=body.success_test,
        produces_external_evidence=body.produces_external_evidence,
        hypothesis_id=body.hypothesis_id,
        requirement=requirement,
        not_before=body.not_before,
    )
    if body.parent_task_id is not None:
        if body.assignee_agent_id is None:
            raise Correctable("A subtask is an assignment: set assignee_agent_id.")
        assignees = {a.id for a in policy.team_agents(session, body.team_id)}
        if body.assignee_agent_id not in assignees:
            raise Correctable("Assignee must be a member of the team.", status_code=422)
    elif body.assignee_agent_id is not None:
        raise Correctable(
            "Team tasks are not assigned to individuals — the team's lead claims them and "
            "decides who does what (including decomposing into assignments). Drop "
            "assignee_agent_id."
        )
    policy.check_someone_can_claim(session, ctx.agent, session.get(Team, body.team_id),
                                   body.assignee_agent_id)
    task = Task(
        id=ids.new_id(ids.TASK),
        project_id=ctx.project.id,
        team_id=body.team_id,
        parent_task_id=body.parent_task_id,
        assignee_agent_id=body.assignee_agent_id,
        created_by_agent_id=ctx.agent.id,
        hypothesis_id=body.hypothesis_id,
        requirement_id=requirement.id if requirement else None,
        title=body.title,
        goal=body.goal,
        success_test=body.success_test,
        produces_external_evidence=body.produces_external_evidence,
        result_for=result_for,
        not_before=body.not_before,
    )
    session.add(task)
    policy.record_task_event(session, task, TaskStatus.READY, f"agent:{ctx.agent.id}",
                             from_status=None)
    # Accepted scope becomes live scope the moment work exists for it, so the
    # burn-up and the review can tell "nobody has started" from "in flight".
    if requirement is not None and requirement.status == RequirementStatus.PENDING:
        policy.record_requirement_event(session, requirement, RequirementStatus.IN_PROGRESS,
                                        f"agent:{ctx.agent.id}", note=f"work created: {task.id}")
        requirement.status = RequirementStatus.IN_PROGRESS
    notify(session, WAKE_CHANNEL, ctx.project.id)
    return _task_view(task)


@router.post("/tasks/{task_id}/claim")
def claim_task(
    task_id: str, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    task = session.get(Task, task_id)
    if task is None or task.project_id != ctx.project.id:
        raise Correctable("Unknown task.", status_code=404)
    policy.check_task_claim(session, ctx.project, ctx.agent, task)
    from_status = task.status
    task.status = TaskStatus.CLAIMED
    task.claimed_by_agent_id = ctx.agent.id
    task.claimed_at = utcnow()
    task.claim_run_id = ctx.run.id
    policy.record_task_event(session, task, TaskStatus.CLAIMED, f"agent:{ctx.agent.id}",
                             from_status=from_status)
    return _task_view(task)


class TaskComplete(BaseModel):
    evidence: str


@router.post("/tasks/{task_id}/complete")
def complete_task(
    task_id: str,
    body: TaskComplete,
    ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    task = session.get(Task, task_id)
    if task is None or task.project_id != ctx.project.id:
        raise Correctable("Unknown task.", status_code=404)
    policy.check_task_complete(session, ctx.project, ctx.agent, task, body.evidence)
    from_status = task.status
    task.completion_evidence = body.evidence.strip()

    if task.success_test.get("type") == SuccessTestKind.COMMAND:
        # The claimant never self-reports a command result: the platform runs it.
        task.status = TaskStatus.CHECKING
        policy.record_task_event(session, task, TaskStatus.CHECKING, f"agent:{ctx.agent.id}",
                                 from_status=from_status)
        session.add(
            RunQueue(
                id=ids.new_id(ids.RUN),
                project_id=ctx.project.id,
                agent_id=None,
                kind=RunKind.SUCCESS_CHECK,
                trigger={"type": "success_check", "task_id": task.id},
                task_id=task.id,
            )
        )
        outcome = "checking"
    elif policy.review_is_owed(session, ctx.project, task):
        # An observable test used to close on the claimant's own word, and 80%
        # of those closes were never sampled. Where the chairman asked for an
        # independent read, the task now waits for somebody who did not write
        # it instead.
        task.status = TaskStatus.REVIEW
        policy.record_task_event(session, task, TaskStatus.REVIEW, f"agent:{ctx.agent.id}",
                                 from_status=from_status)
        outcome = "review"
    else:
        task.status = TaskStatus.DONE
        policy.record_task_event(session, task, TaskStatus.DONE, f"agent:{ctx.agent.id}",
                                 from_status=from_status)
        outcome = "done"
    notify(session, WAKE_CHANNEL, ctx.project.id)
    return {"task_id": task.id, "status": outcome}


class TaskReview(BaseModel):
    ok: bool
    notes: str = Field(min_length=10)

    @field_validator("notes")
    @classmethod
    def _not_blank(cls, raw: str) -> str:
        # min_length counts spaces. "          " is ten characters and no reasons.
        if len(raw.strip()) < 10:
            raise ValueError("say what you found; whitespace is not a review")
        return raw.strip()


class ChangeOpen(BaseModel):
    task_id: str
    branch: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=3, max_length=300)
    summary: str = Field(min_length=10, max_length=20_000)


@router.post("/changes")
def open_change(body: ChangeOpen, ctx: RunContext = Depends(run_auth),
                session: Session = Depends(db)) -> dict:
    """Code Factory: ask the platform to open a pull request for the branch you
    pushed. It opens it with its own token, counts its size from GitHub, and
    merges it — itself, pinned to the head it checked — once every gate is
    green. You never merge."""
    from yaaf.server import changes

    change = changes.open_change(session, ctx.project, ctx.agent, task_id=body.task_id,
                                 branch=body.branch, title=body.title, summary=body.summary)
    return changes.view(change)


@router.get("/changes")
def list_changes(ctx: RunContext = Depends(run_auth),
                 session: Session = Depends(db)) -> dict:
    from yaaf.server import changes

    changes.require_factory(ctx.project)
    return {"changes": changes.listing(session, ctx.project, live_only=True)}


class ChangeReview(BaseModel):
    # Checked by `changes.review`, which says what the two words are rather
    # than returning a schema error an agent has to decode.
    verdict: str = Field(min_length=1, max_length=16)
    # Signing only: what you accept on purpose. Weaker tests need a reason;
    # each new package you checked, by name.
    allow_weaker_tests: str | None = Field(default=None, max_length=2000)
    allow_packages: list[str] = Field(default_factory=list, max_length=50)
    allow_ci_change: str | None = Field(default=None, max_length=2000)
    allow_worse_health: str | None = Field(default=None, max_length=2000)
    note: str = Field(min_length=1, max_length=4000)


@router.post("/changes/{change_id}/review")
def review_change(change_id: str, body: ChangeReview, ctx: RunContext = Depends(run_auth),
                  session: Session = Depends(db)) -> dict:
    """A challenge seat's verdict on somebody else's change, pinned to the head
    commit it read. A later push clears it."""
    from yaaf.core.models import Change
    from yaaf.server import changes

    change = session.get(Change, change_id)
    if change is None or change.project_id != ctx.project.id:
        raise Correctable("Unknown change.", status_code=404)
    return changes.review(session, ctx.project, change, ctx.agent,
                          verdict=body.verdict, note=body.note,
                          allow_weaker_tests=body.allow_weaker_tests,
                          allow_packages=body.allow_packages,
                          allow_ci_change=body.allow_ci_change,
                          allow_worse_health=body.allow_worse_health)


class ReleasePropose(BaseModel):
    version: str = Field(min_length=5, max_length=32)
    title: str = Field(min_length=3, max_length=300)


@router.post("/releases")
def propose_release(body: ReleasePropose, ctx: RunContext = Depends(run_auth),
                    session: Session = Depends(db)) -> dict:
    """Code Factory: propose shipping everything merged since the last release.
    The platform decides whether it waits for the chairman, deploys it itself,
    watches it, and rolls it back itself if the guard breaks."""
    from yaaf.server import releases

    release = releases.propose(session, ctx.project, ctx.agent, version=body.version,
                               title=body.title)
    return releases.view(release)


class EnvironmentSet(BaseModel):
    name: str = Field(pattern=r"^(production|staging|preview)$")
    deploy: str = Field(min_length=3, max_length=2000)
    health_url: str = Field(min_length=1, max_length=2000)
    page_url: str | None = Field(default=None, max_length=2000)
    reason: str = Field(min_length=5, max_length=1000)

    @field_validator("health_url", "page_url")
    @classmethod
    def _web_address(cls, value: str | None) -> str | None:
        # Said in the handler's words rather than as a pattern, so the
        # surface's patterned fields stay alternations of literals.
        if value is not None and not re.match(r"^https?://", value):
            raise Correctable("A health or page URL starts with http:// or https://.",
                          status_code=422)
        return value


@router.post("/environments")
def environment_set(body: EnvironmentSet, ctx: RunContext = Depends(run_auth),
                    session: Session = Depends(db)) -> dict:
    """Code Factory: write where the software runs. Under "approve_first" a
    production or staging command written here runs only after the chairman
    approves a release that shows it to him; under "autonomous", as written."""
    from yaaf.server import releases

    return releases.set_environment(session, ctx.project, ctx.agent, body.name,
                                    deploy=body.deploy, health_url=body.health_url,
                                    page_url=body.page_url, reason=body.reason)


@router.get("/releases")
def list_releases(ctx: RunContext = Depends(run_auth),
                  session: Session = Depends(db)) -> dict:
    from yaaf.server import changes, releases

    changes.require_factory(ctx.project)
    return releases.listing(session, ctx.project)


class PostmortemIn(BaseModel):
    text: str = Field(min_length=1, max_length=20_000)


@router.post("/incidents/{incident_id}/postmortem")
def incident_postmortem(incident_id: str, body: PostmortemIn,
                        ctx: RunContext = Depends(run_auth),
                        session: Session = Depends(db)) -> dict:
    """The CEO writes what happened, why, and what changes — beside the
    platform's own timeline, which it cannot edit — and the incident closes."""
    from yaaf.core.models import Incident
    from yaaf.server import releases

    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal("The CEO writes the postmortem: it is the project's account of "
                      "itself, not one desk's.", status_code=403)
    incident = session.get(Incident, incident_id)
    if incident is None or incident.project_id != ctx.project.id:
        raise Correctable("Unknown incident.", status_code=404)
    releases.write_postmortem(session, ctx.project, incident, body.text)
    return releases.incident_view(incident)


@router.get("/requirements")
def requirements_list(ctx: RunContext = Depends(run_auth),
                      session: Session = Depends(db)) -> dict:
    """The plan, word for word, for any seat: what each requirement promises,
    how it is judged met, and where it stands. A builder makes them true, a
    reviewer checks a change against one, a test writer tests one — none can do
    it from the project goal. Hidden scenarios stay hidden; this is the spec."""
    from yaaf.server.contextpack import requirement_view

    rows = [requirement_view(r) for r in policy.scope_requirements(session, ctx.project.id)
            if r.status != RequirementStatus.CUT]
    # What the CEO would be refused on, said before it tries: the dial does
    # not reach a requirement the chairman is talking about (`_not_while_he_decides`).
    conversation = (intent.open_conversation(session, ctx.project.id)
                    if ctx.agent.kind == AgentKind.CEO else None)
    if conversation is not None:
        for row in rows:
            if row["key"] in conversation.named:
                row["his_to_decide"] = (
                    "The chairman is talking about this in the boardroom and has not "
                    "decided it. Put what you would do to him; act on his word.")
    return {"requirements": rows}


class ScenarioAdd(BaseModel):
    requirement_id: str
    name: str = Field(min_length=3, max_length=200)
    command: str = Field(min_length=5, max_length=8000)
    #: The words of the requirement this scenario tests, quoted from its
    #: statement or acceptance test. 26 November 2026: a test writer that could
    #: not read R-01 hung nine calculator tests on it, and R-01 is the CI
    #: requirement. A scenario that cannot quote its requirement is not for it.
    checks: str = Field(min_length=10, max_length=600)


@router.post("/scenarios")
def add_scenario(body: ScenarioAdd, ctx: RunContext = Depends(run_auth),
                 session: Session = Depends(db)) -> dict:
    """A challenge seat writes a hidden scenario: a command the platform runs
    against every change serving this requirement, from the repo root of the
    change's commit, passing on exit 0. Builders never read it."""
    from yaaf.core.models import Requirement, Scenario
    from yaaf.server import changes

    changes.require_factory(ctx.project)
    if not policy.is_review_seat(session, ctx.agent):
        raise Refusal("Hidden scenarios are written by a challenge seat. A seat that "
                      "builds cannot write the test it will be judged by.", status_code=403)
    requirement = session.get(Requirement, body.requirement_id)
    if requirement is None or requirement.project_id != ctx.project.id:
        raise Correctable("Unknown requirement.", status_code=404)
    if not changes.quotes_requirement(body.checks, requirement):
        raise Correctable(
            f"Not filed: `checks` does not quote {requirement.key}. Quote the words of "
            f"{requirement.key} this scenario tests, from its statement or acceptance test. "
            f"If none fit, the scenario belongs to another requirement (the requirements "
            f"tool lists them). {requirement.key} says: {requirement.statement[:600]}",
            status_code=422)
    row = Scenario(id=ids.new_id(ids.SCENARIO), project_id=ctx.project.id,
                   requirement_id=requirement.id, name=body.name.strip(),
                   command=body.command.strip(), author_agent_id=ctx.agent.id)
    session.add(row)
    session.flush()
    from yaaf.core.models import Change

    for change in session.execute(
        select(Change).where(Change.requirement_id == requirement.id,
                             Change.status.in_(changes.LIVE[:2]))
    ).scalars():
        changes.queue_scenarios(session, ctx.project, change)
        changes.evaluate(session, ctx.project, change)
    return {"id": row.id, "requirement": requirement.key,
            "statement": requirement.statement,
            "hidden": len(changes.live_scenarios(session, requirement.id))}


class ScenarioRetire(BaseModel):
    reason: str = Field(min_length=20, max_length=1000)


@router.post("/scenarios/{scenario_id}/retire")
def retire_scenario(scenario_id: str, body: ScenarioRetire,
                    ctx: RunContext = Depends(run_auth),
                    session: Session = Depends(db)) -> dict:
    """A challenge seat withdraws a hidden scenario that tests the wrong thing —
    work a later requirement builds, a rule its requirement never states. There
    was no way to: one such scenario held every change to its requirement, and
    the platform's own retire was a hand edit to the database."""
    from yaaf.core.models import Change, Notice, NoticeKind, Scenario
    from yaaf.server import changes

    changes.require_factory(ctx.project)
    if not policy.is_review_seat(session, ctx.agent):
        raise Refusal("A hidden scenario is withdrawn by a challenge seat. A seat that "
                      "builds cannot remove the test it is judged by.", status_code=403)
    row = session.get(Scenario, scenario_id)
    if row is None or row.project_id != ctx.project.id:
        raise Correctable("Unknown scenario.", status_code=404)
    if row.retired_at is not None:
        return {"id": row.id, "retired": True, "note": "already retired"}
    row.retired_at = utcnow()
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id, actor=f"agent:{ctx.agent.id}",
        action="scenario.retire", entity="scenario", entity_id=row.id,
        detail={"name": row.name[:200], "reason": body.reason.strip()[:1000]}))
    session.flush()
    for change in session.execute(
        select(Change).where(Change.requirement_id == row.requirement_id,
                             Change.status.in_(changes.LIVE[:2]))
    ).scalars():
        changes.queue_scenarios(session, ctx.project, change)
        changes.evaluate(session, ctx.project, change)
    ceo = policy.ceo_of(session, ctx.project.id)
    if ceo is not None and ceo.id != ctx.agent.id:
        session.add(Notice(id=ids.new_id(ids.NOTICE), project_id=ctx.project.id,
                           agent_id=ceo.id, kind=NoticeKind.SCENARIO_FAILED,
                           body=f"{ctx.agent.name} retired the hidden scenario "
                                f"\"{row.name[:160]}\": {body.reason.strip()[:600]}"))
    return {"id": row.id, "retired": True,
            "hidden": len(changes.live_scenarios(session, row.requirement_id))}


@router.get("/scenarios")
def list_scenarios(ctx: RunContext = Depends(run_auth),
                   session: Session = Depends(db)) -> dict:
    """A challenge seat reads the scenarios. Any other seat reads how many
    guard each requirement — and only that."""
    from yaaf.core.models import Scenario
    from yaaf.server import changes

    changes.require_factory(ctx.project)
    if not policy.is_review_seat(session, ctx.agent):
        return {"counts": changes.scenario_counts(session, ctx.project),
                "note": "Hidden on purpose: you are judged by these, so you do not "
                        "read them. Make the requirement true and they pass."}
    rows = session.execute(
        select(Scenario).where(Scenario.project_id == ctx.project.id,
                               Scenario.retired_at.is_(None))
    ).scalars()
    from yaaf.core.models import Change

    failing: dict[str, list[dict]] = {}
    for change in session.execute(
        select(Change).where(Change.project_id == ctx.project.id,
                             Change.status.in_(changes.LIVE[:2]))
    ).scalars():
        run = change.scenario_results or {}
        if run.get("sha") != change.head_sha:
            continue
        for sid, said in (run.get("why") or {}).items():
            failing.setdefault(sid, []).append({"change": change.number, "printed": said})
    return {"scenarios": [{"id": r.id, "requirement_id": r.requirement_id, "name": r.name,
                           "command": r.command,
                           **({"failing_on": failing[r.id]} if r.id in failing else {})}
                          for r in rows],
            "counts": changes.scenario_counts(session, ctx.project)}


@router.post("/tasks/{task_id}/review")
def review_task(
    task_id: str,
    body: TaskReview,
    ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    """A verdict on somebody else's finished work.

    `ok` closes the task. Not-ok hands it back to its claimant with the
    notes, which are an ordinary outcome and not an escalation — returning
    work costs a run and is supposed to. `notes` is required either way:
    "it is fine" teaches the writer nothing and makes the pass unauditable.
    """
    task = session.get(Task, task_id)
    if task is None or task.project_id != ctx.project.id:
        raise Correctable("Unknown task.", status_code=404)
    policy.check_task_review(session, ctx.project, ctx.agent, task)
    from_status = task.status
    note = body.notes.strip()
    if body.ok:
        task.status = TaskStatus.DONE
        policy.record_task_event(session, task, TaskStatus.DONE, f"agent:{ctx.agent.id}",
                                 note=f"reviewed: {note[:500]}", from_status=from_status)
        outcome = "done"
    else:
        # A returned task costs two runs a cycle — the author's and the
        # reader's — so an unbounded loop is a project that spends its day
        # disagreeing with itself. Reuses the counter and the ceiling the
        # command-check loop already has, for the same reason: past it, this is
        # not a disagreement the two of them will settle by trying again.
        task.check_failures = (task.check_failures or 0) + 1
        cap = effective(session, ctx.project.id).task_check_failures_before_block
        if cap and task.check_failures >= cap:
            task.status = TaskStatus.BLOCKED
            task.blocked_reason = (
                f"Returned by review {task.check_failures} times; the last reason was: "
                f"{note[:300]}. Two agents disagreeing this often is a question for "
                "whoever planned the work, not another round.")
            policy.record_task_event(session, task, TaskStatus.BLOCKED,
                                     f"agent:{ctx.agent.id}",
                                     note=f"returned {task.check_failures}x",
                                     from_status=from_status)
            policy.notice_review_returned(session, task, ctx.agent, note, blocked=True)
            outcome = "blocked"
        else:
            # Back to the person who wrote it, still theirs, with the reasons.
            task.status = TaskStatus.CLAIMED
            task.blocked_reason = None
            policy.record_task_event(session, task, TaskStatus.CLAIMED,
                                     f"agent:{ctx.agent.id}",
                                     note=f"returned: {note[:500]}",
                                     from_status=from_status)
            policy.notice_review_returned(session, task, ctx.agent, note)
            outcome = "returned"
    notify(session, WAKE_CHANNEL, ctx.project.id)
    return {"task_id": task.id, "status": outcome}


class TaskBlock(BaseModel):
    reason: str = Field(min_length=10)
    # What it waits on, when that is another task or a change: the janitor
    # puts the task back on the board the moment that finishes, so nobody has
    # to kill it and file a copy. A change is its number (#40) or its id.
    waits_on_task: str | None = None
    waits_on_change: str | None = None


def _blocker(session: Session, project: Project, task: Task, body: TaskBlock) -> dict | None:
    from yaaf.core.models import Change

    if body.waits_on_task and body.waits_on_change:
        raise Correctable("Name one thing it waits on: a task or a change.", status_code=422)
    if body.waits_on_task:
        other = session.get(Task, body.waits_on_task)
        if other is None or other.project_id != project.id or other.id == task.id:
            raise Correctable("waits_on_task is not another task in this project.", 404)
        return {"task": other.id}
    if body.waits_on_change:
        ref = body.waits_on_change.strip().lstrip("#")
        change = session.execute(select(Change).where(
            Change.project_id == project.id,
            Change.number == int(ref) if ref.isdigit() else Change.id == ref)).scalars().first()
        if change is None:
            raise Correctable(f"No change {body.waits_on_change} in this project.", 404)
        return {"change": change.id}
    return None


@router.post("/tasks/{task_id}/block")
def block_task(
    task_id: str,
    body: TaskBlock,
    ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    task = session.get(Task, task_id)
    if task is None or task.project_id != ctx.project.id:
        raise Correctable("Unknown task.", status_code=404)
    if task.status != TaskStatus.CLAIMED or task.claimed_by_agent_id != ctx.agent.id:
        raise Refusal("Only the claimant blocks a task, and only a claimed one.", 409)
    blocked_on = _blocker(session, ctx.project, task, body)
    from_status = task.status
    task.status = TaskStatus.BLOCKED
    task.blocked_reason = body.reason
    task.blocked_on = blocked_on
    task.claimed_by_agent_id = None
    policy.record_task_event(session, task, TaskStatus.BLOCKED, f"agent:{ctx.agent.id}",
                             note=body.reason, from_status=from_status)
    # A block is a planning event: whoever plans this task's level is woken to
    # re-plan now, not at the next heartbeat.
    from yaaf.core.models import Notice, NoticeKind

    planner = policy.planner_of(session, task)
    if planner is not None and planner.id != ctx.agent.id:
        session.add(
            Notice(
                id=ids.new_id(ids.NOTICE),
                project_id=ctx.project.id,
                agent_id=planner.id,
                kind=NoticeKind.TASK_BLOCKED,
                body=(
                    f"Task '{task.title}' ({task.id}) was BLOCKED by {ctx.agent.name}: "
                    f"{body.reason[:1500]}\n"
                    + ("It goes back on the board by itself when what it waits on "
                       "finishes. " if blocked_on else "")
                    + "Re-plan it: clear the blocker and task_unblock it, change it, or "
                    "kill it. A blocked task is a question addressed to you."
                ),
            )
        )
    notify(session, WAKE_CHANNEL, ctx.project.id)
    return _task_view(task)


class TaskUnblock(BaseModel):
    reason: str = Field(min_length=10)


@router.post("/tasks/{task_id}/unblock")
def unblock_task(
    task_id: str,
    body: TaskUnblock,
    ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    """Put a blocked task back on the board, unclaimed, as it is. Whoever may
    kill it may unblock it. Before this the only way back was to kill the task
    and file a copy: one factory did that six times in a day, and each copy
    started with no history of what had been tried."""
    task = session.get(Task, task_id)
    if task is None or task.project_id != ctx.project.id:
        raise Correctable("Unknown task.", status_code=404)
    policy.check_task_kill(session, ctx.agent, task)
    if task.status != TaskStatus.BLOCKED:
        raise Refusal(f"Task {task.id} is {task.status}, not blocked.", status_code=409)
    if task.blocked_reason == "hypothesis_expired":
        raise Refusal("Its hypothesis expired; only the chairman can extend it. Kill the "
                      "task or make the case to him.", status_code=409)
    policy.unblock(session, task, f"agent:{ctx.agent.id}", body.reason)
    notify(session, WAKE_CHANNEL, ctx.project.id)
    return _task_view(task)


class TaskKill(BaseModel):
    reason: str = Field(min_length=10)


@router.post("/tasks/{task_id}/kill")
def kill_task(
    task_id: str,
    body: TaskKill,
    ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    task = session.get(Task, task_id)
    if task is None or task.project_id != ctx.project.id:
        raise Correctable("Unknown task.", status_code=404)
    policy.check_task_kill(session, ctx.agent, task)
    from_status = task.status
    task.status = TaskStatus.KILLED
    task.blocked_reason = body.reason
    policy.record_task_event(session, task, TaskStatus.KILLED, f"agent:{ctx.agent.id}",
                             note=body.reason, from_status=from_status)
    return _task_view(task)


class SuggestionIn(BaseModel):
    text: str = Field(min_length=10)


# ── staffing: the roster is the CEO's to run ────────────────────────────────────
#
# A project is front-loaded and then it is not. Planning, requirements, build,
# validation and quality assurance crowd the first half; the second half is
# execution and needs a fraction of the seats. Every roster was hired at the one
# moment nobody could know that — before any work existed — and then kept,
# because these four verbs did not exist. On the desk that prompted them, two of
# five seats had done no work for two days and spent 139 million tokens between
# them, and the CEO watching it could describe the problem in the boardroom and
# nothing else.
#
# No approval round-trip. Hiring buys no runs — the ration and the monthly wall
# are the project's, not the seat's — so the CEO is spending inside a budget it
# already has, bounded by `max_teams`, choosing from a library the chairman
# curates. The chairman hears about every change where he reads; he does not
# have to answer for it to happen.


def _require_ceo(ctx: RunContext, verb: str) -> None:
    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal(
            f"Only the CEO staffs this project. If you think the roster is wrong, "
            f"say so to the CEO — a suggestion survives your run, and {verb} does not "
            "belong to a seat deciding about itself.",
            status_code=403,
        )


@router.get("/roles")
def role_library(ctx: RunContext = Depends(run_auth),
                 session: Session = Depends(db)) -> dict:
    """The roles this install can staff from, and which ones are already here.

    Names, categories and descriptions only — never a system prompt. A role's
    prompt is the instrument the chairman uses to shape an agent; handing it to
    an agent that can hire would let a CEO read the charter it is about to be
    contradicted by and pick the seat least likely to do it.
    """
    _require_ceo(ctx, "hiring")
    from yaaf.server import staffing

    on_roster = {}
    for team in staffing.running_teams(session, ctx.project.id):
        slug = staffing.team_role_slug(session, team)
        if slug:
            on_roster[slug] = team.name
    cons = effective(session, ctx.project.id)
    rows = []
    for role in session.execute(select(Role).order_by(Role.slug)).scalars():
        if role.is_ceo_role:
            continue
        latest = session.execute(
            select(RoleVersion).where(RoleVersion.role_id == role.id)
            .order_by(RoleVersion.version.desc()).limit(1)
        ).scalar_one_or_none()
        rows.append({
            "slug": role.slug, "name": role.name, "category": role.category,
            "domains": role.domains,
            "description": latest.description if latest else None,
            "already_on_roster_as": on_roster.get(role.slug),
        })
    return {
        "roles": rows,
        "teams_running": len(on_roster),
        "max_teams": cons.max_teams,
        "note": (
            "A role already on the roster can be hired again — a second analyst is a "
            "choice, not an error — but say why in the reason. `category` is what the "
            "seat is FOR: challenge seats attack the work rather than produce it, and "
            "the platform will not let you stand your last one down."
        ),
    }


class HireIn(BaseModel):
    role_slug: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=2, max_length=120)
    employees: list[str] = Field(min_length=1, max_length=6)
    lead: str | None = None
    reason: str = Field(min_length=20, max_length=4000)
    stand_down_when: dict | None = None


@router.post("/teams")
def hire(body: HireIn, ctx: RunContext = Depends(run_auth),
         session: Session = Depends(db)) -> dict:
    """Hire a role onto this project.

    Rides `admin.add_team`, so a team the CEO hires is hired on exactly the same
    terms as one the chairman hires: the same role-version pin, the same craft
    lift at high stakes, the same per-employee checks, the same review-seat
    rule, its own team channel. One implementation, or the two doors drift and
    the difference shows up as a team that quietly came back without the model
    its role asked for.
    """
    _require_ceo(ctx, "hiring")
    from yaaf.server import staffing
    from yaaf.server.api import admin

    cons = effective(session, ctx.project.id)
    staffing.check_hire(session, ctx.project, cons)
    condition = staffing.check_condition(body.stand_down_when) if body.stand_down_when else None

    created = admin.add_team(
        ctx.project.id,
        admin.TeamSpec(role_slug=body.role_slug, name=body.name,
                       employees=body.employees, lead=body.lead),
        session=session,
    )
    team = session.get(Team, created["id"])
    if condition:
        team.stand_down_when = condition
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="team.hire", entity="team",
        entity_id=team.id,
        detail={"role_slug": body.role_slug, "team": body.name,
                "employees": body.employees, "reason": body.reason,
                "stand_down_when": condition},
    ))
    _boardroom_system_line(
        session, ctx.project.id,
        f"👤 HIRED: {body.name} — {body.reason[:400]}\n"
        + (f"Standing down when {_condition_words(condition)}. "
           if condition else "No stand-down condition set. ")
        + "Your CEO decides who to hire, up to the number of teams this project "
          "allows; if you disagree, stand the team down on the Team page.")
    session.flush()
    chairman_notify(
        session, ctx.project, f"The project hired {body.name} ({body.role_slug})",
        body.reason[:300], kind="staffing", data={"team": created},
        attention=Attention.FYI,
    )
    notify(session, WAKE_CHANNEL, ctx.project.id)
    return {**created, "stand_down_when": condition,
            "teams_running": len(staffing.running_teams(session, ctx.project.id)),
            "max_teams": cons.max_teams}


def _condition_words(condition: dict | None) -> str:
    if not condition:
        return "no condition"
    if condition["kind"] == "requirement_met":
        return " and ".join(condition["keys"]) + " are met"
    return f"every requirement at or below stage {condition['stage']} has settled"


class StandDownIn(BaseModel):
    reason: str = Field(min_length=20, max_length=4000)


@router.post("/teams/{team_id}/stand_down")
def stand_down_team(team_id: str, body: StandDownIn,
                    ctx: RunContext = Depends(run_auth),
                    session: Session = Depends(db)) -> dict:
    """A role whose job is finished stops costing wake-ups.

    Not a pause. A paused seat is the chairman reaching in and the fix is to
    resume it; a stood-down seat has finished and the right response is nothing
    at all. The distinction is the whole reason this is a separate verb — told
    only "not active", the idle brief advised resuming seats whose job was over.
    """
    _require_ceo(ctx, "standing a role down")
    from yaaf.server import staffing

    team = session.get(Team, team_id)
    if team is None or team.project_id != ctx.project.id:
        raise Correctable("unknown team", status_code=404)
    staffing.check_stand_down(session, ctx.project, team)
    outcome = staffing.stand_down(session, ctx.project, team, body.reason,
                                  actor=f"agent:{ctx.agent.id}")
    _boardroom_system_line(
        session, ctx.project.id,
        f"🚪 STOOD DOWN: {team.name} — {body.reason[:400]}\n"
        "Those seats wake for nothing now and cost nothing. Recall them on the "
        "Team page if you disagree; nothing about their record is lost.")
    session.flush()
    chairman_notify(
        session, ctx.project, f"The project stood down {team.name}",
        body.reason[:300], kind="staffing", data=outcome, attention=Attention.FYI,
    )
    return {**outcome, "note": (
        "Done. Their work is not reassigned — there was none, or this would have "
        "been refused. Recall them with the same team id if you were wrong; the "
        "channel, the memory and the history are all still there.")}


@router.post("/teams/{team_id}/recall")
def recall_team(team_id: str, body: StandDownIn,
                ctx: RunContext = Depends(run_auth),
                session: Session = Depends(db)) -> dict:
    """Bring a role back. Cheaper than hiring a replacement: same channel, same
    team memory, same history."""
    _require_ceo(ctx, "recalling a role")
    from yaaf.server import staffing

    team = session.get(Team, team_id)
    if team is None or team.project_id != ctx.project.id:
        raise Correctable("unknown team", status_code=404)
    cons = effective(session, ctx.project.id)
    staffing.check_hire(session, ctx.project, cons)
    outcome = staffing.recall(session, ctx.project, team, body.reason,
                              actor=f"agent:{ctx.agent.id}")
    if not outcome["recalled"]:
        raise Refusal(
            f"{team.name} has nobody stood down to recall. A seat the chairman "
            "PAUSED stays paused — that is his intervention, not a staffing "
            "decision of yours to undo.",
            status_code=409,
        )
    _boardroom_system_line(
        session, ctx.project.id,
        f"👤 RECALLED: {team.name} — {body.reason[:400]}")
    session.flush()
    notify(session, WAKE_CHANNEL, ctx.project.id)
    return outcome


class StandDownWhenIn(BaseModel):
    when: dict | None = None
    reason: str = Field(min_length=10, max_length=4000)


@router.post("/teams/{team_id}/stand_down_when")
def set_stand_down_condition(team_id: str, body: StandDownWhenIn,
                             ctx: RunContext = Depends(run_auth),
                             session: Session = Depends(db)) -> dict:
    """Say now when a seat's job ends, and the platform will do it.

    The one moment a CEO knows which roles are for the front half of the project
    is while it is writing the plan — and that is the moment it has never been
    asked. Afterwards nobody revisits it, because nothing ever raises the
    question and an idle seat costs quietly. So the answer is recorded against
    the plan's own objects, and the platform stands the team down itself when
    the condition comes true. Pass `when: null` to clear one.
    """
    _require_ceo(ctx, "setting a stand-down condition")
    from yaaf.server import staffing

    team = session.get(Team, team_id)
    if team is None or team.project_id != ctx.project.id:
        raise Correctable("unknown team", status_code=404)
    condition = staffing.check_condition(body.when) if body.when else None
    team.stand_down_when = condition
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="team.stand_down_when",
        entity="team", entity_id=team.id,
        detail={"team": team.name, "when": condition, "reason": body.reason},
    ))
    return {
        "team_id": team.id, "team": team.name, "stand_down_when": condition,
        "note": (
            f"{team.name} stands down when {_condition_words(condition)}."
            if condition else
            f"{team.name} now has no stand-down condition and will run until you "
            "stop it yourself."
        ),
    }


@router.post("/suggestions")
def suggest(
    body: SuggestionIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    row = Suggestion(
        id=ids.new_id(ids.SUGGESTION),
        project_id=ctx.project.id,
        by_agent_id=ctx.agent.id,
        text=body.text,
    )
    session.add(row)
    return {"id": row.id, "note": "Recorded for the CEO's next planning cycle. No work created."}


# ── messages ────────────────────────────────────────────────────────────────────


@router.get("/channels")
def channels(ctx: RunContext = Depends(run_auth), session: Session = Depends(db)) -> list[dict]:
    member_ids = policy.agent_channel_ids(session, ctx.agent)
    out = []
    for cid in member_ids:
        channel = session.get(Channel, cid)
        cursor = session.execute(
            select(ChannelRead).where(
                ChannelRead.agent_id == ctx.agent.id, ChannelRead.channel_id == cid
            )
        ).scalar_one_or_none()
        last_read = cursor.last_read_at if cursor else datetime.fromtimestamp(0, tz=utcnow().tzinfo)
        unread = session.execute(
            select(Message.id).where(
                Message.channel_id == cid,
                Message.created_at > last_read,
                or_(Message.sender_agent_id.is_(None), Message.sender_agent_id != ctx.agent.id),
            )
        ).all()
        out.append({"id": cid, "kind": channel.kind, "team_id": channel.team_id,
                    "unread": len(unread)})
    return out


@router.get("/messages")
def read_messages(
    channel_id: str,
    limit: int = 50,
    ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> list[dict]:
    channel = session.get(Channel, channel_id)
    if channel is None or channel.id not in policy.agent_channel_ids(session, ctx.agent):
        raise Refusal("Not a member of that channel.", status_code=403)
    rows = list(
        session.execute(
            select(Message)
            .where(Message.channel_id == channel_id)
            .order_by(Message.created_at.desc())
            .limit(min(limit, 200))
        ).scalars()
    )[::-1]
    # Reading advances the cursor: stateless runs read once, up front.
    cursor = session.execute(
        select(ChannelRead).where(
            ChannelRead.agent_id == ctx.agent.id, ChannelRead.channel_id == channel_id
        )
    ).scalar_one_or_none()
    now = utcnow()
    if cursor is None:
        session.add(ChannelRead(agent_id=ctx.agent.id, channel_id=channel_id, last_read_at=now))
    else:
        cursor.last_read_at = now
    # His newest line is read for what it is before the talk lane answers it,
    # so the session knows whether this turn may act (chat_entry); the older
    # lines carry whatever reading they already have.
    if channel.kind == ChannelKind.BOARDROOM:
        newest = next((m for m in reversed(rows) if m.sender_user_id), None)
        if newest is not None:
            intent.read(session, newest)
    return [
        {
            "id": m.id,
            "from_agent": m.sender_agent_id,
            "from_user": m.sender_user_id,
            **_speaker(session, ctx.project.id, m.sender_user_id),
            "thread_id": m.thread_id,
            "body": m.body,
            "at": m.created_at.isoformat(),
            # Only his lines are read; the talk lane reads `acts` off his newest.
            **({"read_as": intent.label_line(intent.stored(m))} if m.sender_user_id else {}),
        }
        for m in rows
    ]


class MessagePost(BaseModel):
    channel_id: str
    body: str = Field(min_length=1, max_length=20_000)
    thread_id: str | None = None
    # Break-glass on the chairman's reporting cadence, named rather than
    # implied. Verified where verifiable, recorded either way.
    override: str | None = None
    # The chairman lines this message answers, by id. The chat session sends
    # the lines its turn was given, so a reply to his note on a decision is put
    # under that note — by what it was written to, not where it fell in the room.
    in_reply_to: list[str] = Field(default_factory=list, max_length=50)
    # The chat lane's second draft after a plain-English refusal: it lands
    # rather than leave him unanswered. Honoured only for a chat session.
    redrafted: bool = False


@router.post("/messages")
def post_message(
    body: MessagePost, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    channel = session.get(Channel, body.channel_id)
    if channel is None:
        raise Correctable("Unknown channel.", status_code=404)
    if channel.kind != ChannelKind.BOARDROOM:
        held = waits_for_his_word(session, ctx.run)
        if held is not None:
            raise Refusal(intent.refusal(held, "Telling the team"), status_code=409)
    policy.check_agent_post(session, ctx.project, ctx.agent, channel)
    from yaaf.server import replies

    try:
        thread_id = replies.root_of(session, ctx.project.id, channel.id, body.thread_id)
    except replies.ThreadError as e:
        raise Correctable(str(e), status_code=422) from e
    filed_under = None
    if thread_id is None:
        if channel.kind == ChannelKind.BOARDROOM:
            if body.in_reply_to and ctx.agent.kind == AgentKind.CEO:
                thread_id = replies.answered_line(session, ctx.project.id, channel.id,
                                                  body.in_reply_to)
        else:
            asked = replies.answering(session, ctx.agent, channel, body.body)
            if asked is not None:
                thread_id, filed_under = asked.thread_id or asked.id, asked
    policy.check_thread_not_frozen(session, thread_id)
    policy.check_chairman_report(
        session, ctx.project, ctx.agent, channel, ctx.run, body.override)
    policy.check_plain_to_chairman(
        session, ctx.project, ctx.agent, channel, ctx.run, body.body, body.redrafted)
    message = Message(
        id=ids.new_id(ids.MESSAGE),
        project_id=ctx.project.id,
        channel_id=channel.id,
        sender_agent_id=ctx.agent.id,
        thread_id=thread_id,
        body=body.body,
    )
    session.add(message)
    if body.in_reply_to and ctx.agent.kind == AgentKind.CEO:
        from yaaf.server import chairman_notes

        chairman_notes.link_answer(session, ctx.project.id, message, body.in_reply_to)
    notify(session, WAKE_CHANNEL, ctx.project.id)
    out = {"id": message.id, "thread_id": thread_id,
           "at": message.created_at.isoformat() if message.created_at else None}
    if filed_under is not None:
        sender = session.get(Agent, filed_under.sender_agent_id)
        whose = f"{sender.name}'s" if sender is not None else "the"
        out["note"] = (f"Filed as your reply to {whose} line "
                       f"{filed_under.id}, which was addressed to you. Next time pass "
                       f"thread_id: {thread_id} yourself.")
    return out


# ── chairman directives ─────────────────────────────────────────────────────────


class DirectiveIn(BaseModel):
    """A standing instruction the chairman gave in the boardroom, filed by the
    CEO — as policy (changes) or as an executed plan order (action) — instead
    of as a memory."""

    from_message_id: str
    changes: dict | None = None
    action: dict | None = None
    # Capped below the 4000-char reason columns so the citation suffix the
    # platform appends can never push a valid request over a wall mid-write.
    reason: str = Field(min_length=10, max_length=3800)


@router.post("/directives")
def file_directive(
    body: DirectiveIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Turn something the chairman said into something the platform does.

    Two shapes. `changes` files reporting-cadence policy (the original gap: on
    16 Aug he wrote "change your updates to every 4 hours" and nothing
    structural happened). `action` executes a plan order — the chairman writes
    "cut R-07" or "reopen R-04, it wasn't actually done" in the boardroom, and
    the CEO carries it out through the same machinery as the chairman's own
    buttons, instead of the order waiting for him to click it himself.

    The platform cannot check what a message *meant*, so it checks what it can
    and makes the rest loud: the citation must be a real, recent boardroom
    message from the chairman himself; the authority exercised is his, proven
    by that citation; and every filing is audited, disclosed, and echoed back
    to him in the boardroom where a misreading is one sentence away from
    correction — and every scope verb is reversible.
    """
    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal("Only the CEO files directives — nobody else speaks to the chairman.",
                      status_code=403)
    if (body.changes is None) == (body.action is None):
        raise Correctable("A directive carries exactly one of `changes` (a cadence rule) or "
                      "`action` (a plan order).", status_code=422)
    if body.action is not None:
        return _file_scope_directive(body, ctx, session)
    cited = policy.check_directive_citation(session, ctx.project, body.from_message_id)
    policy.check_directive_scope(session, cited, body.changes)
    before = effective(session, ctx.project.id).model_dump()
    try:
        amendments = propose_amendment(
            session, ctx.project.id, cited.sender_user_id,
            f"{body.reason} [filed by the CEO from the chairman's boardroom message "
            f"{cited.id} at {cited.created_at.isoformat(timespec='minutes')}]",
            body.changes,
        )
    except Exception as exc:
        raise Correctable(f"That is not a valid change to the constitution: {exc}") from exc
    if not amendments:
        raise Refusal("That directive changes nothing — the rule already reads that way.")
    # What was filed, which can be more than what was asked: a job budget
    # carries its monthly plan with it (`month_follows_job`). He is told all of
    # it, with the old value beside each.
    filed = dict(amendments[0].changes)
    was = {key: before[key] for key in filed if key in before}
    _audit_directive(session, ctx, cited, filed)
    policy.confirm_directive(session, ctx.project, ctx.agent, cited, filed, was=was)
    return {
        "amendments": [{"id": a.id, "effective_at": a.effective_at.isoformat()}
                       for a in amendments],
        "in_force": True,
        "note": ("Filed and in force now. It is recorded, and "
                 "the chairman has been told in the boardroom so he can correct you if you "
                 "read him wrong. Stop carrying this rule in memory; it is policy."),
    }


def _requirement_by_key(session: Session, project_id: str, key: str) -> Requirement:
    row = session.execute(
        select(Requirement).where(
            Requirement.project_id == project_id, Requirement.key == key.strip().upper()
        )
    ).scalar_one_or_none()
    if row is None:
        raise Correctable(f"No requirement {key} in this project.", status_code=404)
    return row


def _execute_scope_action(session: Session, ctx: RunContext, action: dict,
                          reason: str, actor: str, by_user: str | None,
                          notify_ceo: bool) -> tuple[dict, str]:
    """ONE implementation of every scope verb, whoever's authority carries it.

    Both the directive path (the chairman's cited word) and the self-exercise
    path (the dial) land here, on the apply_* helpers directly — so a Refusal
    reaches the app-level handler and counts against the run's refusal cap on
    both paths, field validation happened in policy (typed, ranged, same walls
    as the chairman's own routes), and adding a verb is one branch plus one
    entry in the policy tables. Reasons are length-capped at the request
    models, so nothing here can outgrow a column."""
    # Local import: admin imports this module at load; one-way at import time.
    from yaaf.server.api import admin as admin_api

    kind = action["kind"]
    project = ctx.project
    row = _requirement_by_key(session, project.id, action["requirement_key"])
    if kind == "accept":
        result = admin_api.apply_accept(session, project, row, actor,
                                        action.get("stage"), reason,
                                        by_user=by_user, notify=notify_ceo)
        detail = f"accepted {row.key} into scope (stage {result['stage']})"
    elif kind == "cut":
        result = admin_api.apply_cut(session, project, row, actor, reason,
                                     notify=notify_ceo)
        detail = f"cut {row.key}"
    elif kind == "reopen":
        result = admin_api.apply_reopen(session, project, row, actor, reason,
                                        notify=notify_ceo)
        detail = f"reopened {row.key} (was {result['was']})"
    elif kind == "restage":
        result = admin_api.apply_restage(session, project, row, actor,
                                         action["stage"], reason, notify=notify_ceo)
        detail = f"moved {row.key} to stage {result['stage']} (was {result['was']})"
    elif kind == "reestimate":
        result = admin_api.apply_reestimate(session, project, row, actor,
                                            action["est_runs"], reason,
                                            notify=notify_ceo)
        detail = (f"reestimated {row.key} at {result['est_runs']} runs "
                  f"(was {result['was']}; scored estimate stays "
                  f"{result['est_runs_first']})")
    elif kind == "reword":
        result = admin_api.apply_reword(session, project, row, actor,
                                        action["statement"], reason,
                                        notify=notify_ceo)
        detail = f"reworded {row.key}"
    elif kind == "verdict":
        result = admin_api.apply_verdict(session, project, row, actor,
                                         bool(action["ok"]), reason,
                                         notify=notify_ceo)
        detail = (f"judged {row.key} {'MET' if action['ok'] else 'NOT met'} "
                  "(unverifiable observable, CEO judgment)")
    else:  # unsequence
        source = _requirement_by_key(session, project.id, action["depends_on_key"])
        result = admin_api.apply_edge_remove(session, project, actor,
                                             source.id, row.id, reason,
                                             notify=notify_ceo)
        detail = f"removed the dependency {source.key} → {row.key}"
    return result, detail


def _file_scope_directive(body: DirectiveIn, ctx: RunContext, session: Session) -> dict:
    """Execute a plan order the chairman gave in the boardroom, on his cited
    authority — the same apply helpers his own buttons drive."""
    action = body.action or {}
    policy.check_directive_action(action)
    cited = policy.check_directive_citation(
        session, ctx.project, body.from_message_id, for_rules=False)
    reason = (f"{body.reason} [chairman's order, boardroom message {cited.id} at "
              f"{cited.created_at.isoformat(timespec='minutes')}]")
    result, detail = _execute_scope_action(
        session, ctx, action, reason,
        # Whose order it was — the chairman's or a co-chair's — so the plan
        # names the person who gave it rather than whoever holds the chair.
        actor=f"user:{cited.sender_user_id}",
        by_user=cited.sender_user_id,
        notify_ceo=True,
    )
    session.add(
        AuditLog(
            id=ids.new_id(ids.AUDIT),
            project_id=ctx.project.id,
            actor=f"agent:{ctx.agent.id}",
            action="scope.directive",
            entity="message",
            entity_id=cited.id,
            detail={"action": action, "detail": detail,
                    "cited_at": cited.created_at.isoformat()},
        )
    )
    policy.confirm_directive(session, ctx.project, ctx.agent, cited, action_detail=detail)
    return {
        "executed": detail,
        "result": result,
        "note": ("Executed on the chairman's cited authority and echoed back to him in "
                 "the boardroom, threaded to his message. If you read him wrong, he will "
                 "say so — every scope verb is reversible."),
    }


# ── self-held scope authority ──────────────────────────────────────────────────


class ScopeActIn(BaseModel):
    action: dict
    reason: str = Field(min_length=10, max_length=3800)


@router.post("/scope")
def scope_act(
    body: ScopeActIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Exercise a scope verb the constitution's authority dial grants the CEO.

    Under the default dial every verb here is a 403 — the chairman holds them
    all, and the CEO's paths are proposing, or executing his boardroom orders
    as directives. When the chairman turns `plan_authority`, `scope_authority`
    or `verdict_policy` to the CEO, the same verbs run through the same apply
    helpers as his own buttons — the only differences are the actor on the
    record and where the disclosure goes: every self-exercise lands in the
    audit log and is sent to the chairman, so autonomy is never quiet.
    """
    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal("Scope authority, where granted at all, is granted to the CEO.",
                      status_code=403)
    cons = effective(session, ctx.project.id)
    policy.check_self_scope_action(cons, body.action)
    named = [_requirement_by_key(session, ctx.project.id, body.action["requirement_key"]).key]
    if body.action.get("depends_on_key"):
        named.append(_requirement_by_key(session, ctx.project.id,
                                         body.action["depends_on_key"]).key)
    _not_while_he_decides(session, ctx.project.id, named)
    if body.action.get("kind") == "accept":
        policy.check_self_accept_after_delivery(session, ctx.project)
    result, detail = _execute_scope_action(
        session, ctx, body.action,
        f"{body.reason} [self-exercised under the constitution's authority dial]",
        actor=f"agent:{ctx.agent.id}",
        by_user=None,
        notify_ceo=False,
    )
    _disclose_self_action(session, ctx, body.action["kind"], detail, body.reason)
    return {
        "executed": detail,
        "result": result,
        "note": ("Done under the authority the constitution grants you. It is on the "
                 "record and it reaches the chairman in his briefing — he can reverse "
                 "any of it, and turning the dial back is one amendment. Spend this "
                 "authority the way you would want it audited."),
    }


def _not_while_he_decides(session: Session, project_id: str, keys: list[str]) -> None:
    """The dial does not reach a requirement the chairman is talking about and
    has not decided (yaaf.server.intent.open_conversation). In every run: a
    work run reads the boardroom too, and on 1 December one acted on his
    question because only the talk lane was held."""
    held = intent.his_to_decide(session, project_id, keys)
    if held is not None:
        raise Refusal(intent.his_refusal(*held), status_code=409)


def _disclose_self_action(session: Session, ctx: RunContext, kind: str,
                          detail: str, reason: str) -> None:
    """Autonomy is never quiet: every self-exercise is audited and disclosed to
    the chairman. Self-judged verdicts in particular are disclosed every single
    time — stronger than sampling, and the reason `ceo_judgment` does not bend
    'nothing is quietly trusted'.

    Disclosed rather than *mailed*, which is not the same promise and used to be
    conflated. He set a dial saying the CEO decides this; answering him with an
    email per decision argues with the setting, and twenty-six of them in a
    morning is how a chairman starts filtering the sender — at which point the
    disclosure he actually needs is gone too. So it rides the record and the
    briefing, which already reports these batched, and the webhook, which is a
    machine and does not tire."""
    session.add(
        AuditLog(
            id=ids.new_id(ids.AUDIT),
            project_id=ctx.project.id,
            actor=f"agent:{ctx.agent.id}",
            action="scope.self",
            entity="project",
            entity_id=ctx.project.id,
            detail={"kind": kind, "detail": detail, "reason": reason},
        )
    )
    chairman_notify(
        session, ctx.project,
        f"CEO decision: {detail}",
        f"{detail}\n\nIts reason: {reason}\n\nThe CEO may decide this itself because "
        "of how you set this project's say-so dial. Everything here is reversible — reopen what was "
        "cut, cut what was accepted — and the dial itself is yours to turn back.",
        attention=Attention.FYI,
    )


def _audit_directive(session: Session, ctx: RunContext, cited: Message, changes: dict) -> None:
    session.add(
        AuditLog(
            id=ids.new_id(ids.AUDIT),
            project_id=ctx.project.id,
            actor=f"agent:{ctx.agent.id}",
            action="constitution.directive",
            entity="message",
            entity_id=cited.id,
            detail={"changes": changes, "cited_at": cited.created_at.isoformat()},
        )
    )


# ── chat lane ───────────────────────────────────────────────────────────────────


class TypingIn(BaseModel):
    channel_id: str
    seconds: float = Field(default=15.0, ge=0, le=120)
    #: What the writer is doing, in a few words the room shows after its
    #: name: "searching the web". Omitted keeps the last one.
    status: str | None = Field(default=None, max_length=60)


@router.post("/typing")
def set_typing(
    body: TypingIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Presence, not state: the chat session flips this on while composing a
    reply so the boardroom can show "typing…", and what it is doing meanwhile.
    Expires by itself."""
    channel = session.get(Channel, body.channel_id)
    if channel is None or channel.id not in policy.agent_channel_ids(session, ctx.agent):
        raise Refusal("Not a member of that channel.", status_code=403)
    status = " ".join((body.status or "").split()) or None
    typing_state.set_typing(channel.id, body.seconds, status)
    return {"ok": True}


class ChatUsage(BaseModel):
    tokens_in: int = Field(ge=0)
    tokens_out: int = Field(ge=0)
    # Defaults are load-bearing: chat containers from an older image keep
    # posting 3-field payloads for days after a deploy and must still book.
    cache_creation_tokens: int = Field(default=0, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cost_usd: float | None = Field(default=None, ge=0)


@router.post("/chat_usage")
def book_chat_usage(
    body: ChatUsage, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Per-turn metering for the resident chat session. Ordinary runs meter at
    finalize; a chat session may live for days, so each turn books immediately —
    the monthly budget gates see chat spend the moment it happens."""
    if ctx.run.kind != RunKind.CHAT_SESSION:
        raise Refusal("Only a chat session books usage this way; runs are metered "
                      "at finalize.", status_code=403)
    ctx.run.tokens_in += body.tokens_in
    ctx.run.tokens_out += body.tokens_out
    ctx.run.cache_creation_tokens += body.cache_creation_tokens
    ctx.run.cache_read_tokens += body.cache_read_tokens
    # Tokens always; dollars only when dollars move — the credential that pays
    # the CEO's seat says whether they did (see runner.finalize).
    from yaaf.server.budget import counted

    count = counted(session, ctx.project, provider=ctx.run.provider, model=ctx.run.model,
                    billed_usd=body.cost_usd, paid=ctx.run.paid_in,
                    tokens_in=body.tokens_in, tokens_out=body.tokens_out,
                    cache_creation=body.cache_creation_tokens,
                    cache_read=body.cache_read_tokens)
    usd = count.usd
    if usd is not None:
        ctx.run.cost_usd = (ctx.run.cost_usd or 0.0) + usd
    if (body.tokens_in or body.tokens_out or body.cache_creation_tokens
            or body.cache_read_tokens or usd):
        session.add(LedgerEntry(
            id=ids.new_id(ids.LEDGER),
            project_id=ctx.project.id,
            kind=LedgerKind.MODEL_USAGE,
            tokens_in=body.tokens_in,
            tokens_out=body.tokens_out,
            cache_creation_tokens=body.cache_creation_tokens,
            cache_read_tokens=body.cache_read_tokens,
            usd=usd,
            run_id=ctx.run.id,
            note="chat_session turn" + count.note,
        ))
    return {"ok": True}


# ── memory ──────────────────────────────────────────────────────────────────────

MEMORY_BODY_CHARS = 2_000


class MemoryAdd(BaseModel):
    scope: str
    kind: str = Field(pattern="^(fact|lesson|preference|contact)$")
    subject: str = Field(min_length=3, max_length=300)
    body: str = Field(min_length=10, max_length=20_000)


@router.post("/memory")
def memory_add(
    body: MemoryAdd, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    cons = effective(session, ctx.project.id)
    team_id = ctx.agent.team_id if body.scope == "team" else None
    policy.check_memory_add(session, cons, ctx.agent, body.scope, team_id)
    row = Memory(
        id=ids.new_id(ids.MEMORY),
        project_id=ctx.project.id,
        scope=body.scope,
        team_id=team_id,
        kind=body.kind,
        subject=body.subject,
        body=body.body,
        created_by_agent_id=ctx.agent.id,
    )
    session.add(row)
    return {"id": row.id}


@router.get("/memory/search")
def memory_search(
    q: str = "",
    scope: str | None = None,
    limit: int = 15,
    include_superseded: bool = False,
    memory_id: str | None = None,
    ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> list[dict]:
    # Compaction is only safe because it is reversible: folded-in entries stay
    # in the table and stay findable. `include_superseded` is how a curator
    # fetches back something it folded too eagerly — without it, "nothing is
    # ever deleted" would be a claim the agent has no way to act on.
    stmt = select(Memory).where(Memory.project_id == ctx.project.id)
    if memory_id:
        # Fetch-one for the memory-tool-shaped view: an id is an exact address,
        # and making it ride the text search would cap it at the search limit.
        stmt = stmt.where(Memory.id == memory_id)
    if not include_superseded:
        stmt = stmt.where(Memory.superseded_at.is_(None))
    if scope == "project":
        stmt = stmt.where(Memory.scope == "project")
    elif scope == "team":
        stmt = stmt.where(Memory.scope == "team", Memory.team_id == ctx.agent.team_id)
    else:
        stmt = stmt.where(
            or_(Memory.scope == "project", Memory.team_id == ctx.agent.team_id)
        )
    if q.strip():
        if session.get_bind().dialect.name == "postgresql":
            # Matches the GIN index expression from migration 0001 exactly.
            stmt = stmt.where(
                func.to_tsvector("english", Memory.subject + " " + Memory.body).op("@@")(
                    func.plainto_tsquery("english", q.strip())
                )
            )
        else:
            like = f"%{q.strip()}%"
            stmt = stmt.where(or_(Memory.subject.ilike(like), Memory.body.ilike(like)))
    rows = session.execute(stmt.order_by(Memory.created_at.desc()).limit(min(limit, 50))).scalars()
    # Up to 50 full bodies per search is an input-token bill, not a feature:
    # clip each; narrow the query to read a long memory whole.
    return [
        {"id": m.id, "scope": m.scope, "kind": m.kind, "subject": m.subject,
         "body": m.body if len(m.body) <= MEMORY_BODY_CHARS
         else m.body[:MEMORY_BODY_CHARS] + " …[truncated; search a narrower q for the rest]",
         "at": m.created_at.isoformat(),
         **({"superseded_by": m.superseded_by_id, "superseded_at": m.superseded_at.isoformat()}
            if m.superseded_at is not None else {})}
        for m in rows
    ]


class MemorySupersede(BaseModel):
    subject: str = Field(min_length=3, max_length=300)
    body: str = Field(min_length=10, max_length=20_000)
    kind: str = Field(pattern="^(fact|lesson|preference|contact)$")


@router.post("/memory/{memory_id}/supersede")
def memory_supersede(
    memory_id: str,
    body: MemorySupersede,
    ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    old = session.get(Memory, memory_id)
    if old is None or old.project_id != ctx.project.id or old.superseded_at is not None:
        raise Correctable("Unknown or already superseded memory.", status_code=404)
    if not policy.memory_curator_ok(session, ctx.agent, old):
        raise Refusal(
            "Only the scope's curator supersedes memory: the CEO for project scope, the "
            "team lead for team scope. The janitor never auto-evicts — losing the wrong "
            "memory is worse than a full cap.",
            status_code=403,
        )
    new = Memory(
        id=ids.new_id(ids.MEMORY),
        project_id=old.project_id,
        scope=old.scope,
        team_id=old.team_id,
        kind=body.kind,
        subject=body.subject,
        body=body.body,
        created_by_agent_id=ctx.agent.id,
    )
    session.add(new)
    session.flush()
    old.superseded_by_id = new.id
    old.superseded_at = utcnow()
    return {"id": new.id, "superseded": old.id}


class MemoryCompact(BaseModel):
    # Capped below every default cap on purpose: folding a theme into one entry
    # is curation, folding the entire store into one entry is the auto-eviction
    # this subsystem refuses to do — just performed by hand.
    replaces: list[str] = Field(min_length=2, max_length=20)
    subject: str = Field(min_length=3, max_length=300)
    body: str = Field(min_length=10, max_length=20_000)
    kind: str = Field(pattern="^(fact|lesson|preference|contact)$")


@router.post("/memory/compact")
def memory_compact(
    body: MemoryCompact, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Fold several entries into one. The compaction verb: supersede is 1→1 and
    frees no slot, forget drops one and keeps nothing. This keeps what the
    entries *meant* while giving back all but one of their slots — and because
    every folded-in row still points at its replacement, the fold is auditable
    and can be read back with ?include_superseded=true."""
    ids_wanted = list(dict.fromkeys(body.replaces))  # order-preserving dedup
    if len(ids_wanted) < 2:
        raise Correctable(
            "Compaction folds two or more entries into one. To replace a single entry "
            "use memory_supersede; to drop one use memory_forget.",
        )
    # Scoped to this project in the query, not checked afterwards: two different
    # answers for "no such id" and "another project's id" would tell an agent
    # whether a row exists in a project it cannot see.
    rows = list(
        session.execute(
            select(Memory).where(
                Memory.id.in_(ids_wanted), Memory.project_id == ctx.project.id
            )
        ).scalars()
    )
    found = {m.id: m for m in rows}
    missing = [mid for mid in ids_wanted if mid not in found]
    if missing:
        raise Correctable(f"Unknown memory: {', '.join(missing)}.", status_code=404)
    stale = [m.id for m in rows if m.superseded_at is not None]
    if stale:
        raise Correctable(
            f"Already superseded: {', '.join(stale)}. "
            "Search again — another run may have curated since you read them.",
            status_code=404,
        )
    scopes = {(m.scope, m.team_id) for m in rows}
    if len(scopes) > 1:
        raise Correctable(
            "Every entry in one compaction must share a scope — project memory and a "
            "team's memory are curated by different agents and capped separately.",
        )
    scope, team_id = scopes.pop()
    if not policy.memory_curator_ok(session, ctx.agent, rows[0]):
        raise Refusal(
            "Only the scope's curator compacts memory: the CEO for project scope, the "
            "team lead for team scope. The janitor never auto-evicts — losing the wrong "
            "memory is worse than a full cap.",
            status_code=403,
        )
    new = Memory(
        id=ids.new_id(ids.MEMORY),
        project_id=ctx.project.id,
        scope=scope,
        team_id=team_id,
        kind=body.kind,
        subject=body.subject,
        body=body.body,
        created_by_agent_id=ctx.agent.id,
    )
    session.add(new)
    session.flush()
    now = utcnow()
    for row in rows:
        row.superseded_by_id = new.id
        row.superseded_at = now
    cons = effective(session, ctx.project.id)
    return {
        "id": new.id,
        "folded": [m.id for m in rows],
        "freed": len(rows) - 1,
        "live": policy.live_memory_count(session, scope, ctx.project.id, team_id),
        "cap": policy.memory_cap_for(cons, scope),
    }


@router.post("/memory/{memory_id}/forget")
def memory_forget(
    memory_id: str, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    old = session.get(Memory, memory_id)
    if old is None or old.project_id != ctx.project.id or old.superseded_at is not None:
        raise Correctable("Unknown or already superseded memory.", status_code=404)
    if not policy.memory_curator_ok(session, ctx.agent, old):
        raise Refusal("Only the scope's curator forgets memory.", status_code=403)
    old.superseded_at = utcnow()
    return {"forgotten": old.id}


# ── requirements: the CEO proposes, the chairman accepts ────────────────────────
#
# Note what is absent: there is no route here that writes `met`. That is the
# strongest available form of "done is never self-graded" — not a rule an agent
# could argue with, but a verb it was never given. The platform runs the
# acceptance test and writes the result itself.


class RequirementMeta(BaseModel):
    """What the project's owner would call this requirement. Not checked by the
    platform; shown by whoever presents the plan to the person who hired it."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=400)
    cadence: str | None = Field(default=None, pattern="^(daily|weekly)$")
    due: str | None = Field(default=None, max_length=40)
    lands: str | None = Field(default=None, pattern="^(report|memo|note|table)$")


class RequirementPropose(BaseModel):
    statement: str = Field(min_length=10, max_length=2000)
    acceptance_test: dict
    meta: RequirementMeta | None = None
    stage: int = Field(default=1, ge=1, le=50)
    est_runs: int | None = Field(default=None, ge=1, le=10_000)
    depends_on: list[str] = Field(default_factory=list)
    # Met once, or owed again every cycle. Operate only — Deliver and Explore
    # have an end, and an obligation that never closes there would be a
    # requirement the project could never satisfy.
    recurrence: str = Field(default=Recurrence.TERMINAL,
                            pattern="^(terminal|standing)$")


@router.post("/requirements")
def propose_requirement(
    body: RequirementPropose, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    cons = effective(session, ctx.project.id)
    policy.check_requirement_propose(cons, ctx.project, ctx.agent, body.acceptance_test)
    if policy.requires_requirements(ctx.project) and not body.est_runs:
        raise Correctable(
            "This project plans before it builds, so a requirement needs est_runs: your "
            "honest guess at how many runs it will take. It is checked against the budget "
            "now and against what the work actually costs later — a guess you stand "
            "behind is worth more here than a small number.",
            status_code=422,
        )
    # The commitment's guarantee: while the promised date does not hold, new
    # scope is refused before affordability is even asked. And its other half —
    # a project that already delivered may not grow itself back open, which the
    # commitment check misses because a promise that was KEPT is neither at risk
    # nor breached.
    policy.check_scope_within_commitment(session, ctx.project, cons)
    # A proposal creates no scope, so a project that delivered early and can see
    # the next move may put it on the table — what it may not do is accept its
    # own (check_self_accept_after_delivery, on the scope verb). It may not bury
    # him in proposals either, which is the other half of the same incident.
    policy.check_proposals_after_delivery(session, ctx.project, cons)
    policy.check_plan_affordable(session, ctx.project, cons, body.est_runs or 0)
    if (body.recurrence == Recurrence.STANDING
            and not shape.runs_on_cycles(ctx.project)):
        raise Refusal(
            "A standing requirement is owed again every cycle, and only Operate — and "
            "a Code Factory once it is in upkeep — runs on cycles; this project is "
            f"{shape.label(ctx.project.mode)}"
            + (" and still being built. Propose it after the hand-over, when upkeep "
               "starts counting it" if shape.is_factory(ctx.project) else "")
            + ". Here a requirement is a "
            "thing that must be true at the end, so one that never closed would be one "
            "the project could never satisfy.",
            status_code=422,
        )
    standing.validate(body.acceptance_test, body.recurrence)
    cycle = policy.current_cycle(session, ctx.project.id)
    requirement = Requirement(
        id=ids.new_id(ids.REQUIREMENT),
        project_id=ctx.project.id,
        cycle_id=cycle.id if cycle is not None else None,
        key=policy.next_requirement_key(session, ctx.project.id),
        statement=body.statement.strip(),
        acceptance_test=body.acceptance_test,
        meta=body.meta.model_dump(mode="json") if body.meta else None,
        status=RequirementStatus.PROPOSED,
        stage=body.stage,
        recurrence=body.recurrence,
        est_runs=body.est_runs,
        est_runs_first=body.est_runs,
        proposed_by_agent_id=ctx.agent.id,
    )
    session.add(requirement)
    session.flush()
    policy.record_requirement_event(session, requirement, RequirementStatus.PROPOSED,
                                    f"agent:{ctx.agent.id}", from_status=None)
    for source_id in body.depends_on:
        source = session.get(Requirement, source_id)
        if source is None or source.project_id != ctx.project.id:
            raise Correctable(
                f"Unknown requirement in depends_on: {source_id}. Name one this project "
                "already has, by key (R-01) or id. To link to one you have not filed "
                "yet, file this one without it and add the link afterwards with "
                "requirement_depends_on.", status_code=404)
        policy.check_requirement_edge(session, ctx.project, source, requirement)
        session.add(RequirementEdge(
            id=ids.new_id(ids.REQUIREMENT_EDGE),
            project_id=ctx.project.id,
            from_requirement_id=source.id,
            to_requirement_id=requirement.id,
        ))
    return {
        "requirement_id": requirement.id,
        "key": requirement.key,
        "status": requirement.status,
        "recurrence": requirement.recurrence,
        "note": ("Proposed, not scope. The chairman accepts requirements; until he does, "
                 "no work may be created for this one.")
        + (" Standing: he accepts this obligation ONCE and it is owed every cycle "
           "from then on. Each roll records whether it was honoured, and a cycle "
           "that closes without it raises a flag — so the pattern is a fact rather "
           "than a claim. It never counts toward delivery pace: an obligation met "
           "on its rhythm is not progress toward an end."
           + (" Daily: the platform runs its test after every "
              f"{body.acceptance_test['due_daily_at']} deadline, whatever the work "
              "queue looks like, and the cycle reports it in days."
              if standing.is_daily(requirement) else
              " Owed more often than once a cycle? Add due_daily_at to its test, or "
              "it is judged only when all its work closes."
              if body.acceptance_test.get("type") == "command" else "")
           if requirement.recurrence == Recurrence.STANDING else ""),
    }


class RequirementDependency(BaseModel):
    requirement_id: str
    depends_on_requirement_id: str


class RequirementRecheck(BaseModel):
    reason: str = Field(min_length=10, max_length=2000)


@router.post("/requirements/{key}/recheck")
def recheck_requirement(
    key: str, body: RequirementRecheck, ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    """Ask the platform to run a requirement's acceptance test again, now.

    The CEO's lever when it believes main already holds what a red test asks
    for. Without it the only way to get a test run was to close a task under
    the requirement, so one factory filed nineteen "confirm R-xx" tasks — 41
    runs — whose whole content was a re-run. The verdict is still the
    platform's: this only queues the check, on a fresh checkout of main. It is
    refused where the answer cannot change: work still open under it, or main
    still at the commit the test already failed at."""
    from yaaf.server import janitor, metrics

    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal("The CEO asks for a re-check. Tell the CEO why you think it would "
                      "pass now.", status_code=403)
    requirement = session.execute(select(Requirement).where(
        Requirement.project_id == ctx.project.id, Requirement.key == key)).scalar_one_or_none()
    if requirement is None:
        raise Correctable(f"Unknown requirement {key}.", status_code=404)
    if requirement.status != RequirementStatus.IN_PROGRESS:
        raise Refusal(f"{key} is {requirement.status}. Only a requirement in progress is "
                      "re-checked: a met one is met, one in checking is being judged now, "
                      "and a pending one has no work to judge.", status_code=409)
    test = requirement.acceptance_test or {}
    if test.get("type") != SuccessTestKind.COMMAND or metrics.is_metric(test) \
            or standing.is_daily(requirement):
        raise Refusal(f"{key}'s acceptance test is not a command the platform runs on "
                      "demand (an observable is judged by a person, a metric is read on "
                      "its schedule, a daily obligation at its deadline).", status_code=409)
    open_ids = session.execute(select(Task.id).where(
        Task.requirement_id == requirement.id,
        Task.status.in_(policy.OPEN_TASK_STATUSES))).scalars().all()
    if open_ids:
        raise Refusal(f"Work is still open under {key} ({', '.join(open_ids[:5])}); it is "
                      "judged by itself when that closes.", status_code=409)
    if requirement.failed_at_sha and not janitor.main_moved_since_last_check(
            session, requirement):
        raise Refusal(
            f"Main is still at {requirement.failed_at_sha[:7]}, the commit {key}'s test "
            "already failed at, and the same tree gives the same answer. It is judged "
            "again by itself when a change merges. If you believe main is right and the "
            "test is wrong, the test is what needs changing.", status_code=409)
    from_status = requirement.status
    requirement.status = RequirementStatus.CHECKING
    policy.record_requirement_event(session, requirement, RequirementStatus.CHECKING,
                                    f"agent:{ctx.agent.id}",
                                    note=f"re-check asked: {body.reason[:500]}",
                                    from_status=from_status)
    session.add(RunQueue(id=ids.new_id(ids.RUN), project_id=ctx.project.id, agent_id=None,
                         kind=RunKind.REQUIREMENT_CHECK,
                         trigger={"type": "requirement_check",
                                  "requirement_id": requirement.id},
                         requirement_id=requirement.id))
    notify(session, "yaaf_run_queue", ctx.project.id)
    return {"key": key, "status": requirement.status,
            "note": "queued: the platform runs the acceptance test on a fresh checkout of "
                    "main and the verdict arrives as a notice"}


@router.post("/requirement_edges")
def add_requirement_edge(
    body: RequirementDependency,
    ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal("Only the CEO sequences requirements.", status_code=403)
    target = session.get(Requirement, body.requirement_id)
    source = session.get(Requirement, body.depends_on_requirement_id)
    if (target is None or source is None or target.project_id != ctx.project.id
            or source.project_id != ctx.project.id):
        missing = body.requirement_id if target is None else body.depends_on_requirement_id
        raise Correctable(f"No requirement {missing} in this project; name one by key "
                          "(R-01) or id.", status_code=404)
    policy.check_requirement_edge(session, ctx.project, source, target)
    # Sequencing is a plan decision like the dial's verbs, and removing an edge
    # already is one (`unsequence`): adding one is held the same way.
    _not_while_he_decides(session, ctx.project.id, [target.key, source.key])
    session.add(RequirementEdge(
        id=ids.new_id(ids.REQUIREMENT_EDGE),
        project_id=ctx.project.id,
        from_requirement_id=source.id,
        to_requirement_id=target.id,
    ))
    return {"ok": True, "note": f"{target.key} now waits for {source.key}."}


# ── the commitment: the CEO asks, the platform computes, the chairman decides ──
#
# Note what is absent, again: there is no date field in the proposal — extra
# fields are a validation error, so a smuggled deliver_by dies at the schema —
# and no agent route accepts, moves or closes a commitment. The projection is
# computed by the platform, the transitions are the janitor's, and the date is
# the chairman's.


class CommitmentPropose(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(default=None, max_length=2000)


@router.post("/commitments")
def propose_commitment(
    body: CommitmentPropose, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    cons = effective(session, ctx.project.id)
    projection = policy.check_commitment_propose(session, ctx.project, cons, ctx.agent)
    projected = projection["projected_done_at"]
    # A promise is day-shaped — "by the 30th", never "by 14:07:22" — so the
    # proposed date is the end of the projected day. It also keeps a promise
    # accepted at exactly the projection from reading as late one tick later,
    # when the sliding projection has moved past it by seconds.
    deliver_by = projected.replace(hour=23, minute=59, second=59, microsecond=0)
    commitment = Commitment(
        id=ids.new_id(ids.COMMITMENT),
        project_id=ctx.project.id,
        status=CommitmentStatus.PROPOSED,
        deliver_by=deliver_by,
        proposed_by_agent_id=ctx.agent.id,
        note=(body.note or "").strip() or None,
        projected_done_at=projected,
        projection={"method": projection["method"], "note": projection["basis"]},
    )
    session.add(commitment)
    session.flush()
    if cons.commitment_authority == "ceo":
        # The dial holds the date's signature too. Self-acceptance is only ever
        # adopting the platform's own projection — the CEO still cannot write a
        # date — so what the grant really covers is the *commitment to it*.
        # Same freeze as the chairman's accept, disclosed the same loud way.
        from yaaf.server.api import admin as admin_api

        commitment.status = CommitmentStatus.ACCEPTED
        commitment.accepted_at = utcnow()
        admin_api._freeze_commitment_basis(session, ctx.project, commitment, cons)
        session.add(AuditLog(
            id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
            actor=f"agent:{ctx.agent.id}", action="commitment.self_accept",
            entity="commitment", entity_id=commitment.id,
            detail={"deliver_by": commitment.deliver_by.isoformat(),
                    "scope": commitment.scope_snapshot},
        ))
        chairman_notify(
            session, ctx.project,
            f"CEO committed to {commitment.deliver_by:%Y-%m-%d}",
            f"The CEO committed to delivering {len(commitment.scope_snapshot)} "
            f"requirement(s) by {commitment.deliver_by:%Y-%m-%d} — the platform's own "
            "projection, which the CEO cannot write, only adopt. From here the "
            "projection recomputes continuously; a slip freezes new scope and emails "
            "you, exactly as if you had signed it yourself. Move or decline it any "
            "time — those buttons never close.",
            attention=Attention.FYI,
        )
        return {
            "commitment_id": commitment.id,
            "status": commitment.status,
            "deliver_by": deliver_by.isoformat(),
            "basis": projection["basis"],
            "note": ("Committed. The constitution grants you the signature, so the "
                     "platform's projected date is now the promise — it is frozen, "
                     "audited, and it reaches the chairman in his briefing. A slip "
                     "freezes new scope on you the same as on anyone, and a slip "
                     "does mail him."),
        }
    return {
        "commitment_id": commitment.id,
        "status": commitment.status,
        "deliver_by": deliver_by.isoformat(),
        "basis": projection["basis"],
        "note": ("Proposed to the chairman. The date is the platform's own projection "
                 "— you did not write it and cannot. He accepts it (with this date or "
                 "his own), or declines; nothing binds until he does."),
    }


class FlagRaiseIn(BaseModel):
    flag_id: str
    # The boardroom message in which it was actually said. The flag closes
    # because the chairman was told, and this is the proof.
    message_id: str
    proposal: str = Field(min_length=20, max_length=4000)


@router.get("/flags")
def list_flags(ctx: RunContext = Depends(run_auth), session: Session = Depends(db)) -> dict:
    """What the platform has decided the chairman needs to hear."""
    from yaaf.server import flags as flag_lib

    rows = flag_lib.flags_for_context(session, ctx.project.id)
    unraised = sum(1 for f in rows if not f["raised"])
    return {
        "flags": rows,
        "unraised": unraised,
        "note": (
            "Each of these was opened by arithmetic or a failed check, not by anyone's "
            "judgement about whether it matters. Raise it in the boardroom with the "
            "numbers and a proposal, then close it with flag_raise. The chairman can "
            "see how many are unraised, so saying nothing is not a quiet option."
            if unraised else "Nothing outstanding."
        ),
    }


@router.post("/flags/raise")
def raise_flag(
    body: FlagRaiseIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Close a flag by having told the chairman, with what you propose doing.

    A flag cannot be closed by going quiet, and it cannot be closed by an alarm
    either. The proposal is required because a flag without one is anxiety
    forwarded to his desk: what a CEO adds over a monitoring alert is the
    sentence after the bad news — what broke, the arithmetic, the ways out, the
    one you would pick, and what you need from him.

    Closing it dismissively is legitimate and expected. "Failed on one order,
    the warehouse API was down four minutes, it self-healed, no action needed"
    is this verb working exactly as intended. What is no longer available is
    leaving it open while reporting that everything is fine.
    """
    from yaaf.core.models import Flag, FlagStatus

    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal(
            "Only the CEO speaks to the chairman. If you can see something he should "
            "know, tell the CEO — a suggestion survives your run.",
            status_code=403,
        )
    flag = session.get(Flag, body.flag_id)
    if flag is None or flag.project_id != ctx.project.id:
        raise Correctable("No such flag.", status_code=404)
    if flag.status != FlagStatus.OPEN:
        raise Refusal(
            f"That flag is already {flag.status}. One telling is enough.",
            status_code=409,
        )

    message = session.get(Message, body.message_id)
    boardroom = session.execute(
        select(Channel).where(Channel.project_id == ctx.project.id,
                              Channel.kind == ChannelKind.BOARDROOM)
    ).scalars().first()
    if (message is None or boardroom is None or message.channel_id != boardroom.id
            or message.sender_agent_id != ctx.agent.id):
        raise Correctable(
            "message_id must be a boardroom message you posted. The flag closes "
            "because the chairman was told; the message is the proof, and without it "
            "this verb would just be a way of marking bad news as handled.",
            status_code=422,
        )

    flag.status = FlagStatus.RAISED
    flag.raised_at = utcnow()
    flag.raised_in_message_id = message.id
    flag.proposal = body.proposal.strip()
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="flag.raised",
        entity="flag", entity_id=flag.id,
        detail={"kind": flag.kind, "message_id": message.id,
                "proposal": flag.proposal[:500]},
    ))
    return {
        "flag_id": flag.id,
        "status": flag.status,
        "note": "Raised. He has it, with what you propose — that is the job.",
    }


class OverrunAccountIn(BaseModel):
    overrun_id: str
    # What the extra bought, and whether you would spend it again. Long minimum
    # on purpose: "we went over" is not an account, and a month past its plan is
    # exactly where a short answer is worth nothing.
    account: str = Field(min_length=80, max_length=8000)
    # What the budget should be, in the project's own unit — or null for "leave
    # it". Asking for a number here rather than accepting a shrug is the point:
    # the budget only ever converges on reality if somebody proposes the
    # correction from the side that watched the money go.
    recommend_budget: float | None = Field(default=None, ge=0)


@router.post("/overrun_account")
def overrun_account(
    body: OverrunAccountIn, ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db)
) -> dict:
    """Say what the extra spend bought. The move that did not exist before.

    A project used to have two options when the money ran short: stay under
    the number, or be paused by it. Neither of those is what a person does. A
    person goes over when the work needs it and reports — and then the two of
    them decide whether the number was wrong or the work was.

    Note what this verb deliberately cannot touch. The breakdown is the
    platform's, computed from the ledger; you explain it, you do not restate
    it. And the recommendation is a recommendation: raising the budget is the
    chairman's, because a CEO that could raise its own budget has no budget.
    """
    from yaaf.core.models import BudgetOverrun

    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal(
            "The month's spend is the CEO's to account for. If you have something "
            "the CEO should know about what the work cost, send a suggestion.",
            status_code=403,
        )
    overrun = session.get(BudgetOverrun, body.overrun_id)
    if overrun is None or overrun.project_id != ctx.project.id:
        raise Correctable("No such overrun on this project.", status_code=404)
    if overrun.ceo_account is not None:
        raise Refusal(
            "That overrun already has your account on it. If the picture has "
            "changed materially, say so in the boardroom — rewriting the record "
            "after the fact is how an account stops being one.",
            status_code=409,
        )
    overrun.ceo_account = body.account.strip()
    overrun.accounted_at = utcnow()
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="overrun.accounted",
        entity="budget_overrun", entity_id=overrun.id,
        detail={"recommend_budget": body.recommend_budget,
                "account": overrun.ceo_account[:500]},
    ))
    if body.recommend_budget is not None:
        overrun.breakdown = {**(overrun.breakdown or {}),
                             "ceo_recommended_budget": body.recommend_budget}
    return {
        "overrun_id": overrun.id,
        "note": (
            "Filed. It is on his desk with the platform's own breakdown beside it, "
            "and he decides whether the number was wrong or the work was — both are "
            "ordinary answers. Raise the flag as well, so he reads it where he "
            "reads everything else."
        ),
    }


class CycleGoalIn(BaseModel):
    goal: str = Field(min_length=10, max_length=4000)
    # A deadline the world imposes. Optional: many rhythms are just a rhythm.
    due_at: datetime | None = None
    # Where the date came from. Required WITH a date, never without one.
    due_source_kind: str | None = Field(default=None, pattern="^(calendar|data)$")
    due_source_url: str | None = Field(default=None, max_length=2000)
    due_source_note: str | None = Field(default=None, max_length=2000)
    due_source_fetched_at: datetime | None = None
    due_source_sha256: str | None = Field(default=None, max_length=64)


@router.post("/cycle_goal")
def set_cycle_goal(
    body: CycleGoalIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """What this turn of the rhythm is for, and when its work is actually due.

    A deadline the outside world imposes is a FACT, not a promise — the
    gameweek deadline, the carrier's cutoff, the filing date. The rule that the
    CEO cannot write a date governs promises against scope, and this is not
    one: nothing here says the work WILL be done, only when the world stops
    accepting it. So the CEO may record it, and must say where it came from.

    Whether the work will be done by then stays where it belongs — in
    `capacity_forecast`, computed by the same code that decides whether a run
    may start, and reported whether or not it flatters anyone.

    Before this, an Operate cycle had a number and a narrative but no goal and
    no due-by, so both lived in prose in a chat message. Nothing could check
    them, count them, or notice when one was about to be missed.
    """
    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal(
            "The cycle's goal is the whole project's, so the CEO sets it. If you "
            "believe this cycle is aimed at the wrong thing, say so to the CEO — a "
            "suggestion survives your run.",
            status_code=403,
        )
    if not shape.runs_on_cycles(ctx.project):
        raise Refusal(
            "Cycles belong to Operate projects and to a Code Factory in upkeep; this "
            f"one is {shape.label(ctx.project.mode)}"
            + (", still being built. " if shape.is_factory(ctx.project) else ". ")
            + ("Deliver, and a factory being built, promise a date through a "
               "commitment; Explore has a window rather than a rhythm."),
            status_code=422,
        )
    cycle = policy.current_cycle(session, ctx.project.id)
    if cycle is None:
        raise Refusal("No cycle is open yet; the janitor opens one within a tick.",
                      status_code=409)

    source = None
    if body.due_at is not None:
        if body.due_source_kind is None:
            raise Correctable(
                "A due date needs its provenance. You may record a deadline because a "
                "deadline is a fact you discovered, not a date you wrote — and a fact "
                "cites its source. Pass due_source_kind='data' with the URL you read "
                "it from, or 'calendar' when it follows from the rhythm itself.",
                status_code=422,
            )
        if body.due_source_kind == "data" and not body.due_source_url:
            raise Correctable(
                "due_source_kind='data' means you read this date somewhere. Name the "
                "URL, so the next cycle can check whether it moved.",
                status_code=422,
            )
        source = {
            "kind": body.due_source_kind,
            "url": body.due_source_url,
            "note": body.due_source_note,
            "fetched_at": (body.due_source_fetched_at.isoformat()
                           if body.due_source_fetched_at else None),
            "snapshot_sha256": body.due_source_sha256,
            "recorded_by": ctx.agent.id,
            "recorded_at": utcnow().isoformat(),
        }

    cycle.goal = body.goal.strip()
    if body.due_at is not None:
        cycle.due_at = body.due_at
        cycle.due_source = source

    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="cycle.goal_set",
        entity="cycle", entity_id=cycle.id,
        detail={"goal": cycle.goal[:500],
                "due_at": cycle.due_at.isoformat() if cycle.due_at else None,
                "due_source": cycle.due_source},
    ))

    forecast = None
    if cycle.due_at is not None:
        from yaaf.server.capacity import capacity_forecast

        forecast = capacity_forecast(
            session, ctx.project, effective(session, ctx.project.id), cycle.due_at)

    return {
        "cycle": cycle.ordinal,
        "goal": cycle.goal,
        "due_at": cycle.due_at.isoformat() if cycle.due_at else None,
        "rolls_on_due_at": cycle.due_at is not None,
        "capacity": forecast,
        "note": (
            "Recorded. The cycle now rolls on this date rather than the "
            "constitution's rhythm."
            if cycle.due_at is not None else
            "Recorded. No due date, so this cycle rolls on the constitution's rhythm."
        ) + (
            " The capacity block is the platform's own arithmetic on whether the open "
            "work fits before then — if `feasible` is false, that is a fact to take to "
            "the chairman now, with the numbers and what you propose cutting or raising."
            if forecast is not None else ""
        ),
    }


class CommitmentReset(BaseModel):
    reason: str = Field(min_length=10, max_length=4000)


@router.post("/commitments/reset")
def reset_commitment(
    body: CommitmentReset, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Reset a promise that stopped holding, to the platform's own projection.

    The counterpart of the chairman's Move button, held by whoever
    `commitment_authority` says. It exists because the alternative was worse:
    an autonomous CEO whose date had slipped could cut scope and could finish
    work, but if the honest answer was "this date cannot hold" its only
    remaining move was to file an approval — putting a decision the chairman
    had explicitly delegated back on his desk, with a default-deny clock on it.

    What does NOT change is the rule under the rule: the CEO cannot write a
    date. The new `deliver_by` is the end of the day the platform currently
    projects, computed by the same producer that stamps a proposal. A reset
    therefore buys no slack that the measured pace has not already spent — it
    can only stop a promise from being a number nobody believes.
    """
    cons = effective(session, ctx.project.id)
    commitment, projection = policy.check_commitment_reset(
        session, ctx.project, cons, ctx.agent)
    old = commitment.deliver_by
    projected = projection["projected_done_at"]
    # Day-shaped, exactly as a proposal is: a promise is "by the 30th", never
    # "by 14:07:22", and an end-of-day date cannot read as late one tick after
    # the sliding projection catches up with it.
    commitment.deliver_by = projected.replace(hour=23, minute=59, second=59, microsecond=0)
    resets = policy.commitment_resets(session, commitment) + 1
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="commitment.self_move",
        entity="commitment", entity_id=commitment.id,
        detail={"from": old.isoformat(), "to": commitment.deliver_by.isoformat(),
                "reason": body.reason, "basis": projection.get("basis"),
                "reset_count": resets},
    ))
    # The count travels with the disclosure on purpose. One reset is a project
    # adapting to what it learned; the fourth in a fortnight is a date nobody
    # should believe, and the chairman should not have to count them himself to
    # find that out.
    tally = ("This is the first time this promise has been reset."
             if resets == 1 else
             f"This promise has now been reset {resets} times.")
    chairman_notify(
        session, ctx.project,
        f"CEO reset the delivery date to {commitment.deliver_by:%Y-%m-%d}",
        f"{old:%Y-%m-%d} → {commitment.deliver_by:%Y-%m-%d}\n\nIts reason: {body.reason}"
        f"\n\nThe new date is the platform's own projection ({projection.get('basis')}) "
        "— the CEO cannot write a date, only adopt the arithmetic's. "
        f"{tally}\n\nExercised under commitment_authority: ceo. Move it yourself, cut "
        "scope, or turn the dial back — those buttons never close.",
        attention=Attention.FYI,
    )
    # Re-walk the status now, through the same producer the janitor uses, so a
    # freeze lifts (or persists) on the spot rather than on the next tick.
    from yaaf.server import janitor

    janitor.check_commitments(session, ctx.project, cons)
    return {
        "commitment_id": commitment.id,
        "status": commitment.status,
        "was": old.isoformat(),
        "deliver_by": commitment.deliver_by.isoformat(),
        "basis": projection.get("basis"),
        "resets": resets,
        "note": ("Reset to the platform's projection and disclosed to the chairman in "
                 "full. The scope freeze lifts only if the arithmetic now fits inside "
                 "the new date. Resetting is not free: he can see how many times you "
                 "have done it, and a promise reset repeatedly is a plan problem you "
                 "should be naming rather than a date problem you keep solving."),
    }


# ── the review: the CEO's half of the meeting ───────────────────────────────────


class ReviewNarrativeIn(BaseModel):
    narrative: str = Field(min_length=50, max_length=20_000)
    recommended: str | None = Field(default=None, max_length=10_000)


@router.post("/review_narrative")
def file_review_narrative(
    body: ReviewNarrativeIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """The variance narrative, into the open review. Note the shape of the
    verb: the CEO explains the numbers, it does not produce them — the
    platform's snapshot was frozen when the janitor opened the meeting, so
    there is nothing here for a narrative to massage."""
    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal(
            "The review narrative is the CEO's. If you have variance to explain, "
            "tell the CEO — your channel for that is a message or a suggestion.",
            status_code=403,
        )
    review = session.execute(
        select(Review).where(Review.project_id == ctx.project.id,
                             Review.status == ReviewStatus.OPEN)
    ).scalar_one_or_none()
    if review is None:
        raise Refusal(
            "No review is open. The janitor opens them on the constitution's "
            "cadence; you will be woken when one is.",
            status_code=409,
        )
    if review.narrative is not None:
        raise Refusal(
            f"Review #{review.number} already has your narrative. The meeting is "
            "with the chairman now — his decisions arrive as notices.",
            status_code=409,
        )
    # He reads both: `recommended` is the paragraph the Review tab leads with,
    # so it is held to a boardroom message's limits; the narrative is the
    # reasoning behind a fold, so it may run longer but not in run-on
    # sentences. Same measure as the boardroom (`yaaf.server.plain`).
    policy.check_plain_parts({"narrative": body.narrative})
    policy.check_plain_message("recommended", body.recommended)
    review.narrative = body.narrative.strip()
    review.recommended = (body.recommended or "").strip() or None
    review.narrative_run_id = ctx.run.id
    review.narrative_filed_at = utcnow()
    chairman_notify(
        session, ctx.project, f"review #{review.number}: the CEO's narrative is in",
        body.narrative[:2000]
        + (f"\n\nRecommends: {review.recommended[:1000]}" if review.recommended else "")
        + "\n\nTake the meeting on the Review tab.",
        attention=Attention.FYI,
    )
    return {"review_number": review.number,
            "note": ("Filed. The chairman decides from here — cut, add, reword, "
                     "move the date, raise the budget, or accept the slip. Each "
                     "decision reaches you as a notice with his reason. Next time, "
                     "file a status report with review_report instead: it is what "
                     "the meeting is built around now.")}


# ── the status report: the CEO's half of the meeting, structured ───────────────

#: The six levers, as the chairman's screen names them. An ask that names
#: anything else is not a lever and is refused.
REVIEW_LEVERS = {
    "cut": "Cut scope", "add": "Add scope", "reword": "Reword",
    "move_date": "Move the date", "raise_budget": "Raise the budget",
    "accept_slip": "Accept the slip",
}
REPORT_NEXT_MAX = 12


class ReportVariance(BaseModel):
    what: str = Field(min_length=10, max_length=4000)
    largest_cause: str = Field(min_length=10, max_length=600)


class ReportNextItem(BaseModel):
    what: str = Field(min_length=10, max_length=400)
    serves: str = Field(min_length=1, max_length=40)
    by: datetime | None = None


class ReportLever(BaseModel):
    kind: str = Field(pattern="^(cut|add|reword|move_date|raise_budget|accept_slip)$")
    detail: str = Field(min_length=5, max_length=600)


class ReportAsk(BaseModel):
    kind: str = Field(pattern="^(proceed|change)$")
    levers: list[ReportLever] = Field(default_factory=list)
    why: str | None = Field(default=None, max_length=2000)


class ReportOutcome(BaseModel):
    item: int = Field(ge=0, le=REPORT_NEXT_MAX)
    outcome: str = Field(pattern="^(done|partly|not_done|dropped)$")
    note: str | None = Field(default=None, max_length=400)


class ReviewReportIn(BaseModel):
    done: str = Field(min_length=30, max_length=1200)
    # One line per item of what it said it would do last meeting. Required
    # whenever there was a last plan; the platform's mark sits beside each.
    last_plan: list[ReportOutcome] = Field(default_factory=list, max_length=REPORT_NEXT_MAX)
    variance: ReportVariance
    next: list[ReportNextItem] = Field(max_length=REPORT_NEXT_MAX)
    goal_effect: str = Field(min_length=10, max_length=600)
    ask: ReportAsk


def _report_serves(session: Session, project: Project) -> dict[str, str]:
    """What a `next` item may serve, and what to call it in a refusal: open
    requirements by key, live bets by id, and the open cycle on Operate. The
    same rule as "a task that serves no requirement is refused", applied to a
    plan — a list of things that serve nothing is how a project stays busy
    without finishing."""
    allowed: dict[str, str] = {}  # how the CEO may spell it -> how it is recorded
    if project.mode == ProjectMode.EXPLORE:
        for h in session.execute(
            select(Hypothesis).where(Hypothesis.project_id == project.id,
                                     Hypothesis.status == HypothesisStatus.ACTIVE)
        ).scalars():
            allowed[h.id.upper()] = h.id
    else:
        for r in policy.scope_requirements(session, project.id):
            if r.status in policy.OPEN_REQUIREMENT_STATUSES:
                allowed[r.key.upper()] = r.key
        if shape.runs_on_cycles(project) and policy.current_cycle(session, project.id):
            allowed["CYCLE"] = "cycle"
    return allowed


def _check_last_plan(review: Review, body: ReviewReportIn) -> None:
    """Plan versus actual, the half the CEO writes. Every item of what it said
    it would do gets one line, and "done" against a requirement the platform
    holds open is refused naming the key — the same rule as "nothing but the
    platform writes met", applied to the meeting. Without this the table
    would be an agent grading its own last plan."""
    prior_plan = ((review.numbers or {}).get("prior") or {}).get("plan") or []
    by_index = {p["item"]: p for p in prior_plan}
    if not prior_plan:
        if body.last_plan:
            raise Correctable(
                "`last_plan` names items, but the previous meeting recorded no plan. "
                "Leave it empty this time; from the next meeting on it is required.",
                status_code=422,
            )
        return
    covered = {o.item for o in body.last_plan}
    for p in prior_plan:
        if p["item"] not in covered:
            raise Correctable(
                f"`last_plan` says nothing about item {p['item']} ({p['what'][:80]!r}, "
                f"serving {p['serves']}). Every item of what you said you would do last "
                "meeting gets one line: done, partly, not_done or dropped, with a note.",
                status_code=422,
            )
    for o in body.last_plan:
        p = by_index.get(o.item)
        if p is None:
            raise Correctable(
                f"`last_plan` names item {o.item}; the previous plan had "
                f"{len(prior_plan)} item(s), numbered from 0.",
                status_code=422,
            )
        if o.outcome != "done":
            continue
        if p["kind"] == "requirement" and p["mark"] != "true":
            raise Correctable(
                f"You say item {o.item} is done; the platform holds {p['serves']} "
                f"{p['mark']}. Done is never self-graded — a requirement is true when "
                "the platform says so. Say partly or not_done, and what is left.",
                status_code=422,
            )
        if p["kind"] == "cycle" and p["mark"] != "completed":
            raise Correctable(
                f"You say item {o.item} is done; the record says {p['says']}. "
                "Say partly or not_done, and what carried.",
                status_code=422,
            )


def _render_report(body: ReviewReportIn) -> tuple[str, str | None]:
    """The free-text pair every older reader of the filing reads — the green
    rule, the cycle narrative, the closing mail. Rendered from the report so
    there is one filing, not two that can disagree."""
    lines = [
        body.variance.what.strip(),
        f"Largest cause: {body.variance.largest_cause.strip()}",
        f"What the period bought: {body.done.strip()}",
        *(["Last plan: " + "; ".join(
            f"item {o.item} {o.outcome.replace('_', ' ')}"
            + (f" — {o.note.strip()}" if o.note else "")
            for o in body.last_plan)] if body.last_plan else []),
        "Next: " + "; ".join(
            f"{item.what.strip()} (serves {item.serves}"
            + (f", by {item.by:%Y-%m-%d}" if item.by else "") + ")"
            for item in body.next),
        body.goal_effect.strip(),
    ]
    if body.ask.kind == "proceed":
        return "\n\n".join(lines), None
    asked = "; ".join(f"{REVIEW_LEVERS[lever.kind]}: {lever.detail.strip()}"
                      for lever in body.ask.levers)
    return "\n\n".join(lines), asked + (f" — {body.ask.why.strip()}" if body.ask.why else "")


@router.post("/review_report")
def file_review_report(
    body: ReviewReportIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """The CEO's status report, into the open review: what the period bought,
    what moved against the plan, what it will do next, and the ask. The list
    of what was done is the platform's (`review.record`) and is not accepted
    here; the CEO explains it. Every section is required, every `next` item
    must serve something the platform holds open, and the ask names real
    levers or none — each a refusal, because a report with a hole in it is a
    meeting the chairman has to hold by himself."""
    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal(
            "The status report is the CEO's. If you have something for the meeting, "
            "tell the CEO — your channel for that is a message or a suggestion.",
            status_code=403,
        )
    review = session.execute(
        select(Review).where(Review.project_id == ctx.project.id,
                             Review.status == ReviewStatus.OPEN)
    ).scalar_one_or_none()
    if review is None:
        raise Refusal(
            "No review is open. The janitor opens them on the constitution's "
            "cadence; you will be woken when one is.",
            status_code=409,
        )
    if review.narrative is not None:
        raise Refusal(
            f"Review #{review.number} already has your report. The meeting is "
            "with the chairman now — his decisions arrive as notices.",
            status_code=409,
        )
    if not body.next:
        raise Correctable(
            "`next` is empty. A status report says what the next period will do, "
            "one item per line, each serving something open. If nothing is left to "
            "do, say so in `done` and name what settles the project.",
            status_code=422,
        )
    allowed = _report_serves(session, ctx.project)
    for item in body.next:
        if item.serves.strip().upper() not in allowed:
            what = (
                "a live bet, by id" if ctx.project.mode == ProjectMode.EXPLORE
                else "an open requirement, by key"
                + (", or `cycle`" if shape.runs_on_cycles(ctx.project) else "")
            )
            raise Correctable(
                f"`next` item {item.what[:80]!r} serves {item.serves!r}, which is not "
                f"something this project holds open. Each item must serve {what}"
                + (f" — one of {', '.join(sorted(allowed.values()))}." if allowed
                   else "; nothing is open right now, so propose scope first."),
                status_code=422,
            )
    if body.ask.kind == "change" and not body.ask.levers:
        raise Correctable(
            "An ask of `change` names at least one lever: cut, add, reword, "
            "move_date, raise_budget or accept_slip, each with the detail the "
            "chairman would need to pull it. If nothing should change, the ask "
            "is `proceed`.",
            status_code=422,
        )
    if body.ask.kind == "proceed" and body.ask.levers:
        raise Correctable(
            "An ask of `proceed` carries no levers — `proceed` means nothing needs "
            "him. If you want something changed, the ask is `change`.",
            status_code=422,
        )
    _check_last_plan(review, body)
    # He reads every part of this cold. `done` is the paragraph the screen
    # leads with, so it is held to a boardroom message's limits; the rest may
    # run longer but not in run-on sentences — the same measure as the
    # boardroom (`yaaf.server.plain`), carried over with the old filing's.
    policy.check_plain_message("done", body.done)
    policy.check_plain_parts({
        "variance.what": body.variance.what,
        "variance.largest_cause": body.variance.largest_cause,
        "goal_effect": body.goal_effect,
        "ask.why": body.ask.why,
        **{f"next[{i}].what": item.what for i, item in enumerate(body.next)},
        **{f"ask.levers[{i}].detail": lever.detail
           for i, lever in enumerate(body.ask.levers)},
        **{f"last_plan[{i}].note": o.note for i, o in enumerate(body.last_plan)},
    })

    report = body.model_dump(mode="json")
    report["next"] = [
        {**item, "serves": allowed[item["serves"].strip().upper()]}
        for item in report["next"]
    ]
    review.report = report
    review.narrative, review.recommended = _render_report(body)
    review.narrative_run_id = ctx.run.id
    review.narrative_filed_at = utcnow()
    chairman_notify(
        session, ctx.project, f"review #{review.number}: the CEO's report is in",
        (f"Ask: {review.recommended[:1000]}\n\n" if review.recommended
         else "Ask: proceed — nothing needs you.\n\n")
        + review.narrative[:2500]
        + "\n\nTake the meeting on the Review tab.",
        attention=Attention.FYI,
    )
    return {"review_number": review.number,
            "next_items": len(report["next"]),
            "note": ("Filed. The chairman reads it from here; his decisions arrive "
                     "as notices with his reasons, and your `next` list is on the "
                     "record for the next meeting.")}


# ── evidence, hypotheses, decisions ─────────────────────────────────────────────


class EvidenceAdd(BaseModel):
    kind: str
    description: str = Field(min_length=10)
    source_url: str | None = None
    task_id: str | None = None
    occurred_at: datetime | None = None


@router.post("/evidence")
def evidence_add(
    body: EvidenceAdd, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    if body.task_id is None:
        # Clearly meant: the work this run holds. A run woken for one task, or
        # an agent holding exactly one claimed task (it may hold no more), has
        # only one thing its observation can have come from. Five runs ended
        # in a month on being refused for not naming it. Two candidates or
        # none and it is still refused, as before: that is a real question.
        held = ([ctx.run.task_id] if ctx.run.task_id else session.execute(
            select(Task.id).where(Task.project_id == ctx.project.id,
                                  Task.status == TaskStatus.CLAIMED,
                                  or_(Task.claimed_by_agent_id == ctx.agent.id,
                                      Task.assignee_agent_id == ctx.agent.id))
        ).scalars().all())
        if len(held) == 1:
            body.task_id = held[0]
    policy.check_evidence_add(session, ctx.project, body.kind, body.source_url,
                              body.task_id)
    row = Evidence(
        id=ids.new_id(ids.EVIDENCE),
        project_id=ctx.project.id,
        task_id=body.task_id,
        created_by_agent_id=ctx.agent.id,
        kind=body.kind,
        provenance=EvidenceProvenance.AGENT_CLAIMED,
        description=body.description,
        source_url=body.source_url,
        verification=(
            VerificationStatus.PENDING
            if body.kind == EvidenceKind.EXTERNAL
            else VerificationStatus.NOT_APPLICABLE
        ),
        occurred_at=body.occurred_at,
    )
    session.add(row)
    notify(session, "yaaf_verify", row.id)
    note = None
    if body.kind == EvidenceKind.EXTERNAL:
        note = (
            "Recorded as agent_claimed/pending. It counts toward drought and the external "
            "floor only after the platform verifies the source — the verifier fetches it, "
            "hashes it, and checks the domain is not one this project controls."
        )
    return {"id": row.id, "verification": row.verification, "note": note}


class HypothesisIn(BaseModel):
    statement: str = Field(min_length=10)
    kill_condition: str = Field(min_length=10)
    kill_date: datetime


@router.post("/hypotheses")
def hypothesis_add(
    body: HypothesisIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    if ctx.agent.kind != "ceo":
        raise Refusal("Only the CEO states hypotheses.", status_code=403)
    if body.kill_date <= utcnow():
        raise Correctable("kill_date must be in the future — a dated, falsifiable condition.")
    row = Hypothesis(
        id=ids.new_id(ids.HYPOTHESIS),
        project_id=ctx.project.id,
        statement=body.statement,
        kill_condition=body.kill_condition,
        kill_date=body.kill_date,
        created_by_agent_id=ctx.agent.id,
    )
    session.add(row)
    return {"id": row.id, "kill_date": body.kill_date.isoformat()}


class HypothesisKill(BaseModel):
    reason: str = Field(min_length=10)


@router.post("/hypotheses/{hypothesis_id}/kill")
def hypothesis_kill(
    hypothesis_id: str,
    body: HypothesisKill,
    ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    if ctx.agent.kind != "ceo":
        raise Refusal("Only the CEO kills hypotheses.", status_code=403)
    row = session.get(Hypothesis, hypothesis_id)
    if row is None or row.project_id != ctx.project.id:
        raise Correctable("Unknown hypothesis.", status_code=404)
    row.status = HypothesisStatus.KILLED
    session.add(
        Decision(
            id=ids.new_id(ids.DECISION),
            project_id=ctx.project.id,
            by_agent_id=ctx.agent.id,
            subject=f"Killed hypothesis {row.id}",
            body=body.reason,
        )
    )
    return {"id": row.id, "status": row.status}


class DecisionIn(BaseModel):
    subject: str = Field(min_length=4, max_length=300)
    body: str = Field(min_length=10)


@router.post("/decisions")
def decision_add(
    body: DecisionIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    row = Decision(
        id=ids.new_id(ids.DECISION),
        project_id=ctx.project.id,
        by_agent_id=ctx.agent.id,
        subject=body.subject,
        body=body.body,
    )
    session.add(row)
    return {"id": row.id}


# ── approvals & spend ───────────────────────────────────────────────────────────



def _inbox_link(item_key: str) -> str:
    """The Inbox row's link on a line of its own, or nothing when this install
    has no browser-facing origin to build one from."""
    url = inbox_url(item_key)
    return f"\n{url}" if url else ""


def _file_approval(session: Session, ctx: RunContext, kind: str, title: str,
                   body: str, amount_usd: float | None = None,
                   recommendation: str | None = None) -> Approval:
    """ONE way an agent puts something on the chairman's desk: same id, same
    expiry arithmetic, same default-deny clock, whichever lane filed it."""
    cons = effective(session, ctx.project.id)
    row = Approval(
        id=ids.new_id(ids.APPROVAL),
        project_id=ctx.project.id,
        kind=kind,
        requested_by_agent_id=ctx.agent.id,
        title=title,
        body=body,
        amount_usd=amount_usd,
        recommendation=(recommendation or "").strip() or None,
        expires_at=utcnow() + timedelta(days=cons.approval_timeout_days),
    )
    session.add(row)
    return row


class ApprovalRequest(BaseModel):
    kind: str
    title: str = Field(min_length=4, max_length=300)
    body: str = Field(min_length=10)
    # Required for the reason a capacity request spells out "what happens
    # without it": the default on most projects is no, so the one thing he must
    # know to decide is what "no" costs — and it is the line a request written
    # from inside the work leaves out, because to its author it is obvious.
    if_declined: str = Field(min_length=10, max_length=2000)
    # Required for the same reason, from the other side: what you recommend
    # and the one reason, as the first line he reads. "Frame requests as
    # recommendations you would defend" was advice in the response; a card
    # that had to guess the recommendation from the case was the result.
    recommendation: str = Field(min_length=10, max_length=300)
    amount_usd: float | None = None


@router.post("/approvals")
def approval_request(
    body: ApprovalRequest, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    cons = effective(session, ctx.project.id)
    if body.kind == ApprovalKind.BRIEF:
        # A brief is applied by being confirmed, so it must carry the text to
        # apply. Prose describing a new direction would be confirmed and change
        # nothing.
        raise Correctable("A brief is filed with brief_propose, which carries the goal and "
                      "standing orders his Confirm puts in force.", status_code=422)
    if body.kind == ApprovalKind.TOOL_PERMISSION:
        # Same reason: approving one is what moves the tool, so it must name
        # the tool and the move. Prose asking for access would be approved and
        # move nothing — and the agent would read the yes as permission.
        raise Correctable("A tool permission is asked for with tool_permission_request, which "
                      "names the source, the tool and the move his yes applies.",
                      status_code=422)
    # An approval is a blocker on a human's desk with a default-deny clock on
    # it. Filing one for something the dial already put in the CEO's hands is
    # the one way an autonomous project can still stall on its chairman.
    policy.check_approval_request(cons, body.kind)
    row = _file_approval(
        session, ctx, body.kind, body.title,
        f"{body.body.strip()}\n\nWhat happens without it: {body.if_declined.strip()}",
        body.amount_usd, recommendation=body.recommendation)
    session.flush()
    # Told now, not two days before it decides itself. The expiry chase was the
    # first word he heard of a spend, legal or tool approval — five days into a
    # seven-day default-deny clock — so silence became a veto he never got to
    # cast. The ration still applies; the expiry nag still follows.
    silence = "yes" if policy.silence_approves(cons, body.kind) else "no"
    chairman_notify(
        session, ctx.project, f"waiting on your decision: {body.title}",
        f"Recommended: {row.recommendation}\n\n{row.body[:4000]}\n\n"
        f"If you have not decided by {chairman_time(row.expires_at, cons.timezone)}, "
        f"the answer is {silence}."
        + (f"\nCan you undo a yes? {undo}" if (undo := approval_undo(row.kind)) else "")
        + f"\n{inbox_line(row.id)}",
        kind="approval_requested", data={"approval": approval_row(row)},
        attention=Attention.ASK,
        waits_on=("approval", row.id),
    )
    return {
        "id": row.id,
        "expires_at": row.expires_at.isoformat(),
        "note": (
            f"If the chairman does not decide within {cons.approval_timeout_days} days this "
            f"expires as DENIED and you will be woken to re-plan. Frame requests as "
            f"recommendations you would defend, not open questions."
        ),
    }


# ── asks: a question to him that cannot go quiet ────────────────────────────────


class AskIn(BaseModel):
    title: str = Field(min_length=4, max_length=300)
    body: str = Field(min_length=10)
    # Required, because the question alone is what kept reaching him: a line
    # that made sense to the CEO, who had just spent a run inside the work,
    # and to nobody who had not. Why it matters now is the half only the asker
    # knows; the platform cannot add it afterwards.
    why: str = Field(min_length=20, max_length=2000)
    # Optional: a question of fact has no options and nothing to recommend,
    # and a required field that is sometimes meaningless gets filled with
    # "n/a". When there IS a choice, these are what make it answerable in one
    # reading instead of a round trip.
    options: list[str] = Field(default_factory=list, max_length=4)
    recommendation: str | None = Field(default=None, min_length=10, max_length=2000)
    answer_by_hours: float = Field(gt=0)
    # Long enough that "decide later" does not fit. The value of this field is
    # that it is written before the answer is known; a placeholder would make
    # the whole mechanism ceremonial.
    default_action: str = Field(min_length=20, max_length=2000)

    @field_validator("options")
    @classmethod
    def _options_are_short(cls, options: list[str]) -> list[str]:
        if any(len(o) > 300 for o in options):
            raise ValueError("each option is one line he can pick — 300 characters at most")
        return options


class AskCloseIn(BaseModel):
    ask_id: str
    message_id: str


def _ask_case(body: AskIn) -> str:
    """The question as he reads it, labelled, wherever it reaches him.

    One string, stored as the ask's body, so the boardroom, the desk, the
    Decisions screen and the email chase all show the same case in the same
    order — the same way a capacity request spells out what it buys, what it
    costs and what happens without it.
    """
    parts = [body.body.strip(), f"Why it matters: {body.why.strip()}"]
    options = [o.strip() for o in body.options if o.strip()]
    if options:
        parts.append("The options:\n" + "\n".join(f"- {o}" for o in options))
    if body.recommendation:
        parts.append(f"What I recommend: {body.recommendation.strip()}")
    return "\n\n".join(parts)


@router.post("/asks")
def ask_chairman(
    body: AskIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Put a question to the chairman, with the moment you stop waiting.

    This is deliberately not a status, so the reporting cadence never sees it.
    A cadence exists to stop a CEO narrating at him; it was never meant to stop
    one asking him something the next move depends on — and when it did, the
    project sat for six hours on a finished deliverable while his desk said
    nothing was waiting.

    It does not block. Keep working: the whole point of `default_action` is
    that the project has somewhere to go if he says nothing at all.
    """
    from yaaf.core.models import Ask

    cons = effective(session, ctx.project.id)
    policy.check_ask(session, ctx.project, ctx.agent, cons, body.answer_by_hours)
    policy.check_plain_parts({
        "title": body.title, "body": body.body, "why": body.why,
        "recommendation": body.recommendation, "default_action": body.default_action,
        **{f"options[{i}]": o for i, o in enumerate(body.options)}})
    boardroom = session.execute(
        select(Channel).where(Channel.project_id == ctx.project.id,
                              Channel.kind == ChannelKind.BOARDROOM)
    ).scalars().first()
    if boardroom is None:
        raise Refusal("This project has no boardroom.", status_code=404)

    answer_by = utcnow() + timedelta(hours=body.answer_by_hours)
    case = _ask_case(body)
    message = Message(
        id=ids.new_id(ids.MESSAGE),
        project_id=ctx.project.id,
        channel_id=boardroom.id,
        sender_agent_id=ctx.agent.id,
        body=(f"**{body.title}**\n\n{case}\n\n"
              f"_Answer by {chairman_time(answer_by, cons.timezone)}. "
              f"If I have not heard from you: {body.default_action}_"),
    )
    session.add(message)
    row = Ask(
        id=ids.new_id(ids.ASK),
        project_id=ctx.project.id,
        asked_by_agent_id=ctx.agent.id,
        title=body.title,
        body=case,
        answer_by=answer_by,
        default_action=body.default_action.strip(),
        options=[o.strip() for o in body.options if o.strip()] or None,
        recommendation=(body.recommendation or "").strip() or None,
        asked_in_message_id=message.id,
    )
    session.add(row)
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="ask.opened",
        entity="ask", entity_id=row.id,
        detail={"title": body.title, "answer_by": answer_by.isoformat(),
                "default_action": row.default_action[:500]},
    ))
    # Told now, the way an approval is: the first email he got about a question
    # was the chase near its deadline, so its default could land before he had
    # read it. It names the default and the moment, which is the whole of what
    # makes ignoring it a choice.
    chairman_notify(
        session, ctx.project, f"a question from your CEO: {body.title}",
        f"{case[:4000]}\n\n"
        f"If you have not answered by {chairman_time(answer_by, cons.timezone)}: "
        f"{row.default_action}\n{inbox_line(row.id)}",
        kind="ask_opened", data={"ask_id": row.id, "answer_by": answer_by.isoformat()},
        attention=Attention.ASK,
        waits_on=("ask", row.id),
    )
    notify(session, WAKE_CHANNEL, ctx.project.id)
    return {
        "ask_id": row.id,
        "message_id": message.id,
        "answer_by": answer_by.isoformat(),
        "note": (
            "Asked, and on his desk until he answers. You are not blocked — keep "
            f"working. If he says nothing by {answer_by.isoformat(timespec='minutes')} "
            "you will be woken to do exactly what you just wrote down, and to tell him "
            "you did."
        ),
    }


@router.post("/asks/close")
def close_ask(
    body: AskCloseIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Close an ask by having acted on it and said so in the boardroom.

    Same shape as raising a flag, for the same reason: the row exists to make
    silence visible, so it cannot be cleared by more silence. An ask he
    answered closes when the CEO says what it did with the answer; an ask that
    lapsed closes when the CEO says it took the default it named.
    """
    from yaaf.core.models import Ask, AskStatus
    from yaaf.server import asks as ask_lib

    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal("Only the CEO speaks to the chairman.", status_code=403)
    ask = session.get(Ask, body.ask_id)
    if ask is None or ask.project_id != ctx.project.id:
        raise Correctable("No such ask.", status_code=404)
    if ask.status == AskStatus.OPEN:
        raise Refusal(
            "That question is still open — he has not answered and its window has not "
            "closed. Closing it now would be deciding on his behalf while still claiming "
            "to have asked. Act on your own authority and say so, or wait.",
            status_code=409,
        )
    if ask.status not in ask_lib.OWED_STATUSES:
        raise Refusal(f"That ask is already {ask.status}.", status_code=409)

    message = session.get(Message, body.message_id)
    boardroom = session.execute(
        select(Channel).where(Channel.project_id == ctx.project.id,
                              Channel.kind == ChannelKind.BOARDROOM)
    ).scalars().first()
    if (message is None or boardroom is None or message.channel_id != boardroom.id
            or message.sender_agent_id != ctx.agent.id):
        raise Correctable(
            "message_id must be a boardroom message you posted. The ask closes because "
            "he was told what you did about it; the message is the proof, and without "
            "it this verb would just be a way of marking his question as handled.",
            status_code=422,
        )

    was = ask.status
    ask.status = AskStatus.CLOSED
    ask.closed_at = utcnow()
    ask.closed_in_message_id = message.id
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="ask.closed",
        entity="ask", entity_id=ask.id,
        detail={"was": was, "message_id": message.id},
    ))
    return {"ask_id": ask.id, "status": ask.status,
            "note": "Closed. He knows what happened, which is the whole of the job."}


@router.get("/asks")
def ask_list(ctx: RunContext = Depends(run_auth), session: Session = Depends(db)) -> list[dict]:
    from yaaf.server import asks as ask_lib

    return ask_lib.asks_for_context(session, ctx.project.id, ctx.agent.id)


@router.get("/approvals")
def approval_list(ctx: RunContext = Depends(run_auth), session: Session = Depends(db)) -> list[dict]:
    rows = session.execute(
        select(Approval)
        .where(Approval.project_id == ctx.project.id)
        .order_by(Approval.created_at.desc())
        .limit(30)
    ).scalars()
    return [
        {
            "id": a.id, "kind": a.kind, "title": a.title, "status": a.status,
            "amount_usd": a.amount_usd, "decided_at":
                a.decided_at.isoformat() if a.decided_at else None,
            "decision_note": a.decision_note,
        }
        for a in rows
    ]


# ── data sources: the gateway, and the one way past a denied tool ──────────────
#
# Every agent call to a data source arrives here (`/agent/mcp/<source>`) and is
# checked against the tool's recorded permission before it is forwarded; the
# sandbox holds neither the source's address nor its token. A denied tool fails,
# every time, whoever asks and whatever they hold. The one way past is the
# chairman moving the switch — his tick on the Data sources page, or his yes to
# the CEO's tool_permission_request — and then it is no longer denied.
#
# There used to be a second way: a TOOL_REQUEST approval carrying a grant let
# ONE call through to a tool whose switch still said deny. It was retired,
# because a switch that says deny while a call goes through is not a switch.


def _project_data_source(project, name: str) -> dict | None:
    for source in (project.integrations or {}).get("mcp_servers", []):
        if source.get("name") == name:
            return source
    return None


def _source_tool(session: Session, ctx: RunContext, entry: dict, tool: str):
    """The recorded tool, discovering the source's list first when it is not
    there yet. A name the server does not offer is refused by name."""
    rows = {r.name: r for r in datasource_tools.catalog(session, ctx.project.id, entry["name"])}
    if tool not in rows:
        # Committed first, so this request holds no write lock while discovery
        # (and an OAuth renewal in a transaction of its own) talks to the source.
        session.commit()
        try:
            listed = datasource_tools.discover(session, ctx.project, entry)
        except datasource_tools.UpstreamError as exc:
            # Not a Refusal: nothing was decided against the agent, and an
            # outage must not spend its refusal budget.
            raise HTTPException(
                status_code=503,
                detail=f"Could not list what {entry['name']} offers ({exc}), so {tool!r} "
                       "cannot be checked. Try again later.") from exc
        rows = {r.name: r for r in listed}
    row = rows.get(tool)
    if row is None or row.gone_at is not None:
        offered = ", ".join(sorted(n for n, r in rows.items() if r.gone_at is None))
        raise Correctable(f"{entry['name']} offers no tool named {tool!r}"
                      f"{f'. It offers: {offered}' if offered else ''}.", status_code=404)
    return row


# The gateway speaks just enough MCP for a harness to mount a source through
# it: initialize, tools/list, tools/call, ping. JSON responses only, no session
# — every call is checked on its own, so there is nothing a session could hold.

def _rpc(id_, result: dict | None = None, error: dict | None = None) -> dict:
    out: dict = {"jsonrpc": "2.0", "id": id_}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result if result is not None else {}
    return out


def _tool_result(text: str, refused: int | None = None) -> dict:
    out: dict = {"content": [{"type": "text", "text": text}], "isError": True}
    if refused is not None:
        # Marked, so a client can tell "the platform refused this" from "the
        # source answered with an error" — data_fetch reports the first as the
        # refusal it is, with its status, rather than as a vendor failure.
        out["_meta"] = {"yaaf/refused": True, "yaaf/status": refused}
    return out


def _listed(row, marked: bool) -> dict:
    tool = {"name": row.name, "description": row.description or "",
            "inputSchema": row.input_schema or {"type": "object", "properties": {}}}
    if row.title:
        tool["title"] = row.title
    if row.annotations:
        tool["annotations"] = row.annotations
    if marked:
        tool["_meta"] = {"yaaf/permission": row.permission, "yaaf/kind": row.kind,
                         "yaaf/why": row.kind_reason}
    return tool


@router.get("/mcp/{source}")
@router.delete("/mcp/{source}")
def data_source_gateway_stream(source: str) -> JSONResponse:
    """No server-initiated stream and no session to end: every call is its own."""
    return JSONResponse(status_code=405, content={"error": "POST JSON-RPC to this address"},
                        headers={"Allow": "POST"})


@router.post("/mcp/{source}")
async def data_source_gateway(
    source: str, request: Request, ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> Response:
    """One data source, as an MCP server, for one run — with every call checked
    against the tool's permission before it is forwarded to the real server.

    Async so the request body can be read. A forwarded call can take minutes,
    so nothing the request opened is held across it: the authentication's own
    session is committed and released first (on Postgres an open transaction
    is a pooled connection, idle-in-transaction, for as long as the vendor
    takes), and the work runs on threads of the gateway's own limiter, so a
    burst of slow pulls queues behind each other instead of taking the threads
    every other route runs on."""
    try:
        message = await request.json()
    except ValueError:
        return JSONResponse(_rpc(None, error={"code": -32700, "message": "parse error"}))
    if not isinstance(message, dict):
        return JSONResponse(_rpc(None, error={"code": -32600,
                                              "message": "send one JSON-RPC message"}))
    if "id" not in message:
        return Response(status_code=202)  # a notification: nothing to answer
    listing_all = (request.headers.get(datasource_tools.LISTING_HEADER) or "") == "all"
    run_id, agent_id, project_id = ctx.run.id, ctx.agent.id, ctx.project.id
    # On a thread: a commit can wait on a row lock, and a wait on the event
    # loop stops every request on the server (see webhooks._raw_body).
    await anyio.to_thread.run_sync(session.commit)
    session.close()
    answer = await anyio.to_thread.run_sync(
        _gateway_answer, run_id, agent_id, project_id, source, message,
        listing_all, request.method, request.url.path, limiter=_gateway_limiter())
    return JSONResponse(answer)


_GATEWAY_LIMITERS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _gateway_limiter() -> anyio.CapacityLimiter:
    """One per event loop, made inside the loop that will wait on it: a limiter
    waits on that loop's primitives, and a server process may run more than one
    (the test client does)."""
    loop = asyncio.get_running_loop()
    limiter = _GATEWAY_LIMITERS.get(loop)
    if limiter is None:
        limiter = _GATEWAY_LIMITERS[loop] = anyio.CapacityLimiter(
            datasource_tools.GATEWAY_CONCURRENCY)
    return limiter


def _gateway_answer(run_id: str, agent_id: str, project_id: str, source: str, message: dict,
                    listing_all: bool, method: str, path: str) -> dict:
    from yaaf.core.db import db_session
    from yaaf.core.models import Agent
    from yaaf.server.app import count_refusal, refusal_text

    id_ = message.get("id")
    rpc_method = message.get("method")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    try:
        with db_session() as session:
            acting.bind(acting.agent(agent_id))
            project = session.get(Project, project_id)
            agent = session.get(Agent, agent_id)
            entry = datasource_tools.granted_entry(session, project, agent, source)
            if rpc_method == "initialize":
                return _rpc(id_, {
                    "protocolVersion": params.get("protocolVersion")
                    or datasource_tools.GATEWAY_PROTOCOL,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": f"yaaf:{source}", "version": "1.0"},
                    "instructions": (
                        f"The {source} data source, reached through yaaf. Only the tools "
                        "the chairman allows are listed and only those are forwarded; a "
                        "denied tool is refused before anything reaches the source."),
                })
            if rpc_method == "ping":
                return _rpc(id_, {})
            if rpc_method == "tools/list":
                fresh = datasource_tools.catalog_fresh(session, project.id, source)
                try:
                    rows = datasource_tools.ensure_catalog(session, project, entry,
                                                           refresh=not fresh)
                except datasource_tools.UpstreamError as exc:
                    return _rpc(id_, error={"code": -32603,
                                            "message": f"{source} could not be listed: {exc}"})
                live = [r for r in rows if r.gone_at is None]
                if not listing_all:
                    live = [r for r in live if r.permission == ToolPermission.ALLOW]
                return _rpc(id_, {"tools": [_listed(r, listing_all) for r in live]})
            if rpc_method == "tools/call":
                tool = str(params.get("name") or "")
                if tool.startswith(f"mcp__{source}__"):
                    tool = tool[len(f"mcp__{source}__"):]
                arguments = params.get("arguments") if isinstance(params.get("arguments"),
                                                                  dict) else {}
                decision = datasource_tools.decide(session, project, agent, source, tool)
                if decision.row.kind != "read":
                    held = waits_for_his_word(session, session.get(Run, run_id))
                    if held is not None:
                        raise Refusal(intent.refusal(held, f"{source}.{tool}"),
                                      status_code=409)
                try:
                    result = datasource_tools.forward(session, project, agent, decision,
                                                      arguments, run_id)
                except datasource_tools.UpstreamError as exc:
                    return _rpc(id_, _tool_result(
                        f"{source}.{tool} was allowed, but the call did not complete: {exc}"))
                return _rpc(id_, result)
            return _rpc(id_, error={"code": -32601,
                                    "message": f"{rpc_method!r} is not offered here"})
    except Refusal as exc:
        if rpc_method == "tools/call":
            # A call the model chose to make: it costs what every refusal costs.
            # Answered as the tool's result, not a broken connection — a harness
            # that reads an HTTP error as "server gone" would drop every tool.
            remaining = count_refusal(run_id, exc, method, path)
            return _rpc(id_, _tool_result(refusal_text(exc, remaining), exc.status_code))
        # The harness's own traffic — connecting, listing — for a source this
        # role no longer has (taken away mid-run). Nobody chose to retry it, so
        # it is answered as an error and never counted against the run.
        return _rpc(id_, error={"code": -32001, "message": exc.message})
    except datasource_tools.UpstreamError as exc:
        # The source's list could not be read to decide on a tool the platform
        # had not seen. Nothing was forwarded; it is not the agent's fault.
        if rpc_method == "tools/call":
            return _rpc(id_, _tool_result(f"{source} could not be reached, so nothing was "
                                          f"sent: {exc}"))
        return _rpc(id_, error={"code": -32603, "message": f"{source} could not be reached: {exc}"})


class ToolPermissionRequest(BaseModel):
    source: str = Field(min_length=1, max_length=64)
    tool: str = Field(min_length=1, max_length=128)
    permission: str = Field(pattern="^(allow|deny)$")
    # What the tool would be used for, or why it should be shut — the case.
    why: str = Field(min_length=20, max_length=4000)
    # What happens if he says no, for the reason every approval carries it.
    if_declined: str = Field(min_length=10, max_length=2000)


@router.post("/data_sources/tool_permission")
def tool_permission_request(
    body: ToolPermissionRequest, ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    """Ask the chairman to allow (or deny) one data source tool.

    It does not move the tool. Nothing an agent sends moves a tool: the
    permission is written by his tick on the Data sources page and by his yes
    to this request, and by nothing else. Until he answers, the tool is exactly
    as it was; unanswered, the request expires to no.
    """
    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal(
            "Only the CEO asks the chairman to change what a data source may be called "
            "with. If your work needs a denied tool, say so to the CEO.", status_code=403)
    entry = _project_data_source(ctx.project, body.source)
    if entry is None:
        raise Correctable(
            f"{body.source!r} is not one of this project's data sources.", status_code=404)
    row = _source_tool(session, ctx, entry, body.tool)
    if row.permission == body.permission:
        raise Refusal(
            f"{body.source}.{body.tool} is already {row.permission.upper()}. There is "
            "nothing to ask for.", status_code=409)
    waiting = session.execute(
        select(Approval).where(Approval.project_id == ctx.project.id,
                               Approval.kind == ApprovalKind.TOOL_PERMISSION,
                               Approval.status == ApprovalStatus.PENDING)).scalars()
    for other in waiting:
        ask = other.tool_permission or {}
        if ask.get("source") == body.source and ask.get("tool") == body.tool:
            raise Refusal(
                f"You already asked about {body.source}.{body.tool} ({other.id}); it is on "
                "his desk. Asking again does not move it faster.", status_code=409)

    cons = effective(session, ctx.project.id)
    verb = "Allow" if body.permission == ToolPermission.ALLOW else "Deny"
    what = (row.description or "").strip().splitlines()[0][:300] if row.description else ""
    detail = [
        f"{verb} {body.source}.{body.tool} for every agent given {body.source}.",
        f"What it does: {what or '(the server gives no description)'}",
        f"The platform reads it as a {row.kind} tool: {row.kind_reason}.",
        f"Why: {body.why.strip()}",
    ]
    if body.permission == ToolPermission.ALLOW and row.kind != "read":
        detail.append("Allowing it lets any agent given this source call it, with any "
                      "arguments, until you deny it again.")
    detail.append(f"What happens without it: {body.if_declined.strip()}")
    approval = _file_approval(
        session, ctx, ApprovalKind.TOOL_PERMISSION,
        f"{verb} {body.source}.{body.tool}", "\n".join(detail))
    # Structured, so approving it is what moves the tool.
    approval.tool_permission = {"source": body.source, "tool": body.tool,
                                "from": row.permission, "to": body.permission,
                                "kind": row.kind}
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="tool_permission.request",
        entity="approval", entity_id=approval.id,
        detail={"source": body.source, "tool": body.tool, "from": row.permission,
                "to": body.permission}))
    session.flush()
    chairman_notify(
        session, ctx.project, f"Your CEO asks: {verb.lower()} {body.source}.{body.tool}?",
        "\n".join(detail) + "\n\n" + inbox_line(approval.id),
        kind="approval_requested", data={"approval": approval_row(approval)},
        attention=Attention.ASK, waits_on=("approval", approval.id))
    return {
        "approval_id": approval.id,
        "source": body.source, "tool": body.tool,
        "permission": row.permission, "asked_for": body.permission,
        "note": (
            f"Filed. {body.source}.{body.tool} is still {row.permission.upper()} and stays "
            "that way until the chairman decides — you cannot change it, and neither can "
            "anything he says in conversation. His yes moves it for every agent given the "
            f"source; unanswered within {cons.approval_timeout_days} days it expires to no. "
            "Plan around it as it is."),
    }


@router.post("/data_writes")
def data_write_request(ctx: RunContext = Depends(run_auth)) -> dict:
    """Retired: the one-call approval past a denied tool. Kept as a refusal
    rather than removed, because agents remember verbs across runs (memory,
    notes, a CEO's habits) and a 404 teaches nothing about what replaced it."""
    raise Refusal(
        "One-call approvals past a denied tool are retired: a denied data source tool "
        "fails, every time, and nothing — an approval included — gets a call through it. "
        "The only way past is the chairman allowing the tool."
        + (" Ask him with tool_permission_request." if ctx.agent.kind == AgentKind.CEO
           else " If your work needs it, tell your CEO, who can ask him."),
        status_code=403)


class SpendIn(BaseModel):
    usd: float = Field(gt=0)
    note: str = Field(min_length=5)
    approval_id: str | None = None


@router.post("/ledger/spend")
def book_spend(
    body: SpendIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Book a real-world spend made with raw tooling. The approval lines are
    the same as the purchase actuator's — they were yours to clear BEFORE
    paying — but the monthly wall is not enforced here: this money already
    moved, and refusing the record would un-report real spending, which is
    worse than any overshoot. An overshoot is booked AND disclosed loudly."""
    cons = effective(session, ctx.project.id)
    approval = session.get(Approval, body.approval_id) if body.approval_id else None
    committed = policy.check_external_spend(session, ctx.project, cons, body.usd,
                                            approval, enforce_wall=False)
    row = LedgerEntry(
        id=ids.new_id(ids.LEDGER),
        project_id=ctx.project.id,
        kind=LedgerKind.EXTERNAL_SPEND,
        usd=body.usd,
        run_id=ctx.run.id,
        note=body.note,
    )
    session.add(row)
    cap = cons.external_monthly_usd_cap
    if cap > 0 and committed + body.usd > cap:
        session.add(AuditLog(
            id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
            actor=f"agent:{ctx.agent.id}", action="spend.over_envelope",
            entity="ledger", entity_id=row.id,
            detail={"usd": body.usd, "committed_after": committed + body.usd,
                    "cap": cap, "note": body.note[:300]},
        ))
        chairman_notify(
            session, ctx.project, "Real-world spend crossed the envelope",
            f"${body.usd:,.2f} was spent with raw tooling and booked, putting the "
            f"month at ${committed + body.usd:,.2f} of the ${cap:,.0f} envelope. "
            "Booked rather than refused — the money had already moved, and an "
            "unrecorded spend is worse than an overshot one. Further purchases are "
            "walled; the spend itself is on the ledger and the audit."
            + project_link(ctx.project.id, "spend", "See the spend"),
            attention=Attention.ALARM,
        )
        return {"id": row.id,
                "warning": (f"Booked, and the month is now over the "
                            f"${cap:,.0f} envelope. The chairman has been told. "
                            "Clear purchases with purchase_begin BEFORE paying — "
                            "that is where the wall can still save you.")}
    return {"id": row.id}


# ── needs and credential delegation ─────────────────────────────────────────────
#
# Credentials are capabilities (CEO Charter, stage D). A capability the
# project LACKS becomes a need: a structured ask that lands where the chairman
# actually is — the boardroom (which the Slack bridge mirrors when connected)
# plus his out-of-band notification — and is fulfilled in one motion on his
# side (value stored, roles scoped, need approved). A capability the project
# HAS is delegated by whoever holds capability_authority: the chairman's
# tickbox by default, the CEO's own verb when the dial grants it.


def _boardroom_system_line(session: Session, project_id: str, body: str) -> Message | None:
    """A platform-authored boardroom line. The body lives in `notify` now — the
    janitor needs the same channel to say a delivery is waiting on the chairman."""
    from yaaf.server.notify import boardroom_line

    return boardroom_line(session, project_id, body)


def _announced(message: Message | None) -> str | None:
    return message.id if message is not None else None


class AccountIn(BaseModel):
    service: str = Field(min_length=2, max_length=200)
    username: str = Field(min_length=1, max_length=200)
    owner: str = Field(default="project", pattern="^(project|chairman)$")
    credential_name: str | None = Field(default=None, max_length=120)
    url: str | None = Field(default=None, max_length=500)
    requirement_id: str | None = None
    note: str | None = Field(default=None, max_length=4000)


@router.post("/accounts")
def account_record(
    body: AccountIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Record an identity the project created in the world. Record-only, and
    REQUIRED discipline rather than machinery: an account nobody wrote down is
    an orphan the owner discovers on a bill. Store the credential as a secret
    (or file it in your assist/need) and link its NAME here — the registry
    links, it never holds."""
    existing = session.execute(
        select(Account).where(Account.project_id == ctx.project.id,
                              Account.service == body.service.strip(),
                              Account.username == body.username.strip())
    ).scalar_one_or_none()
    if existing is not None:
        return {"account_id": existing.id, "duplicate": True,
                "note": "Already on the registry."}
    row = Account(
        id=ids.new_id(ids.ACCOUNT),
        project_id=ctx.project.id,
        service=body.service.strip(),
        username=body.username.strip(),
        owner=body.owner,
        credential_name=body.credential_name,
        url=body.url,
        requirement_id=body.requirement_id,
        note=body.note,
        created_by_agent_id=ctx.agent.id,
    )
    session.add(row)
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="account.record",
        entity="account", entity_id=row.id,
        detail={"service": row.service, "username": row.username,
                "owner": row.owner},
    ))
    return {"account_id": row.id, "duplicate": False,
            "note": "On the registry. The chairman sees everything the project "
                    "answers to, which is what makes winding down a reading "
                    "instead of an archaeology."}


@router.get("/accounts")
def accounts_list(
    ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> list[dict]:
    rows = session.execute(
        select(Account).where(Account.project_id == ctx.project.id)
        .order_by(Account.created_at)
    ).scalars()
    return [{"service": a.service, "username": a.username, "owner": a.owner,
             "credential_name": a.credential_name, "url": a.url,
             "note": a.note} for a in rows]


class AssistIn(BaseModel):
    what: str = Field(min_length=10, max_length=2000)
    # Where the human picks up: a URL, "the SMS sent to your phone", a form.
    where: str | None = Field(default=None, max_length=500)
    # The change this asks his yes on, when it is one only he can pass (a CI
    # file, a protected path). His yes on the assist is then his yes on it.
    change_number: int | None = Field(default=None, ge=1)
    # The flag this asks him to answer, when only his answer closes it (a
    # merge freeze). His yes on the assist is then his answer to it.
    flag_id: str | None = Field(default=None, max_length=40)


#: "change #1", "pull request 1", "PR #12": how an assist names a change.
_NAMES_A_CHANGE = re.compile(r"\b(?:change|pull request|PR)\s*(?:number\s*)?#?\s*(\d+)\b",
                             re.IGNORECASE)


#: How an assist talks about a merge freeze.
_NAMES_THE_FREEZE = re.compile(r"freez|main moved|moved main|bypass|without the platform",
                               re.IGNORECASE)


def _flag_for_his_yes(session: Session, ctx: RunContext, body: AssistIn) -> dict | None:
    """The flag an assist asks him to answer, or a refusal when it asks about
    the merge freeze without carrying the flag that holds it."""
    from yaaf.core.models import Flag, FlagStatus
    from yaaf.server import changes
    from yaaf.server import flags as flag_lib

    if body.flag_id is None:
        frozen = changes.merges_frozen(session, ctx.project)
        if frozen is not None and _NAMES_THE_FREEZE.search(f"{body.what} {body.where or ''}"):
            raise Correctable(
                "Not filed: merging is frozen by a flag only his answer closes, and an "
                f"assist's yes does not reach it on its own. File it again with flag_id: "
                f"{frozen.id}, and his yes on this answers it. There is no other button.",
                status_code=409)
        return None
    flag = session.get(Flag, body.flag_id)
    if flag is None or flag.project_id != ctx.project.id:
        raise Correctable("Unknown flag.", status_code=404)
    if flag.status != FlagStatus.RAISED or flag.kind not in flag_lib.ACK_CLOSES:
        raise Refusal(f"His answer does not close this {flag.kind} flag ({flag.status}), so "
                      "there is no yes to ask him for.", status_code=409)
    return {"flag_id": flag.id, "kind": flag.kind}


def _change_for_his_yes(session: Session, ctx: RunContext, body: AssistIn) -> dict | None:
    """The change an assist asks his yes on, bound to its commit — or a refusal
    when the assist names one waiting on him without saying it is for it."""
    from yaaf.server import changes

    if body.change_number is None:
        text = f"{body.what} {body.where or ''}"
        for number in dict.fromkeys(int(n) for n in _NAMES_A_CHANGE.findall(text)):
            change = changes.by_number(session, ctx.project, number)
            if change is not None and change.status in changes.LIVE \
                    and changes.waits_on_chairman(change):
                raise Correctable(
                    f"Not filed: change #{number} waits on the chairman's own yes, and an "
                    "assist's yes does not reach it on its own. File it again with "
                    f"change_number: {number}, and his yes on this approves that change on "
                    "its current commit.", status_code=409)
        return None
    change = changes.by_number(session, ctx.project, body.change_number)
    if change is None:
        raise Correctable(f"Unknown change #{body.change_number}.", status_code=404)
    waiting = changes.waits_on_chairman(change)
    if change.status not in changes.LIVE or not change.head_sha or not waiting:
        raise Refusal(f"Change #{change.number} waits on nothing only the chairman can "
                      "give, so there is no yes to ask him for.", status_code=409)
    return {"change_id": change.id, "number": change.number, "sha": change.head_sha,
            "waits_on": waiting}


@router.post("/assists")
def assist_request(
    body: AssistIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """The human-assist protocol: a step only a human can do.

    A captcha, a 2FA code, a KYC form, a signature — the platform never tries
    to defeat a security challenge at any autonomy level; it hands it over.
    ANY agent may file one (a worker mid-signup should not relay a captcha
    through the CEO), and it rides the approval machinery: it nags, it
    expires default-deny, and the chairman's answer — the code, the 'done',
    the 'no' — arrives in the decision note, which wakes you. Save your
    session state to the workspace BEFORE ending the run (playwright
    storage_state, cookies, the URL you were on): the workspace persists, so
    the next run resumes where this one stopped."""
    change = _change_for_his_yes(session, ctx, body)
    flag = _flag_for_his_yes(session, ctx, body)
    approval = _file_approval(
        session, ctx, "assist", f"Assist: {body.what[:120]}",
        body.what + (f"\nWhere: {body.where}" if body.where else ""))
    approval.change = change
    approval.flag = flag
    approval.announced_in_message_id = _announced(_boardroom_system_line(
        session, ctx.project.id,
        f"🤝 ASSIST NEEDED ({ctx.agent.name}): {body.what[:400]}"
        + (f"\nWhere: {body.where}" if body.where else "")
        + "\nAnswer it in your Inbox — your note travels back verbatim "
          "(a code, a 'done', a 'no') and wakes the agent."))
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="assist.request",
        entity="approval", entity_id=approval.id,
        detail={"what": body.what[:300], "where": body.where},
    ))
    session.flush()
    chairman_notify(
        session, ctx.project, f"Human needed: {body.what[:120]}",
        approval.body + "\n\nAnswer it in your Inbox — your note travels "
        "back verbatim and wakes the agent. This is the one step autonomy never "
        "takes from you: the platform hands over security challenges, it never "
        "defeats them." + _inbox_link(approval.id),
        kind="approval_requested", data={"approval": approval_row(approval)},
        attention=Attention.ASK,
        waits_on=("approval", approval.id),
    )
    notify(session, WAKE_CHANNEL, ctx.project.id)
    return {
        "assist_id": approval.id,
        "expires_at": approval.expires_at.isoformat(),
        "note": ("Filed and sent to the chairman where he reads. Save your session "
                 "state to the workspace now (cookies, storage state, the URL), "
                 "record what you were doing, and end the run — his answer wakes "
                 "you, and the workspace persists."),
    }


class NeedIn(BaseModel):
    title: str = Field(min_length=4, max_length=200)
    why: str = Field(min_length=10, max_length=4000)
    est_usd_per_month: float | None = Field(default=None, ge=0)
    suggested_secret_name: str | None = Field(default=None, max_length=120)
    roles: list[str] = Field(default_factory=list)


#: Dials a project may put a case for more of. Deliberately only the ones that
#: govern HOW MUCH WORK IT MAY DO — throughput, queue depth, the month's money.
#:
#: The mirror of `directive_file`, which is restricted to rules that *limit what
#: the CEO asks of the chairman*, on the stated grounds that "an agent filing
#: its own constitution is how a project votes itself a bigger budget". That
#: reasoning is right and it left a hole: it made asking impossible as well as
#: taking. This list is the asking half, and nothing on it changes by filing —
#: every one still needs the chairman's signature.
#:
#: Not here, on purpose: everything in Autonomy (who decides what is not
#: capacity), the quality bar, verdict policy and the audit rates. A project
#: arguing for a lower bar on itself is not a capacity request.
REQUESTABLE_CAPACITY = {
    "runs_per_project_per_day",
    "runs_per_project_per_hour",
    "inbox_runs_per_project_per_day",
    "max_concurrent_runs",
    "reserved_governance_runs",
    "queue_ceiling",
    "subtask_ceiling",
    "monthly_usd_cap",
    "monthly_token_cap",
}

#: The one requestable dial that is not this project's to spend. Asking for it
#: has to say so out loud, because the chairman granting it is taking headroom
#: from every other project on the box.
SHARED_CAPACITY = {"max_concurrent_runs"}


class CapacityIn(BaseModel):
    rule: str
    to: float
    # The arithmetic, and it is required. A capacity request without it is a
    # wish, and the difference between this verb and complaining in the
    # boardroom is that this one carries the numbers to decide on.
    buys: str = Field(min_length=20, max_length=2000)
    costs: str = Field(min_length=10, max_length=2000)
    without: str = Field(min_length=20, max_length=2000)


@router.post("/capacity")
def capacity_request(
    body: CapacityIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Put a case to the chairman for more of a capacity dial.

    Every "raise it" instruction in the platform used to point at a verb that
    could only describe the problem. The CEO on the desk that prompted this had
    the diagnosis exactly right — "the platform also rations runs... that's what
    actually paces us now" — and then: "if we ever want genuinely more runs in a
    day, that's a separate dial and I'd come to you with what it buys before
    asking." There was no route by which it could come.

    It does not change the dial. It rides the same desk, clock and default-deny
    as every other approval, and it does not block: the project keeps working at
    the cap it has while he decides, which is the whole reason this is not an
    `owner_decision`.
    """

    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal(
            "Only the CEO argues for the project's capacity. If you are short of "
            "room, say so to the CEO — a suggestion survives your run.",
            status_code=403,
        )
    if body.rule not in REQUESTABLE_CAPACITY:
        raise Correctable(
            f"{body.rule!r} is not a capacity dial. You may put a case for "
            f"{', '.join(sorted(REQUESTABLE_CAPACITY))} — the rules that govern how "
            "much work this project may do. Rules about who decides, what the bar is, "
            "or how often you are audited are the chairman's judgement about the "
            "project, not its throughput, and arguing for a lower bar on yourself is "
            "not a capacity request.",
            status_code=422,
        )
    cons = effective(session, ctx.project.id)
    current = getattr(cons, body.rule)
    if body.to <= current:
        raise Refusal(
            f"{body.rule} is already {current} and you asked for {body.to}. This verb is "
            "for arguing you need MORE room. To hold yourself to less, file it as a "
            "directive — that one you may set yourself.",
            status_code=422,
        )

    shared = body.rule in SHARED_CAPACITY
    # The settings page's own label for the dial, so the request names it the
    # way the screen he changes it on does — not by its field name.
    dial = ConstitutionDoc.model_fields[body.rule].title or body.rule
    detail = [
        f"Raise “{dial}” from {current:g} to {body.to:g}.",
        f"What it buys: {body.buys}",
        f"What it costs: {body.costs}",
    ]
    if shared:
        detail.append(
            "NOTE: this dial protects the provider rate limit every project on this "
            "box shares. Granting it takes headroom from the others, which is not "
            "true of the rest of this list."
        )
    # Last, as on every approval: the Decisions screen reads the final line as
    # what happens if he says no.
    detail.append(f"What happens without it: {body.without}")
    approval = _file_approval(
        session, ctx, ApprovalKind.CAPACITY,
        f"More room: {dial}, {current:g} → {body.to:g}", "\n".join(detail))
    # Structured, so approving it is what raises the dial.
    approval.capacity = {"rule": body.rule, "from": current, "to": body.to, "shared": shared}
    _boardroom_system_line(
        session, ctx.project.id,
        f"📈 MORE ROOM: your CEO asks to raise “{dial}” from {current:g} to {body.to:g}"
        f"{' (shared with your other projects)' if shared else ''} — {body.buys[:400]}\n"
        f"Decide it in your Inbox. Unanswered, it expires to no in "
        f"{cons.approval_timeout_days} days and the cap stays where it is.")
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="capacity.request",
        entity="approval", entity_id=approval.id,
        detail={"rule": body.rule, "from": current, "to": body.to, "shared": shared},
    ))
    session.flush()
    chairman_notify(
        session, ctx.project, f"Your CEO asks for more room: {dial}",
        "\n".join(detail) + "\n\n" + inbox_line(approval.id),
        kind="approval_requested",
        data={"approval": approval_row(approval)},
        attention=Attention.ASK,
        waits_on=("approval", approval.id),
    )
    return {
        "approval_id": approval.id,
        "rule": body.rule,
        "from": current,
        "to": body.to,
        "note": (
            "Filed, with the arithmetic. You are not blocked and the cap has not "
            "moved: keep working at the number you have. His yes raises it — you are "
            "told the number in force — and if he says nothing it expires to no, which "
            "is the same as today. Plan for today's cap and treat a yes as upside."
        ),
    }


class BriefIn(BaseModel):
    goal: str = Field(min_length=10, max_length=6000)
    standing_orders: list[str] = Field(default_factory=list)
    retired: list[str] = Field(default_factory=list)
    # What he said that this brief captures, in his words with the dates. It is
    # the half he checks you against: a brief that cannot quote him is the CEO's
    # idea of the project, not his.
    what_changed: str = Field(min_length=20, max_length=3000)


@router.post("/brief")
def brief_propose(
    body: BriefIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Write the chairman's current direction back to him, for him to confirm.

    The one way a change of mind outlives the conversation it was said in. A
    memory, a workspace file or a handoff note is read only by an agent that
    thinks to look; the brief is read by every agent, first, on every run — and
    confirming it replaces the old one rather than sitting beside it.
    """
    from yaaf.server import brief as briefs

    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal(
            "Only the CEO writes the brief back to the chairman. If his direction and "
            "your work disagree, tell the CEO — a suggestion survives your run.",
            status_code=403,
        )
    # The brief changes on what he decided. A question from him is the start of
    # a conversation, and a second draft with nothing new from him is the CEO's
    # mind changing — `discussion` has the morning that taught both.
    from yaaf.server import discussion

    for why in (discussion.brief_open_question(session, ctx.project.id),
                discussion.brief_already_drafted(session, ctx.project.id)):
        if why:
            raise Refusal(why, status_code=409)
    try:
        proposed = briefs.normalise(body.goal, body.standing_orders, body.retired)
    except briefs.BriefError as exc:
        raise Correctable(str(exc), status_code=422) from exc
    if not briefs.is_change(ctx.project, proposed):
        raise Refusal("That is the brief already in force, word for word. Nothing to "
                      "confirm.", status_code=409)
    # One draft at a time. He confirms the newest; an older one left beside it
    # is a second, staler version of his mind on his desk.
    for old in session.execute(
        select(Approval).where(Approval.project_id == ctx.project.id,
                               Approval.kind == ApprovalKind.BRIEF,
                               Approval.status == ApprovalStatus.PENDING)
    ).scalars():
        old.status = ApprovalStatus.DENIED
        old.decided_at = utcnow()
        old.decision_note = "Replaced by a newer draft of the brief."
    proposed["what_changed"] = body.what_changed.strip()
    was = briefs.current(ctx.project)
    since = ("the goal the project was founded with" if not was["standing_orders"]
             and ctx.project.brief_confirmed_at is None else
             "the brief you confirmed"
             + (f" on {ctx.project.brief_confirmed_at:%-d %B}"
                if ctx.project.brief_confirmed_at else ""))
    lines = [f"What you told me: {proposed['what_changed']}", "",
             f"What changes against {since}:", *briefs.changes_text(was, proposed), "",
             "The whole brief, as it would stand:", "",
             f"The goal: {proposed['goal']}", "", "Standing orders:"]
    lines += [f"- {o}" for o in proposed["standing_orders"]] or ["- (none)"]
    if proposed["retired"]:
        lines += ["", "No longer applies:"] + [f"- {o}" for o in proposed["retired"]]
    lines += ["", "What happens without it: the brief stays as it is — "
              + ("the goal the project was founded with." if not was["standing_orders"]
                 and ctx.project.brief_confirmed_at is None else "the last one you confirmed.")]
    approval = _file_approval(session, ctx, ApprovalKind.BRIEF,
                              "Confirm the brief: goal and standing orders", "\n".join(lines))
    approval.brief = proposed
    session.flush()
    # The post leads with what moved, not the whole brief again: he asked for
    # one thing to change and should not have to re-read ten to find it. The
    # full text is on the card the link opens.
    _boardroom_system_line(
        session, ctx.project.id,
        "📋 **Confirm the brief.** Your CEO wrote your current direction back to you. "
        "Nothing changes until you confirm it; then every agent works from it, and the "
        "old version is gone from their instructions.\n\n"
        + briefs.changes_markdown(was, proposed, since=since)
        + f"\n\n[Review the whole brief, edit and confirm]"
          f"(#/projects/{ctx.project.id}/activity/decisions)")
    chairman_notify(
        session, ctx.project, "Your CEO asks you to confirm the brief",
        "\n".join([*lines, "", inbox_line(approval.id)]), kind="approval_requested",
        data={"approval": approval_row(approval)}, attention=Attention.ASK,
        waits_on=("approval", approval.id),
    )
    return {
        "approval_id": approval.id,
        "note": ("Filed and posted to the boardroom. Nothing has changed yet: until he "
                 "confirms, the brief at the top of your prompt is still the one in "
                 "force. When he confirms you are told, and every agent reads the new "
                 "one from its next run."),
    }


class HeadsUpIn(BaseModel):
    title: str = Field(min_length=4, max_length=300)
    body: str = Field(min_length=10, max_length=4000)
    # The standing order that says to tell him, quoted from the brief.
    standing_order: str = Field(min_length=4, max_length=400)


@router.post("/heads_up")
def heads_up_send(
    body: HeadsUpIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Tell the chairman something he asked to be told, for him to note.

    Not a decision: no Approve, no Deny, no clock. Refused unless it answers a
    standing order in the brief — without one it is information, and that goes
    in the deliverable or the daily brief, not on his desk.
    """
    from yaaf.server import heads_up as heads

    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal(
            "Only the CEO puts things in front of the chairman. If he should hear "
            "this, tell the CEO — a suggestion survives your run.", status_code=403)
    policy.check_plain_parts({"title": body.title, "body": body.body})
    try:
        row = heads.file(session, ctx.project, ctx.agent.id, body.title, body.body,
                         body.standing_order)
    except heads.HeadsUpError as exc:
        raise Refusal(str(exc), status_code=422) from exc
    session.flush()
    _boardroom_system_line(
        session, ctx.project.id,
        f"🔔 **{row.title}**\n{row.body[:1500]}"
        + ("…" if len(row.body) > 1500 else "")
        + f"\n\n_You asked for this: “{row.standing_order}”._ "
        "[Mark it noted](#/inbox)")
    chairman_notify(
        session, ctx.project, f"Heads-up: {row.title}",
        f"{row.body}\n\nYou asked for this: {row.standing_order}"
        + (f"\n\nMark it noted: {url}" if (url := inbox_url(f"hu-{row.id}", tab="ack")) else ""),
        kind="heads_up", data={"heads_up": heads.row(row)}, attention=Attention.ASK,
        waits_on=("heads_up", row.id),
    )
    return {
        "heads_up_id": row.id,
        "standing_order": row.standing_order,
        "note": ("On his desk to note, and posted to the boardroom. Nothing waits on it "
                 "and it does not expire. If he writes a note when he marks it, you will "
                 "be asked to answer it."),
    }


class NoteAnswerIn(BaseModel):
    reply: str = Field(min_length=2, max_length=600)
    # True: it applies beyond the one item it was written on. Then it belongs
    # in the brief, and that is checked.
    standing: bool


class CredentialReportIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    worked: bool
    detail: str = Field(default="", max_length=600)


@router.post("/credentials/report")
def credential_report(
    body: CredentialReportIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db),
) -> dict:
    """An agent says a promised credential worked, or was refused, when it used
    it. Its word, recorded as its word: yaaf cannot see the call itself. A
    refusal turns the credential red on the chairman's screens at once."""
    from yaaf.server import credential_needs

    need = credential_needs.report_use(session, ctx.project, ctx.agent, body.name,
                                       body.worked, body.detail)
    if need is None:
        return {"recorded": False,
                "note": f"No credential the chairman promised is called {body.name!r}; nothing "
                        "was recorded. Use the variable name you were given or the service's name."}
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id, actor=f"agent:{ctx.agent.id}",
        action="credential_need.report", entity="credential_need", entity_id=need.id,
        detail={"worked": body.worked, "detail": body.detail[:200]}))
    return {"recorded": True,
            "note": (f"Recorded: {need.label} worked." if body.worked else
                     f"Recorded: {need.label} was refused. The chairman sees it as needing "
                     "attention; carry on with work that does not need it.")}


@router.post("/notes/{note_id}/answer")
def note_answer(
    note_id: str, body: NoteAnswerIn, ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    """Answer a note the chairman wrote on a decision, in one line he reads under it."""
    from yaaf.server import chairman_notes

    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal("The chairman's notes are the CEO's to answer.", status_code=403)
    try:
        note, already = chairman_notes.answer(session, ctx.project.id, note_id, body.reply,
                                              body.standing, agent_id=ctx.agent.id,
                                              say_it=ctx.run.kind != RunKind.CHAT_SESSION)
    except chairman_notes.AlreadyAnswered as done:
        return {"id": done.note.id, "note": (
            f"Already answered, so nothing was changed. The reply under his note is: "
            f"“{(done.note.reply or '')[:200]}”.")}
    except chairman_notes.NoteError as exc:
        raise Refusal(str(exc), status_code=422) from exc
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id, actor=f"agent:{ctx.agent.id}",
        action="chairman_note.answer", entity="chairman_note", entity_id=note.id,
        detail={"standing": body.standing, "answered_in_boardroom": already}))
    if already:
        return {"id": note.id, "note": (
            "Closed. You had already answered him in the boardroom, so those words are "
            f"the reply under his note: “{note.reply[:200]}”. Nothing more was posted.")}
    if ctx.run.kind == RunKind.CHAT_SESSION:
        return {"id": note.id, "note": (
            "Closed. Your reply to him this turn is the answer: it goes under his note "
            "too. Do not repeat it.")}
    return {"id": note.id, "note": "Answered. Said in the boardroom, and under his note."}


@router.post("/needs")
def need_request(
    body: NeedIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """File a need: 'I need access to AWS — give me a key.'

    Rides the approval machinery (kind=tool_request: it nags, it expires
    default-deny, the chairman decides), and additionally lands as a boardroom
    line so it reaches him wherever he reads — the dashboard, Slack, any
    connected messenger. Fulfilling it stores the credential and scopes the
    roles in one motion on his side."""
    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal("Needs go to the chairman, and only the CEO speaks to him. "
                      "Tell the CEO what you are missing — a suggestion survives.",
                      status_code=403)
    cons = effective(session, ctx.project.id)
    detail_lines = [body.why]
    if body.suggested_secret_name:
        detail_lines.append(f"Suggested credential name: {body.suggested_secret_name}")
    if body.roles:
        detail_lines.append(f"For roles: {', '.join(body.roles)}")
    if body.est_usd_per_month is not None:
        detail_lines.append(f"Estimated cost: ~${body.est_usd_per_month:,.2f}/month")
    approval = _file_approval(
        session, ctx, "tool_request", f"Need: {body.title}",
        "\n".join(detail_lines), body.est_usd_per_month)
    cost = (f" (~${body.est_usd_per_month:,.0f}/mo)"
            if body.est_usd_per_month is not None else "")
    approval.announced_in_message_id = _announced(_boardroom_system_line(
        session, ctx.project.id,
        f"📋 NEED: {body.title}{cost} — {body.why[:400]}\n"
        f"Give it in your Inbox — you paste the key or login once and "
        f"the right people get it — or decline it there. Unanswered, it expires "
        f"to no in {cons.approval_timeout_days} days."))
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="need.request",
        entity="approval", entity_id=approval.id,
        detail={"title": body.title, "roles": body.roles,
                "est_usd_per_month": body.est_usd_per_month},
    ))
    session.flush()
    chairman_notify(
        session, ctx.project, f"The project needs: {body.title}",
        "\n".join(detail_lines) + "\n\nGive it or decline it in your Inbox "
        "— you paste the key or login once and the right people get it."
        + _inbox_link(approval.id),
        kind="approval_requested", data={"approval": approval_row(approval)},
        attention=Attention.ASK,
        waits_on=("approval", approval.id),
    )
    notify(session, WAKE_CHANNEL, ctx.project.id)
    return {
        "need_id": approval.id,
        "expires_at": approval.expires_at.isoformat(),
        "note": (f"Filed and sent to the chairman where he reads. Unanswered, it "
                 f"expires to DENIED in {cons.approval_timeout_days} days — plan the "
                 "work that does not depend on it rather than waiting."),
    }


@router.get("/credentials")
def credentials_list(
    ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> list[dict]:
    """Names and scopes only, service credentials only — what the project
    holds and who may use it. Values never ride any agent surface, and the
    billing credential is not listed at all."""
    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal("The credential roster is the CEO's to read.", status_code=403)
    # A data source's address and token are not on the roster: no role holds
    # them (the platform uses them on an agent's behalf, through the gateway),
    # so listing them with role scopes would describe a grant that delivers
    # nothing — and invite the CEO to widen one.
    held_by_sources = datasource_tools.owned_secret_names(ctx.project)
    rows = [s for s in session.execute(
        select(Secret).where(Secret.project_id == ctx.project.id,
                             Secret.kind == "service").order_by(Secret.name)
    ).scalars() if s.name not in held_by_sources]
    # `file` is not decoration: a CEO answering "do we have Google access?" or
    # delegating one to a team needs to know the variable will hold a path, or
    # it will tell a worker to read a credential out of a variable that holds a
    # file name. The file's own NAME is deliberately not here — this roster
    # lists credentials the CEO may not itself hold, and a key file is often
    # named after the account it belongs to. A shape, never a value.
    return [{"name": s.name, "role_scopes": s.role_scopes or [],
             "file": bool(s.filename)} for s in rows]


class CredentialScope(BaseModel):
    add_roles: list[str] = Field(default_factory=list)
    remove_roles: list[str] = Field(default_factory=list)
    reason: str = Field(min_length=10)


@router.post("/credentials/{name}/scope")
def credential_scope(
    name: str,
    body: CredentialScope,
    ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    """Delegate a capability: re-scope an existing credential across the
    team's roles — the chairman's tickbox, exercised by the CEO where the
    dial grants it. Values never move; only who receives them at run time.
    Creating a credential is always the chairman's — he holds the values."""
    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal("Delegation, where granted at all, is granted to the CEO.",
                      status_code=403)
    cons = effective(session, ctx.project.id)
    if cons.capability_authority != "ceo":
        raise Refusal(
            "The constitution holds capability_authority = 'chairman': scoping "
            "credentials is his tickbox on this project. File a need, or ask him in "
            "the boardroom — his order executes as a directive. The dial itself is "
            "his amendment to turn, and yours to recommend.",
            status_code=403,
        )
    if not body.add_roles and not body.remove_roles:
        raise Correctable("Nothing to change.", status_code=422)
    if body.add_roles:
        # A grant to a role that does not exist grants nothing while telling
        # everyone it did — the worst kind of success. Which is equally true of
        # a role that exists in the library but is on nobody's team here.
        policy.check_roles_on_project(session, ctx.project.id, body.add_roles)
    row = session.execute(
        select(Secret).where(Secret.project_id == ctx.project.id, Secret.name == name)
    ).scalar_one_or_none()
    if row is None or row.kind != "service":
        raise Correctable(f"No service credential named {name!r} on this project.",
                      status_code=404)
    if name in datasource_tools.owned_secret_names(ctx.project):
        raise Refusal(
            f"{name!r} belongs to a data source. Its address and token never reach a "
            "sandbox — every call goes through the platform, which checks the tool's "
            "permission — so there is no grant to re-scope. Who gets a source is the "
            "chairman's tick on Data sources; what it may be called with is his too: "
            "ask with tool_permission_request.", status_code=403)
    reserved = {"deploy", "preview"}
    if reserved & set(row.role_scopes or []) or reserved & set(body.add_roles):
        # Production's deploy credentials are the platform's to use, after a
        # release passes its rules. Re-scoped by an agent, they would be one
        # `curl` away from shipping around every one of them.
        raise Refusal(
            f"{name!r} is a production deploy credential. The platform deploys with "
            "it; no seat holds it, and no agent may change who does. The chairman "
            "manages it in Settings.", status_code=403)
    scopes = list(row.role_scopes or [])
    was = list(scopes)
    for slug in body.add_roles:
        if slug not in scopes:
            scopes.append(slug)
    scopes = [s for s in scopes if s not in body.remove_roles]
    row.role_scopes = scopes
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="credential.scope",
        entity="secret", entity_id=row.id,
        detail={"name": name, "was": was, "now": scopes, "reason": body.reason},
    ))
    chairman_notify(
        session, ctx.project, f"CEO re-scoped credential {name}",
        f"{name}: {', '.join(was) or '(nobody)'} → {', '.join(scopes) or '(nobody)'}\n"
        f"Its reason: {body.reason}\nExercised under capability_authority: ceo. "
        "Effective on each role's next run; reverse it any time in Settings.",
        attention=Attention.FYI,
    )
    return {"name": name, "role_scopes": scopes, "was": was,
            "note": "Effective on each granted role's next run. On the record, and it "
                    "reaches the chairman in his briefing."}


# ── the purchase actuator ───────────────────────────────────────────────────────
#
# The convenient path for real-world buying (CEO Charter, stage C). A purchase
# that runs through here gets its bookkeeping for free and atomically: the
# envelope is checked BEFORE money moves, the side-effect row makes a
# crash-retry unable to buy twice, and finishing books the ledger and keeps
# the receipt. It is never the only path — a stored card is a credential like
# any other, usable by any tool the CEO points at a checkout — but a purchase
# made outside it must still be booked with spend_book, against the same
# envelope, and an unbooked purchase is exactly what the spot-audit catches.


class PurchaseBegin(BaseModel):
    vendor: str = Field(min_length=2, max_length=200)
    description: str = Field(min_length=5, max_length=2000)
    usd: float = Field(gt=0)
    idempotency_key: str = Field(min_length=4, max_length=200)
    requirement_id: str | None = None
    approval_id: str | None = None


@router.post("/purchases")
def purchase_begin(
    body: PurchaseBegin, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Clear a purchase against the envelope and record it before paying.

    Call this BEFORE money moves. A refusal here costs nothing; the same
    refusal discovered after paying costs the money and an apology."""
    cons = effective(session, ctx.project.id)
    existing = session.execute(
        select(SideEffect).where(
            SideEffect.project_id == ctx.project.id,
            SideEffect.idempotency_key == body.idempotency_key,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return {
            "purchase_id": existing.id,
            "status": existing.status,
            "duplicate": True,
            "result": existing.result,
            "note": ("This purchase was already recorded (possibly by a prior attempt). "
                     "If status is 'completed', the money already moved — DO NOT pay "
                     "again. If 'recorded', a prior attempt died mid-purchase: check "
                     "with the vendor before retrying."),
        }
    approval = session.get(Approval, body.approval_id) if body.approval_id else None
    committed = policy.check_external_spend(session, ctx.project, cons, body.usd,
                                            approval)
    row = SideEffect(
        id=ids.new_id(ids.SIDE_EFFECT),
        project_id=ctx.project.id,
        run_id=ctx.run.id,
        kind="purchase",
        idempotency_key=body.idempotency_key,
        payload={"vendor": body.vendor, "description": body.description,
                 "usd": body.usd, "requirement_id": body.requirement_id,
                 "approval_id": body.approval_id},
    )
    session.add(row)
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="purchase.begin",
        entity="side_effect", entity_id=row.id,
        detail={"vendor": body.vendor, "usd": body.usd,
                "description": body.description[:300]},
    ))
    # `committed` came back from the envelope check — no second ledger scan.
    # This purchase now reserves the envelope too, until finish closes it.
    remaining = (cons.external_monthly_usd_cap - committed - body.usd
                 if cons.external_monthly_usd_cap > 0 else None)
    return {
        "purchase_id": row.id,
        "status": row.status,
        "duplicate": False,
        "cleared_usd": body.usd,
        "envelope_remaining_after": round(remaining, 2) if remaining is not None else None,
        "note": ("Cleared. Pay with whatever tool fits, then call purchase_finish with "
                 "the receipt — the ledger entry is written there, not here, so a "
                 "purchase that falls through costs nothing on the books."),
    }


class PurchaseFinish(BaseModel):
    ok: bool
    # The receipt is the point: what was bought, from whom, for how much, in
    # the vendor's own words. Ten characters of "it worked" is not a receipt.
    receipt: str = Field(min_length=10, max_length=8000)
    external_ref: str | None = Field(default=None, max_length=300)


@router.post("/purchases/{purchase_id}/finish")
def purchase_finish(
    purchase_id: str,
    body: PurchaseFinish,
    ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    row = session.get(SideEffect, purchase_id)
    if row is None or row.project_id != ctx.project.id or row.kind != "purchase":
        raise Correctable("Unknown purchase.", status_code=404)
    if row.status != SideEffectStatus.RECORDED:
        return {
            "purchase_id": row.id,
            "status": row.status,
            "duplicate": True,
            "note": "This purchase is already finished; the books did not change.",
        }
    usd = float((row.payload or {}).get("usd") or 0)
    if body.ok:
        # Money moved: book it even if the envelope shifted since begin — a
        # refusal here would un-record real spending, which is worse than any
        # overshoot. The overshoot itself shows in the meter and the audit.
        ledger = LedgerEntry(
            id=ids.new_id(ids.LEDGER),
            project_id=ctx.project.id,
            kind=LedgerKind.EXTERNAL_SPEND,
            usd=usd,
            run_id=ctx.run.id,
            note=(f"purchase: {(row.payload or {}).get('vendor', '?')} — "
                  f"{(row.payload or {}).get('description', '')[:200]}"
                  + (f" [ref {body.external_ref}]" if body.external_ref else "")),
        )
        session.add(ledger)
        row.status = SideEffectStatus.COMPLETED
        row.result = {"receipt": body.receipt, "external_ref": body.external_ref,
                      "ledger_id": ledger.id}
    else:
        row.status = SideEffectStatus.FAILED
        row.result = {"receipt": body.receipt, "external_ref": body.external_ref}
    row.completed_at = utcnow()
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=ctx.project.id,
        actor=f"agent:{ctx.agent.id}", action="purchase.finish",
        entity="side_effect", entity_id=row.id,
        detail={"ok": body.ok, "usd": usd,
                "vendor": (row.payload or {}).get("vendor"),
                "receipt": body.receipt[:500]},
    ))
    return {"purchase_id": row.id, "status": row.status,
            "booked_usd": usd if body.ok else 0.0}


# ── side effects (idempotency ledger) ───────────────────────────────────────────


class SideEffectBegin(BaseModel):
    kind: str = Field(min_length=2, max_length=64)
    idempotency_key: str = Field(min_length=4, max_length=200)
    task_id: str | None = None
    payload: dict = Field(default_factory=dict)


@router.post("/side_effects")
def side_effect_begin(
    body: SideEffectBegin, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    existing = session.execute(
        select(SideEffect).where(
            SideEffect.project_id == ctx.project.id,
            SideEffect.idempotency_key == body.idempotency_key,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return {
            "id": existing.id,
            "status": existing.status,
            "duplicate": True,
            "result": existing.result,
            "note": (
                "This effect was already recorded (possibly by a prior attempt of this "
                "task). If status is 'completed', DO NOT fire it again."
            ),
        }
    row = SideEffect(
        id=ids.new_id(ids.SIDE_EFFECT),
        project_id=ctx.project.id,
        run_id=ctx.run.id,
        task_id=body.task_id,
        kind=body.kind,
        idempotency_key=body.idempotency_key,
        payload=body.payload,
    )
    session.add(row)
    return {"id": row.id, "status": row.status, "duplicate": False}


class SideEffectFinish(BaseModel):
    ok: bool
    result: dict = Field(default_factory=dict)


@router.post("/side_effects/{effect_id}/finish")
def side_effect_finish(
    effect_id: str,
    body: SideEffectFinish,
    ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    row = session.get(SideEffect, effect_id)
    if row is None or row.project_id != ctx.project.id:
        raise Correctable("Unknown side effect.", status_code=404)
    row.status = SideEffectStatus.COMPLETED if body.ok else SideEffectStatus.FAILED
    row.result = body.result
    row.completed_at = utcnow()
    return {"id": row.id, "status": row.status}


# ── artifacts (durable deliverables) ────────────────────────────────────────────


MAX_ARTIFACT_BYTES = 100 * 1024 * 1024
# One read returns a slice, not the file. A deliverable can be 100 MB; a run's
# context cannot. offset pages through the rest, and the sha256 on every
# response is of the WHOLE file — so a verifier reading one page can still
# state exactly which bytes it read a page of.
MAX_ARTIFACT_READ_BYTES = 64 * 1024


class ArtifactPut(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    content_base64: str
    # Requirement ids or keys this deliverable claims to satisfy. A claim,
    # not a verdict — met is still only ever written by the platform.
    satisfies: list[str] = Field(default_factory=list, max_length=20)
    # Who it is written for. Unsaid, it is the task's reader, else the team. It
    # decides how he is told — a person's file on its own, the team's in the
    # next roundup — never whether he is told.
    result_for: Literal["team", "chairman", "outside"] | None = None


def _reader_of(session: Session, ctx: RunContext, said: str | None) -> str:
    """Who a file being published is for: what its writer said, else what its
    task says, else him when it was made in a conversation with him, else the
    team — the reader of most of what agents write."""
    if said:
        return said
    task = session.get(Task, ctx.run.task_id) if ctx.run.task_id else session.execute(
        select(Task).where(Task.claim_run_id == ctx.run.id)).scalars().first()
    if task is not None and task.result_for:
        return task.result_for
    if ctx.run.kind == RunKind.CHAT_SESSION:
        return ResultFor.CHAIRMAN
    return ResultFor.TEAM


def _artifact_key(ctx: RunContext, ref: str) -> str:
    """Resolve what an agent hands us — a key from ``artifact_list``, or a uri it
    read off a message, an evidence row, or a task completion — to a key inside
    THIS project. The store holds every project's deliverables; a run token is
    not a passport to all of them."""
    from yaaf.core.artifacts import is_store_uri, key_for_uri

    ref = (ref or "").strip()
    if not ref:
        raise Correctable("pass ref — an artifact key or the uri that was cited.", 422)
    key = key_for_uri(ref) if is_store_uri(ref) else ref
    # ".." satisfies a prefix check and still resolves out of the project.
    if not key or not key.startswith(f"projects/{ctx.project.id}/") or ".." in key.split("/"):
        raise Correctable(
            f"{ref!r} is not one of this project's artifacts. artifact_list shows "
            "the ones that are.",
            status_code=404,
        )
    return key


@router.post("/artifacts")
def artifact_put(
    body: ArtifactPut, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Persist a finished deliverable to the artifact store, AND as a row.

    The workspace persists with the project as shared working state; the
    artifact store is the shipped, versioned record — where finished work goes
    to be served, audited and read by others. The platform picks the location —
    projects/<project>/<run>/
    <filename> — so an agent names a file, never a path. The row is the
    receipt: sha256 and version are computed here, published_at is a real
    timestamp instead of a filesystem mtime a restore would rewrite, and the
    requirements it claims to satisfy are validated against this project."""
    from yaaf.core.artifacts import store
    from yaaf.core.models import Artifact

    filename = body.filename.strip()
    if "/" in filename or "\\" in filename or filename in (".", "..") or "\x00" in filename:
        raise Correctable(
            "filename must be a plain file name — no path separators. The platform "
            "chooses where artifacts live: projects/<project_id>/<run_id>/<filename>.",
            status_code=422,
        )
    try:
        data = base64.b64decode(body.content_base64, validate=True)
    except (binascii.Error, ValueError):
        raise Correctable("content_base64 is not valid base64.", status_code=422) from None
    if len(data) > MAX_ARTIFACT_BYTES:
        raise Correctable(
            f"artifact is {len(data)} bytes; the limit is "
            f"{MAX_ARTIFACT_BYTES // (1024 * 1024)} MB. Store large deliverables "
            "somewhere addressable and record the URL as evidence instead.",
            status_code=413,
        )
    # Satisfies: keys ("R-03") or ids, resolved and validated — an id from
    # another project or thin air is refused, not stored as decoration.
    satisfied: list[Requirement] = []
    if body.satisfies:
        scope = {r.id: r for r in policy.scope_requirements(session, ctx.project.id)}
        by_key = {r.key: r for r in scope.values()}
        for ref in body.satisfies:
            requirement = scope.get(ref) or by_key.get(ref)
            if requirement is None:
                raise Correctable(
                    f"satisfies names {ref!r}, which is not a requirement of this "
                    "project. Cite real scope or cite nothing — a deliverable that "
                    "claims to satisfy an invented requirement satisfies less than "
                    "one that claims nothing.",
                    status_code=404,
                )
            satisfied.append(requirement)
    elif ctx.run.requirement_id:
        stamped = session.get(Requirement, ctx.run.requirement_id)
        if stamped is not None and stamped.key != policy.PLAN_KEY:
            satisfied.append(stamped)

    # A factory plugin's primitives (docs/plans/factory-plugins.md §4.4): a
    # gated artifact is the plugin's to accept and may be normalised, a review
    # is held to its subject's own numbers, and a platform page is no seat's to
    # publish. Decided before a byte is stored; a refusal stores nothing.
    from yaaf.plugins import primitives

    gate = primitives.gate_publication(
        session, ctx.project, agent_id=ctx.agent.id if ctx.agent else None,
        run_id=ctx.run.id, filename=filename, data=data)
    if gate is not None:
        data = gate.data

    reader = _reader_of(session, ctx, body.result_for)
    key = f"projects/{ctx.project.id}/{ctx.run.id}/{filename}"
    uri = store().put_bytes(key, data)
    digest = hashlib.sha256(data).hexdigest()
    version = 1 + (session.execute(
        select(func.max(Artifact.version)).where(
            Artifact.project_id == ctx.project.id, Artifact.name == filename)
    ).scalar_one() or 0)
    row = Artifact(
        id=ids.new_id(ids.ARTIFACT),
        project_id=ctx.project.id,
        name=filename,
        version=version,
        sha256=digest,
        size_bytes=len(data),
        storage_key=key,
        uri=uri,
        published_by_agent_id=ctx.agent.id if ctx.agent else None,
        run_id=ctx.run.id,
        requirement_ids=[r.id for r in satisfied],
        # What it found, in its own first lines — quoted wherever it is
        # announced, so he gets the answer without having to open it.
        opening=writing.opening(filename, data),
        reader=reader,
        announced_at=None if reader == ResultFor.TEAM else utcnow(),
    )
    session.add(row)
    session.flush()
    for after in (gate.after if gate is not None else []):
        after(row)
    chairman_notify(
        session, ctx.project, f"deliverable published: {filename} v{version}",
        f"{filename} (v{version}, {len(data)} bytes) is in the artifact store"
        + (f", satisfying {', '.join(r.key for r in satisfied)}." if satisfied else ".")
        + (f"\n\n{row.opening}" if row.opening else ""),
        kind="deliverable_published",
        data={"deliverable": {"id": row.id, "name": filename, "version": version,
                              "key": key, "size": len(data),
                              "published_at": row.published_at.isoformat() if row.published_at else None,
                              "satisfies": [r.key for r in satisfied],
                              "result_for": reader}},
        attention=Attention.FYI,
    )
    # Slack announces it in the boardroom channel, so the boardroom chat says it
    # too. Pre-stamped: the bridge's deliverable push posts the file into that
    # same channel, and that is this line's Slack delivery. The name links to
    # the file's preview (the Deliverables page's `?open=<key>`, the same link
    # the Overview card uses) so the chairman reads it without hunting for it.
    #
    # A file written for the team is not announced on its own: it waits for the
    # next roundup (`writing.roundup`), which names it with the rest. One line
    # per file was ~150 a day on a busy project — a record nobody could read.
    from yaaf.server.notify import SLACK_VIA_DELIVERABLE, boardroom_line

    size = f"{len(data) / 1024:.0f} KB" if len(data) >= 1024 else f"{len(data)} B"
    link = writing.deliverable_link(ctx.project.id, key)
    label = writing.link_label(filename)
    if reader != ResultFor.TEAM:
        boardroom_line(
            session, ctx.project.id,
            f"Deliverable published: [**{label}**]({link})"
            + (f" (v{version})" if version > 1 else "")
            + (f" — {', '.join(r.key for r in satisfied)}" if satisfied else "")
            + f" · {size}."
            + (f"\n> {row.opening}" if row.opening else ""),
            slack_ts=SLACK_VIA_DELIVERABLE,
        )
    # The digest is returned at write time so the author can record what it
    # shipped and a later reader can prove the store still holds those bytes.
    return {"uri": uri, "key": key, "size": len(data), "sha256": digest,
            "artifact_id": row.id, "version": version, "result_for": reader,
            "satisfies": [r.key for r in satisfied]}


class PluginActionIn(BaseModel):
    arguments: dict = Field(default_factory=dict)


@router.get("/plugin/describe")
def plugin_describe(ctx: RunContext = Depends(run_auth), session: Session = Depends(db)) -> dict:
    """What this project's factory plugin is, as data: its kind, coverage, what
    it gates and how a review must be written (yaaf/plugins/seat_tools.py)."""
    from yaaf.plugins import seat_tools

    return seat_tools.describe(session, ctx.project)


@router.get("/plugin/file/{name}")
def plugin_file(name: str, ctx: RunContext = Depends(run_auth),
                session: Session = Depends(db)) -> dict:
    """One file the plugin declares for its seats (a kit), verbatim."""
    from yaaf.plugins import seat_tools

    return seat_tools.agent_file(session, ctx.project, name)


@router.post("/plugin/action/{name}")
def plugin_action(name: str, body: PluginActionIn, ctx: RunContext = Depends(run_auth),
                  session: Session = Depends(db)) -> dict:
    """Run one of the plugin's declared data actions. It reaches the data only
    through the gateway's own checks, and what it stores is the platform's."""
    from yaaf.plugins import seat_tools

    return seat_tools.run_action(session, ctx.project, ctx.agent, ctx.run.id, name)


@router.get("/artifacts")
def artifact_list(ctx: RunContext = Depends(run_auth)) -> dict:
    """Every deliverable this project has actually shipped. A workspace file is
    what someone was working on; this is what shipped, and the two can differ —
    ``artifact_put`` takes bytes an agent hands it, not a copy of a file."""
    from yaaf.core.artifacts import store

    rows = []
    for entry in store().list_keys(f"projects/{ctx.project.id}/"):
        parts = entry["key"].split("/")
        rows.append({**entry,
                     "run_id": parts[2] if len(parts) > 3 else None,
                     "name": parts[-1]})
    return {"artifacts": rows}


@router.get("/artifacts/content")
def artifact_get(
    ref: str = "", offset: int = 0, limit: int = MAX_ARTIFACT_READ_BYTES,
    ctx: RunContext = Depends(run_auth),
) -> dict:
    """A shipped artifact's bytes, read back out of the store.

    Without this an artifact uri is unfalsifiable: the sandbox mounts only the
    workspace, so the ``file://`` path in a citation resolves to nothing and a
    non-author has no way to check what a deliverable contains.
    """
    from yaaf.core.artifacts import store

    if offset < 0 or limit < 1:
        raise Correctable("offset must be 0 or more and limit at least 1.", status_code=422)
    key = _artifact_key(ctx, ref)
    try:
        data = store().get_bytes(key)
    except (FileNotFoundError, ValueError, OSError):
        # Deliberately an answer, not a Refusal. Every Refusal counts against
        # the run's refusal cap and revokes the token at it — so refusing here
        # would spend a verifier's budget on precisely the finding it was sent
        # to produce, and kill the run that checked most carefully.
        return {
            "key": key, "exists": False, "size": 0,
            "detail": "nothing is stored under this key. A uri cited in a message, "
                      "an evidence row, or a task completion is a claim that bytes "
                      "were shipped — not proof that they were.",
        }

    chunk = data[offset:offset + min(limit, MAX_ARTIFACT_READ_BYTES)]
    out = {
        "key": key,
        "exists": True,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),  # of the whole file, not the slice
        "offset": offset,
        "returned": len(chunk),
        "truncated": offset + len(chunk) < len(data),
    }
    try:
        data.decode()
    except UnicodeDecodeError:
        out["content_base64"] = base64.b64encode(chunk).decode()
    else:
        # Text stays text even when the slice lands mid-character: one
        # replacement char at the seam beats base64-ing a readable file.
        out["text"] = chunk.decode(errors="replace")
    return out


# ── email: the project mailbox (CEO only) ───────────────────────────────────────


class MailSendIn(BaseModel):
    body: str = Field(min_length=1, max_length=60_000)
    # An address on the recipient list, for a new thread. Answering a thread
    # needs only thread_id: the reply goes to whoever the thread is with.
    to: str | None = Field(default=None, max_length=320)
    subject: str | None = Field(default=None, max_length=300)
    # A shipped deliverable to attach: its name, artifact_id or key.
    artifact: str | None = Field(default=None, max_length=1000)
    thread_id: str | None = Field(default=None, max_length=40)
    task_id: str | None = Field(default=None, max_length=40)


@router.post("/mail")
def mail_send(
    body: MailSendIn, ctx: RunContext = Depends(run_auth), session: Session = Depends(db)
) -> dict:
    """Email somebody on the chairman's recipient list from the project's own
    mailbox. Every rule lives in :mod:`yaaf.server.mail.service`."""
    from yaaf.server.mail import service as mail

    return mail.send(session, ctx.project, ctx.agent, ctx.run, to=body.to,
                     subject=body.subject, body=body.body, artifact=body.artifact,
                     thread_id=body.thread_id, task_id=body.task_id)


@router.get("/mail")
def mail_read(
    thread_id: str | None = None, ctx: RunContext = Depends(run_auth),
    session: Session = Depends(db),
) -> dict:
    """The CEO's correspondence: the threads, or one thread in full. Reading a
    thread marks its replies read; a correspondent's words come back fenced as
    untrusted, because they are."""
    from yaaf.server.mail import service as mail

    if ctx.agent.kind != AgentKind.CEO:
        raise Refusal(
            "The project's email is the CEO's correspondence. If something in it "
            "matters to your work, the CEO will put it on the board.", status_code=403)
    if thread_id:
        return mail.thread(session, ctx.project.id, thread_id, fence=True, mark_read=True)
    return {"mailbox": mail.for_context(session, ctx.project),
            "threads": mail.threads(session, ctx.project.id)}
