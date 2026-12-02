"""The chat supervisor: one resident CEO conversation per running project.

The talk lane's host side. The dispatcher turns events into queued work; this
loop instead keeps a long-lived chat container alive for every running project
with billing attached, so the chairman's boardroom reads like a messenger, not
a ticket queue. The session is recorded as a Run of kind ``chat_session`` —
token auth, revocation, metering, and the Runs page all just work — but it is
exempt from wake/daily/concurrency caps: chat is not work.

Lifecycle is DB-driven and idempotent per tick: start it if it should be live,
adopt it if it already is (the supervisor tick is the lease heartbeat), end it
when the project pauses/stops, billing detaches, chat is disabled, or the token
is revoked. A crash restarts quietly, with a start-rate backstop so a
boot-looping session cannot burn the box.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from yaaf.core import ids, model_policy
from yaaf.core.config import settings
from yaaf.core.db import db_session
from yaaf.core.models import (
    Agent,
    AgentKind,
    AgentStatus,
    Channel,
    ChannelKind,
    Message,
    Project,
    ProjectStatus,
    Run,
    RunKind,
    RunStatus,
    utcnow,
)
from yaaf.core.tokens import mint
from yaaf.runner import sandbox
from yaaf.runner.backends.agent_sdk import stage_permissions, stage_skills
from yaaf.runner.daemon import (
    _billing_env,
    _data_source_prompt,
    _merge_project_data_sources,
    _mint_secret_id,
    _mint_token,
    _pin_seat,
    _provider_spec,
    _role_secret_env,
    _search_env,
    stash_context_doc,
)
from yaaf.runner.talk_prompt import CHAT_ADDENDUM
from yaaf.runner.types import RunJob
from yaaf.runtimes.harnesses import HARNESSES
from yaaf.runtimes.seats import seat_for
from yaaf.server import brief, policy
from yaaf.server.contextpack import build_system_prompt, role_version_for
from yaaf.server.mail.settings import enabled as mail_enabled

log = logging.getLogger("yaaf.chat")

CHAT_TICK_S = 5.0

# Start-rate backstop: this many session starts inside the window means the
# container is boot-looping (bad credential, broken image) — hold off and let
# the window drain instead of burning starts forever.
RESTART_WINDOW = timedelta(minutes=10)
MAX_STARTS_IN_WINDOW = 3

#: How long a resident session may make no API call at all before the
#: supervisor calls it wedged rather than busy.
#:
#: A healthy session is never silent for long: it polls the boardroom every
#: couple of seconds while idle, and refreshes the typing flag on every
#: streamed assistant message while a turn is running. Both go through
#: `run_auth`, which stamps the heartbeat. So the one legitimate silence is the
#: gap before a model's first token, and this is set well past it — restarting
#: a live turn costs the chairman the answer he is waiting for, which is the
#: same failure as leaving it wedged, only faster.
CHAT_SILENCE_S = 300.0




def chat_enabled(project: Project) -> bool:
    return bool(((project.integrations or {}).get("chat") or {}).get("enabled", True))


def chat_supervisor_loop() -> None:  # pragma: no cover - thin loop
    import time

    # The chat lane IS a container: same image, same egress, same billing. In
    # subprocess mode there is no container lane to supervise, so the loop
    # stands down with one line instead of throwing a Docker traceback every
    # tick — which is what a first-time reader of the dev-mode quickstart saw,
    # and reasonably read as "this is broken" while everything else worked.
    # Host mode holds the session in a jail that stays up for as long as the
    # session does (host_jail.start_chat), so it gets the lane too — replies in
    # seconds, the typing dots, none of the run caps — and the queued run is
    # its fallback, as it is for a container that died.
    mode = getattr(settings(), "sandbox_mode", "docker")
    if mode not in ("docker", "host"):
        log.info("chat supervisor idle: sandbox_mode=%s has no container lane, so "
                 "the boardroom answers through ordinary queued runs", mode)
        return
    while True:
        try:
            chat_supervisor_once()
        except Exception:
            log.warning("chat supervisor tick failed", exc_info=True)
        time.sleep(CHAT_TICK_S)


def chat_supervisor_once() -> None:
    with db_session() as session:
        project_ids = [p.id for p in session.execute(select(Project)).scalars()]
    for project_id in project_ids:
        try:
            _supervise_one(project_id)
        except Exception:
            log.warning("chat supervision failed for %s", project_id, exc_info=True)


def _supervise_one(project_id: str) -> None:
    """One project per transaction — and the container starts only AFTER the
    transaction commits. The container's first authenticated call must find
    the run row and token_hash already visible; starting it mid-transaction
    made every boot 401 until the whole supervisor loop committed, which was
    the root cause of the "lost or mismatched" restart churn."""
    launch: dict | None = None
    run_id: str | None = None
    with db_session() as session:
        project = session.get(Project, project_id)
        if project is not None:
            launch, run_id = _supervise_project(session, project)
    if launch is None:
        return
    try:
        sandbox.start_chat_container(**launch)
        log.info("chat session started (%s)", run_id)
    except sandbox.LaunchRefused as refused:
        # Refused before Docker was asked: the same inputs fail every start, so
        # the run is ended and he is told the CEO cannot start, not that a new
        # session is on its way. The start-rate backstop paces the next try,
        # which succeeds as soon as what was refused is fixed.
        log.warning("chat session for run %s refused: %s", run_id, refused)
        with db_session() as session:
            run = session.get(Run, run_id)
            if run is not None and run.status == RunStatus.RUNNING:
                run.status = RunStatus.FAILED
                run.finished_at = utcnow()
                run.summary = str(refused)[:4000]
                run.error_kind = "launch"
                project = session.get(Project, run.project_id)
                if project is not None:
                    say_session_broke(session, project, str(refused), cannot_start=True)
    except Exception as exc:
        log.warning("chat container failed to start for run %s", run_id, exc_info=True)
        with db_session() as session:
            run = session.get(Run, run_id)
            if run is not None and run.status == RunStatus.RUNNING:
                run.status = RunStatus.FAILED
                run.finished_at = utcnow()
                run.summary = f"chat container failed to start: {exc!r}"[:4000]


def _supervise_project(session: Session, project: Project) -> tuple[dict | None, str | None]:
    should_be_live = (
        project.status == ProjectStatus.RUNNING
        and chat_enabled(project)
        and project.billing_secret_id is not None
    )
    live_run = session.execute(
        select(Run).where(Run.project_id == project.id,
                          Run.kind == RunKind.CHAT_SESSION,
                          Run.status == RunStatus.RUNNING)
    ).scalars().first()

    running_ids = sandbox.chat_container_run_ids(project.id)

    if not should_be_live:
        if live_run is not None or running_ids:
            _end_session(session, project, live_run,
                         f"chat session ended: project is {project.status}"
                         if project.status != ProjectStatus.RUNNING
                         else "chat session ended: chat disabled or billing detached")
        return None, None

    if live_run is not None and (project.integrations or {}).get("mail"):
        # A resident session reads the project tree, read-only, for as long as
        # it lives; a file emailed mid-session reaches it here, not at the
        # next boot. Cheap when nothing is new: one query and a stat per file.
        from yaaf.runner.daemon import _materialize_mail

        _materialize_mail(session, project, Path(settings().workspaces_root) / project.slug)

    ceo = session.execute(
        select(Agent).where(Agent.project_id == project.id,
                            Agent.kind == AgentKind.CEO,
                            Agent.status == AgentStatus.ACTIVE)
    ).scalars().first()
    if ceo is None:
        # A bare return here used to leak a heartbeating run + live container
        # until the janitor reaped them.
        if live_run is not None or running_ids:
            _end_session(session, project, live_run, "chat session ended: no active CEO")
        return None, None

    if not converses(session, project, ceo):
        # R7's backstop, for a seat changed by a door that does not ask it:
        # no session at all, so the boardroom is answered by queued runs, the
        # way it is wherever there is no container lane.
        if live_run is not None or running_ids:
            _end_session(session, project, live_run,
                         "chat session ended: the CEO's harness cannot hold a conversation")
        return None, None

    if live_run is not None:
        # The credential is baked into the container's env at start, so a
        # session outlives any change to it. Swapping an exhausted key for a
        # funded one left the boardroom answering "session limit" on the old
        # one for as long as the container lived — while every work run, which
        # boots fresh, paid with the new one. A deliberate end, so KILLED and
        # outside the restart backstop; the new session answers the backlog.
        seat = seat_for(ceo, role_version_for(session, ceo),
                        (project.integrations or {}).get("runtime"),
                        context=model_policy.context(session, project))
        if (live_run.trigger or {}).get("credential") != _credential_mark(
                session, project, seat.provider):
            _end_session(session, project, live_run,
                         "chat session restarted: the CEO's model credential changed")
            live_run, running_ids = None, set()

    if live_run is not None and (live_run.trigger or {}).get("secrets", _NO_MARK) not in (
            _NO_MARK, _secrets_mark(session, project, role_version_for(session, ceo))):
        # The third thing baked in at boot: the secrets its role is granted
        # are env vars in the container. A chairman added an API key at 9:28
        # pm to a session started at 4:28 pm; every work run used it, and the
        # CEO he was talking to told him twice the key was not reaching it.
        # A session started before this mark existed carries none and is left
        # alone, so deploying it restarts nobody.
        _end_session(session, project, live_run,
                     "chat session restarted: the secrets granted to the CEO changed")
        live_run, running_ids = None, set()

    if live_run is not None and (live_run.trigger or {}).get("mail", False) != mail_enabled(project):
        # The fourth: the tools it was offered. A mailbox set up mid-session
        # left the CEO the chairman was talking to without mail_send while
        # every work run had it — "I can't email" from the one seat he asked.
        _end_session(session, project, live_run,
                     "chat session restarted: the project mailbox was turned on or off")
        live_run, running_ids = None, set()

    if live_run is not None and (live_run.trigger or {}).get("brief") != brief.mark(project):
        # Same reason, the other thing baked in at boot: the system prompt. A
        # session started before he confirmed a new brief goes on answering him
        # from the old goal — the CEO he is actually talking to, of all of them,
        # is the one that never hears he changed his mind.
        _end_session(session, project, live_run,
                     "chat session restarted: the chairman's brief changed")
        live_run, running_ids = None, set()

    if live_run is not None:
        if live_run.token_revoked:
            _end_session(session, project, live_run, "chat session ended: token revoked")
            say_session_broke(session, project, "its access token was revoked")
            return None, None
        # Liveness means THE container for THIS run — a running container whose
        # run died (deploy-time reap race) is a zombie polling with a dead
        # token, and adopting it mutes the boardroom entirely: the run row
        # heartbeat suppresses the fallback wakes while nobody actually reads.
        stalled = False
        if running_ids == {live_run.id}:
            # The container is up. Whether it is WORKING is a different
            # question, and this tick cannot see it from out here — so the
            # supervisor reads the heartbeat the session stamps through its own
            # requests instead of writing one itself. Writing it here was the
            # bug: it proved a container existed and was taken as proof that it
            # was reading, so a session wedged mid-turn looked perfectly
            # healthy for as long as it stayed wedged, and `chat_session_live`
            # went on suppressing the fallback wakes that would have answered
            # the chairman the slow way.
            alive_at = live_run.heartbeat_at or live_run.started_at or live_run.created_at
            if (utcnow() - alive_at).total_seconds() <= CHAT_SILENCE_S:
                return None, None
            stalled = True
            log.warning("chat session for %s has made no call in %.0fs; restarting",
                        project.slug, CHAT_SILENCE_S)
        elif running_ids:
            log.warning("chat container mismatch for %s (have %s, want %s); rebuilding",
                        project.slug, running_ids, live_run.id)
        # Unconditionally, even when nothing is RUNNING: the usual case is a
        # container that exited on its own, and stop_chat_container lists with
        # all=True — so this is the one chance to read *why* before Docker's
        # record of it goes away. Discarding those logs is why a chat session
        # that quietly dies every few minutes has been undiagnosable: the run
        # is marked failed with a summary that only restates the symptom, and
        # each gap silently converts the chairman's own boardroom messages into
        # full-price CEO work runs (see dispatcher.chat_session_live).
        logs = sandbox.stop_chat_container(project.id)
        why = ((f"chat session wedged: no API call in {CHAT_SILENCE_S:.0f}s; "
                "supervisor restarts it") if stalled else
               "chat session container lost or mismatched; supervisor restarts it")
        why += ("\n" + logs[-2000:] if logs else "\n(no container logs available)")
        live_run.status = RunStatus.FAILED
        live_run.finished_at = utcnow()
        live_run.summary = why[:4000]
        say_session_broke(session, project,
                          "it stopped responding" if stalled else "its container stopped")
        log.warning("chat session for %s lost its container; restarting. Last logs:\n%s",
                    project.slug, logs[-2000:] or "(none)")
    elif running_ids:
        # Containers with no live run at all: zombies from a reaped session.
        log.warning("clearing orphaned chat container(s) for %s: %s",
                    project.slug, running_ids)
        sandbox.stop_chat_container(project.id)

    window_start = utcnow() - RESTART_WINDOW
    # Only this worker's involuntary starts count: KILLED runs are deliberate
    # ends (pause/resume, billing detach) and other workers own their own
    # windows — neither should be able to lock this box out of the chat lane.
    recent_starts = session.execute(
        select(func.count(Run.id)).where(Run.project_id == project.id,
                                         Run.kind == RunKind.CHAT_SESSION,
                                         Run.worker == settings().worker_name,
                                         Run.status != RunStatus.KILLED,
                                         Run.created_at >= window_start)
    ).scalar_one()
    if recent_starts >= MAX_STARTS_IN_WINDOW:
        return None, None  # boot-looping; hold until the window drains
    return _prepare_session(session, project, ceo)


def converses(session: Session, project: Project, ceo: Agent) -> bool:
    """Whether the CEO's seat runs on a harness that can hold the boardroom
    conversation (R7) — the harness its work runs on, which is the one its
    talk runs on too — on a model it can name at all (R8: a lineup changed
    since the doors last asked can leave a class with nothing behind it)."""
    seat = seat_for(ceo, role_version_for(session, ceo),
                    (project.integrations or {}).get("runtime"),
                    context=model_policy.context(session, project))
    if not seat.resolved:
        return False
    found = HARNESSES.get(seat.harness)
    return found is not None and (found.conversation or found.family == "mock")


def _end_session(session: Session, project: Project, live_run: Run | None,
                 why: str) -> None:
    logs = sandbox.stop_chat_container(project.id)
    if live_run is not None:
        live_run.status = RunStatus.KILLED
        live_run.token_revoked = True
        live_run.finished_at = utcnow()
        live_run.summary = (why + ("\n" + logs[-1000:] if logs else ""))[:4000]
    log.info("chat session for %s ended: %s", project.slug, why)


def say_session_broke(session: Session, project: Project, why: str,
                      *, cannot_start: bool = False) -> None:
    """Tell the boardroom when a session dies with the chairman mid-question.

    Every abnormal end wrote its forensics to `run.summary` and stopped there,
    so a chairman who had just asked something got silence — indistinguishable
    from a CEO still thinking, for as long as it took him to give up. Only when
    he is actually waiting: a routine restart between conversations is nobody's
    business and a room that announces its own plumbing stops being read.
    """
    ceo = policy.ceo_of(session, project.id)
    boardroom = session.execute(
        select(Channel).where(Channel.project_id == project.id,
                              Channel.kind == ChannelKind.BOARDROOM)
    ).scalars().first()
    if ceo is None or boardroom is None:
        return
    last_ceo, last_chairman = policy.boardroom_turns(session, boardroom.id, ceo.id)
    if last_chairman is None or (last_ceo is not None and last_ceo >= last_chairman):
        return  # nobody is waiting on an answer
    body = (f"_The CEO cannot start ({why}). It will not answer you until this is "
            "fixed, and this is yaaf's to fix, not the CEO's._" if cannot_start else
            f"_The CEO's session ended before it could answer you ({why}). "
            "A new session is starting and will pick your message up — you do not "
            "need to repeat it._")
    # Once per line of his. A session that dies on every start said this 24
    # times under one question on 1 December, each time promising an answer
    # that could not come; the first said everything the rest did.
    said = session.execute(
        select(Message.id).where(Message.channel_id == boardroom.id,
                                 Message.sender_agent_id.is_(None),
                                 Message.sender_user_id.is_(None),
                                 Message.created_at > last_chairman,
                                 Message.body.startswith(body[:24])).limit(1)
    ).first()
    if said is not None:
        return
    session.add(Message(
        id=ids.new_id(ids.MESSAGE), project_id=project.id, channel_id=boardroom.id,
        sender_agent_id=None, sender_user_id=None, body=body, created_at=utcnow(),
    ))
    log.warning("boardroom left unanswered in %s: %s", project.slug, why)


_NO_MARK = object()


def _secrets_mark(session: Session, project: Project, role_version) -> str:
    """Which secrets, with which values, the CEO's role is granted. Hashed
    over the stored ciphertext, like the credential mark, because it rides on
    the run row: nothing derived from a plaintext value is written down."""
    from sqlalchemy import or_

    from yaaf.core.models import Role, Secret

    role = session.get(Role, role_version.role_id) if role_version is not None else None
    if role is None:
        return ""
    granted = sorted(
        f"{s.id}:{s.filename}:{s.ciphertext}" for s in session.execute(
            select(Secret).where(or_(Secret.project_id == project.id,
                                     Secret.project_id.is_(None)))
        ).scalars()
        if s.kind != "billing" and role.slug in (s.role_scopes or [])
    )
    return hashlib.sha256("\n".join(granted).encode()).hexdigest()[:16]


def _credential_mark(session: Session, project: Project, provider: str) -> str | None:
    """Which credential, in which mode and with which value, pays the CEO's
    seat — hashed, because it rides on the run row the Runs page shows."""
    from yaaf.core import project_credentials

    secret = project_credentials.credential_for(session, project, provider)
    if secret is None:
        return None
    mode = project.billing_mode if secret.id == project.billing_secret_id else secret.llm_mode
    return hashlib.sha256(f"{secret.id}:{mode}:{secret.ciphertext}".encode()).hexdigest()[:16]


def _prepare_session(session: Session, project: Project, ceo: Agent) -> tuple[dict, str]:
    """Everything a session start needs EXCEPT the container start: the run
    row, token, staged prompt, and launch kwargs. The caller starts the
    container after this transaction commits."""
    role_version = role_version_for(session, ceo)
    # The boardroom is held on the CEO's own seat — its model, its harness,
    # its provider's credential — like any run of that seat. The harness's own
    # entry holds the conversation; the SDK's entry is the SDK's resident
    # client.
    seat = seat_for(ceo, role_version, (project.integrations or {}).get("runtime"),
                    context=model_policy.context(session, project))
    run = Run(
        id=ids.new_id(ids.RUN),
        project_id=project.id,
        agent_id=ceo.id,
        kind=RunKind.CHAT_SESSION,
        trigger={"type": "chat_session",
                 "credential": _credential_mark(session, project, seat.provider),
                 "brief": brief.mark(project),
                 "secrets": _secrets_mark(session, project, role_version),
                 "mail": mail_enabled(project)},
        status=RunStatus.RUNNING,
        worker=settings().worker_name,
        started_at=utcnow(),
        heartbeat_at=utcnow(),
    )
    session.add(run)
    session.flush()
    token_plain, token_hash = mint()
    run.token_hash = token_hash

    job = RunJob(
        run_id=run.id,
        project_id=project.id,
        agent_id=ceo.id,
        kind=RunKind.CHAT_SESSION,
        trigger=run.trigger,
        task_id=None,
        attempt=1,
        api_base_url=settings().api_base_url,
        api_token=token_plain,
    )
    job.system_prompt = build_system_prompt(session, ceo, project, lane="chat") + CHAT_ADDENDUM
    _pin_seat(session, run, job, seat)
    job.provider_spec = _provider_spec(session, project, seat.provider)
    from yaaf.runner.backends import get_backend

    chat_entry = getattr(get_backend(seat.harness), "entrypoint", "sandbox_entry.py")
    job.tool_permissions = dict(role_version.tool_permissions) if role_version else {}
    from yaaf.runner.daemon import _offer_mail, _offer_plugin_skills

    _offer_mail(project, ceo, job)
    _offer_plugin_skills(session, project, job)
    # Same sources, same cost lesson: the chat lane mounts them exactly as a run
    # does, so it gets the same paragraph describing them.
    job.system_prompt += _data_source_prompt(
        _merge_project_data_sources(session, project, role_version, job), seat.harness,
        job.tool_permissions.get("tool_requests"))
    role_secrets = _role_secret_env(session, project, role_version)
    # The resident CEO knows its credentials the same way a run does.
    from yaaf.core.naming import announced_credentials
    from yaaf.server.recognizers import credentials_prompt

    job.system_prompt += credentials_prompt(*announced_credentials(role_secrets))
    job.billing_env = {**_billing_env(session, project, seat.provider), **role_secrets,
                       **_search_env(session, job)}
    job.mint_secret_id = _mint_secret_id(session, project, seat.provider)
    if (refused := _mint_token(job)) is not None:
        # The session would only fail its first call; say why where it is read.
        log.warning("chat session for %s cannot mint its model token: %s",
                    project.slug, refused.summary)

    # Chat gets its own scratch at /workspace: a run's staging must never race
    # a resident session's. It also gets the project's working tree read-only
    # at /project — without that the boardroom CEO could see nothing the
    # project had made, and reasoned from an empty directory out loud.
    workspace = Path(settings().workspaces_root) / f"{project.slug}-chat"
    staging = workspace / ".yaaf"
    staging.mkdir(parents=True, exist_ok=True)
    workspace.chmod(0o777)
    staging.chmod(0o777)
    project_tree = Path(settings().workspaces_root) / project.slug
    project_tree.mkdir(parents=True, exist_ok=True)
    from yaaf.runner.daemon import _materialize_mail, refresh_mirror

    refresh_mirror(session, project)   # a factory's /project is main, as of now
    _materialize_mail(session, project, project_tree)
    (staging / "system_prompt.txt").write_text(job.system_prompt)
    # Keyed by run like a work run's, which is what the entry script reads; a
    # restarted session's old file is swept so the scratch holds one.
    for stale in staging.glob("tool_permissions-*.json"):
        stale.unlink(missing_ok=True)
    stage_permissions(staging, run.id, job.tool_permissions)
    # And the skills themselves, where a work run puts them: the entry script
    # allowlists them by name, and a name with no SKILL.md behind it is dark —
    # the boardroom CEO was handed the plugin's playbook and could not open it.
    stage_skills(workspace, job.tool_permissions.get("skills") or [])
    # A resident session has no context.json — stash the prompt at start so the
    # chairman can see what the session was primed with. Best-effort.
    run.context_path = stash_context_doc(run.id, job.system_prompt, {
        "note": "resident chat session — the context is the boardroom transcript, "
                "bootstrapped from the last 30 messages (1k chars each)",
    })

    env = {
        "YAAF_RUN_ID": run.id,
        "YAAF_API_BASE_URL": job.api_base_url,
        "YAAF_API_TOKEN": token_plain,
        "YAAF_MODEL": job.model,
        "YAAF_EFFORT": job.effort,
        "YAAF_CHAT_ENTRY": chat_entry,
        # What a priced harness meters each turn by, and where its provider
        # is — read exactly as a work run of this seat reads them.
        "YAAF_PRICE": json.dumps(job.price) if job.price else "",
        "YAAF_MODEL_FLAGS": json.dumps(job.model_flags or {}),
        "YAAF_PROVIDER": json.dumps(job.provider_spec or {}),
        # Stated rather than left to the default. This lane only ever runs the
        # CEO (chat._resident_ceo refuses anything else), so the surface is the
        # same either way today — but a lane that silently relied on the
        # fallback would hand the full CEO tool set to whoever ran here next.
        "YAAF_AGENT_KIND": AgentKind.CEO,
        **job.billing_env,
    }
    launch = dict(
        project_id=project.id,
        run_id=run.id,
        name=sandbox.chat_container_name(project.slug),
        workspace_dir=str(workspace),
        project_dir=str(project_tree),
        env=env,
    )
    log.info("chat session prepared for %s (%s)", project.slug, run.id)
    return launch, run.id
