"""The runner daemon: leases jobs, executes them, survives their deaths.

Lease semantics: a queue row is claimed with FOR UPDATE SKIP LOCKED, the runs
row is created, and the queue row deleted — one transaction, so work is never
both queued and running, and two workers can never hold the same job. While a
job executes, a heartbeat thread keeps the lease fresh and watches for
revocation (kill switches, refusal caps); the janitor reaps anything whose
heartbeat goes stale.

Cost is booked even for killed and failed runs — a cost report that omits the
cost of producing it is wrong.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from yaaf.core import ids, model_policy, plan_usage, prices
from yaaf.core.config import settings
from yaaf.core.constitution import effective
from yaaf.core.db import db_session
from yaaf.core.models import (
    Agent,
    AgentKind,
    LedgerEntry,
    LedgerKind,
    Notice,
    NoticeKind,
    Project,
    ProjectStatus,
    Requirement,
    RequirementStatus,
    Run,
    RunKind,
    RunQueue,
    RunStatus,
    Secret,
    Task,
    TaskStatus,
    utcnow,
)
from yaaf.core.tokens import mint
from yaaf.runner import health
from yaaf.runner.backends import get_backend
from yaaf.runner.types import RunJob, RunResult
from yaaf.runtimes import catalog
from yaaf.runtimes.harnesses import HARNESSES
from yaaf.runtimes.providers import (
    DEFAULT_PROVIDER,
    PROVIDERS,
    credential_env,
    failure_markers,
)
from yaaf.runtimes.providers import spec as provider_spec
from yaaf.runtimes.seats import effective_harness
from yaaf.server import budget, policy
from yaaf.server.contextpack import (
    build_context_pack,
    build_system_prompt,
    give_back_reads,
    role_version_for,
    wake_attempts,
    wake_read_from,
)
from yaaf.server.dispatcher import MODEL_RUN_KINDS, refundable

log = logging.getLogger("yaaf.runner")

MAX_PARALLEL = 4


def main() -> None:  # pragma: no cover - process entrypoint
    # Imported here, not at module top: chat imports this module's helpers.
    from yaaf.runner.chat import chat_supervisor_loop

    logging.basicConfig(level=logging.INFO)
    pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL)
    slots = RunSlots(MAX_PARALLEL)
    log.info("runner %s starting", settings().worker_name)
    threading.Thread(target=chat_supervisor_loop, daemon=True).start()
    from yaaf.runner.reclaim import reclaim_loop

    # Its own thread: deleting tens of gigabytes takes minutes, and the loop
    # below is what starts every run on the box.
    threading.Thread(target=reclaim_loop, daemon=True).start()
    if getattr(settings(), "sandbox_mode", "docker") == "docker":
        # Only this process holds the Docker socket, so in docker mode it is the
        # one that starts plugin hosts for the api (yaaf/plugins/broker.py).
        from yaaf.plugins import broker

        broker.start_in_background()
    while True:
        if not dispatch_tick(pool.submit, slots):
            time.sleep(settings().runner_poll_s)


class RunSlots:
    """How many runs this process is executing, against how many it can.

    A leased run is RUNNING with a fresh heartbeat, but its heartbeat thread
    starts only when a worker thread picks it up. The loop used to lease
    `MAX_PARALLEL` rows every tick whatever the pool was doing, so with four
    runs in flight the next four sat in the executor's queue unheartbeated,
    the janitor reaped them at `lease_ttl_s`, requeued their work, and then
    they ran anyway with their results thrown away by `finalize`. On 6
    November 2026 that was 279 of the box's 289 reaped runs in three days.
    """

    def __init__(self, size: int) -> None:
        self._size = size
        self._busy = 0
        self._lock = threading.Lock()

    def free(self) -> int:
        with self._lock:
            return self._size - self._busy

    def take(self) -> None:
        with self._lock:
            self._busy += 1

    def give(self, *_ignored) -> None:
        with self._lock:
            self._busy -= 1


def dispatch_tick(submit, slots: RunSlots) -> int:
    """Lease only as many runs as there are free workers, and hand them over.
    Returns how many were leased."""
    free = slots.free()
    if free <= 0:
        return 0
    leased = lease_and_prepare(limit=free)
    for job in leased:
        slots.take()
        future = submit(execute_job, job)
        future.add_done_callback(slots.give)
    return len(leased)


# ── leasing ─────────────────────────────────────────────────────────────────────


#: How far past `limit` the lease looks for runs it may start, when a provider
#: ceiling might leave the oldest rows waiting: far enough that one saturated
#: provider at the head of the queue cannot stall every other provider's runs.
CEILING_LOOKAHEAD = 5


def lease_and_prepare(limit: int = 1) -> list[RunJob]:
    """Claim up to `limit` queue rows and assemble everything their execution
    needs, in one transaction per row. A row whose seat runs on a provider at
    the install's ceiling for it (Settings → Models) stays queued for a later
    tick — `max_concurrent_runs` caps a project, this caps a provider every
    project on the box shares."""
    jobs: list[RunJob] = []
    with db_session() as session:
        now = utcnow()
        ceilings = model_policy.ceilings(session)
        running = _running_by_provider(session) if ceilings else {}
        shut = plan_usage.shut_fingerprints(session)
        rows = list(
            session.execute(
                select(RunQueue)
                .where((RunQueue.not_before.is_(None)) | (RunQueue.not_before <= now))
                .order_by(RunQueue.created_at)
                .limit(limit * CEILING_LOOKAHEAD if ceilings else limit)
                .with_for_update(skip_locked=True)
            ).scalars()
        )
        for queued in rows:
            if len(jobs) >= limit:
                break
            project = session.get(Project, queued.project_id)
            if project is None or project.status != ProjectStatus.RUNNING:
                # Paused/stopped mid-queue. Dropping the row is correct and not
                # a lost wake: every wake reason is derived from durable state —
                # a ready task, an unconsumed notice, an unread message, a due
                # heartbeat — so the dispatcher re-decides this within one tick
                # of the project resuming. Holding the row instead would put a
                # paused project at the head of a queue shared by every project
                # on the box. It is logged because "the run I saw queued is
                # gone" deserves an answer somewhere.
                log.info("dropping queued %s for %s: project is %s", queued.kind,
                         queued.project_id,
                         project.status if project else "missing")
                session.delete(queued)
                continue
            seat = _queued_seat(session, queued, project) if ceilings or shut else None
            provider = seat.provider if seat is not None and seat.harness != "mock" else None
            if provider in ceilings and running.get(provider, 0) >= ceilings[provider]:
                continue
            # The plan paying this seat has said no until a stated time: hold
            # the row until then rather than start a run that fails in three
            # seconds. A held row keeps its agent "busy" (dispatcher), so
            # nothing piles up behind it, and it runs the moment the plan opens.
            if provider and shut:
                reopens = _plan_reopens(session, project, provider, shut,
                                        _payer(project, queued, session.get(Agent, queued.agent_id)))
                if reopens is not None:
                    queued.not_before = reopens
                    continue
            # The seat resolved for the ceiling is the seat the run is pinned
            # to: resolving it twice is a context's worth of reads per row,
            # under the rows' locks.
            job = _materialize(session, queued, project, seat=seat)
            if job is not None:
                jobs.append(job)
                if provider:
                    running[provider] = running.get(provider, 0) + 1
            session.delete(queued)
    return jobs


def _running_by_provider(session: Session) -> dict[str, int]:
    """Runs in flight on each provider. The resident chat is not counted: it
    holds a session open for hours and spends only when the chairman speaks."""
    from sqlalchemy import func

    rows = session.execute(
        select(Run.provider, func.count(Run.id))
        .where(Run.status == RunStatus.RUNNING, Run.kind != RunKind.CHAT_SESSION,
               Run.provider.is_not(None))
        .group_by(Run.provider)).all()
    return {provider: count for provider, count in rows}


def _plan_reopens(session: Session, project: Project, provider: str, shut: set[str],
                  agent: Agent | None = None):
    """When the plan paying `provider` on this project takes work again, or
    None if it is not shut (or is not a plan)."""
    from yaaf.core import project_credentials
    from yaaf.core.crypto import decrypt

    payer = project_credentials.credential_for(session, project, provider, agent=agent)
    if payer is None:
        return None
    token = decrypt(payer.ciphertext)
    if plan_usage.fingerprint(token) not in shut:
        return None
    return plan_usage.exhausted_until(session, token)


def _payer(project: Project, work, agent: Agent | None) -> Agent | None:
    """The seat to name when asking what pays this run: the seat itself when
    the run is coding, so a repo seat is paid by the coding key; otherwise
    nobody, so the run is paid as talk by whatever pays its provider. Only the
    coding-key question reads the seat, and with one provider for both keys
    (an API key to talk, a subscription to code) it is the whole answer."""
    from yaaf.core import project_credentials

    if agent is None or project_credentials.codes_work(
            project, work.kind, work.trigger, work.task_id):
        return agent
    return None


def _queued_seat(session: Session, queued: RunQueue, project: Project):
    """The seat a queued run will execute on, or None for a run that calls no
    model (a check)."""
    if queued.kind in CHECK_KINDS or not queued.agent_id:
        return None
    agent = session.get(Agent, queued.agent_id)
    if agent is None:
        return None
    return model_policy.seat(session, project, agent,
                             runtime=(project.integrations or {}).get("runtime"), work=queued)


def _materialize(session: Session, queued: RunQueue, project: Project,
                 seat=None) -> RunJob | None:
    cons = effective(session, project.id)
    run = Run(
        id=queued.id,
        project_id=project.id,
        agent_id=queued.agent_id,
        kind=queued.kind,
        trigger=queued.trigger,
        task_id=queued.task_id,
        requirement_id=queued.requirement_id,
        attempt=queued.attempt,
        prior_run_id=queued.prior_run_id,
        status=RunStatus.RUNNING,
        worker=settings().worker_name,
        started_at=utcnow(),
        heartbeat_at=utcnow(),
    )
    session.add(run)
    session.flush()
    try:
        workspace = _prepare_workspace(session, project, agent_id=queued.agent_id)
        if queued.kind == RunKind.SUCCESS_CHECK:
            task = session.get(Task, queued.task_id)
            if task is not None and task.claimed_by_agent_id:
                # Judged where the work is. In a Code Factory each seat has its
                # own checkout and nobody works in the shared tree; 27 November
                # 2026, the Split app: the check ran there, at the repo's first
                # commit, and failed "test -f .github/workflows/ci.yml" four
                # times while the builder's own checkout held the file.
                workspace = _prepare_workspace(session, project,
                                               agent_id=task.claimed_by_agent_id)
    except NoCheckout as exc:
        run.status = RunStatus.FAILED
        run.summary = f"not started: {exc}"
        run.finished_at = utcnow()
        _flag_no_checkout(session, project, str(exc))
        return None

    job = RunJob(
        run_id=run.id,
        project_id=project.id,
        agent_id=queued.agent_id,
        kind=queued.kind,
        trigger=queued.trigger or {},
        task_id=queued.task_id,
        requirement_id=queued.requirement_id,
        attempt=queued.attempt,
        timeout_s=cons.run_timeout_s,
        api_base_url=settings().api_base_url,
        workspace_dir=workspace,
    )

    if queued.kind == RunKind.SUCCESS_CHECK:
        task = session.get(Task, queued.task_id)
        if task is None or task.status != TaskStatus.CHECKING:
            run.status = RunStatus.FAILED
            run.summary = "success check job with no task in checking state"
            run.finished_at = utcnow()
            return None
        job.check_command = (task.success_test or {}).get("command", "")
        job.timeout_s = min(cons.run_timeout_s, 300)
        return job

    if queued.kind == RunKind.SCENARIO_CHECK:
        return _materialize_scenarios(session, queued, project, run, job, cons)
    if queued.kind == RunKind.DEPLOY:
        return _materialize_deploy(session, queued, project, run, job, cons)
    if queued.kind == RunKind.CHANGE_SCAN:
        return _materialize_change_scan(session, queued, project, run, job, cons)

    if queued.kind == RunKind.REQUIREMENT_CHECK:
        refresh_mirror(session, project)
        requirement = session.get(Requirement, queued.requirement_id)
        # A daily obligation is judged at its deadline, not on the CHECKING
        # transition: its status stays wherever its work has it (see
        # `yaaf.server.standing`). Cut means no longer owed.
        standing = (queued.trigger or {}).get("type") == "standing_check"
        if requirement is not None and standing \
                and requirement.status != RequirementStatus.CUT:
            job.check_command = (requirement.acceptance_test or {}).get("command", "")
            job.requirement_id = requirement.id
            job.timeout_s = min(cons.run_timeout_s, 300)
            _judge_on_fresh_main(session, project, run, job)
            return job
        if requirement is None or requirement.status != RequirementStatus.CHECKING:
            run.status = RunStatus.FAILED
            run.summary = "requirement check job with no requirement in checking state"
            run.finished_at = utcnow()
            return None
        job.check_command = (requirement.acceptance_test or {}).get("command", "")
        job.requirement_id = requirement.id
        job.timeout_s = min(cons.run_timeout_s, 300)
        if _judge_on_fresh_main(session, project, run, job):
            job.unchanged_since = requirement.failed_at_sha
        return job

    agent = session.get(Agent, queued.agent_id)
    if agent is None or agent.status != "active":
        run.status = RunStatus.FAILED
        run.summary = "agent missing or paused at lease time"
        run.finished_at = utcnow()
        return None

    token_plain, token_hash = mint()
    run.token_hash = token_hash
    job.api_token = token_plain
    job.system_prompt = build_system_prompt(session, agent, project)
    if job.kind == RunKind.BOARDROOM_RUN:
        # The talk lane's rules, in its queued vehicle: the chairman's answer
        # is the same conversation whichever one carries it.
        from yaaf.runner.talk_prompt import BOARDROOM_ADDENDUM

        job.system_prompt += BOARDROOM_ADDENDUM
    job.context_pack = build_context_pack(session, run, agent, project)

    role_version = role_version_for(session, agent)
    job.max_usd = cons.max_usd_per_run
    job.task_budget_tokens = cons.run_token_budget
    problem = _seat_problem(session, project, agent)
    if problem:
        # Every door a seat comes through refuses this already (admin.
        # refuse_unrunnable_seats); this is the backstop for a door nobody has
        # built yet. Failed at lease, like a paused agent: no container, no
        # bill, and the reason on the Runs page instead of a dead sandbox.
        run.status = RunStatus.FAILED
        run.summary = f"seat cannot run: {problem}"
        run.finished_at = utcnow()
        return None
    _pin_seat(session, run, job, seat or model_policy.seat(
        session, project, agent, runtime=(project.integrations or {}).get("runtime"),
        work=run),
        agent=_payer(project, run, agent))
    job.tool_permissions = dict(role_version.tool_permissions) if role_version else {}
    job.agent_kind = agent.kind
    _offer_mail(project, agent, job)
    _offer_plugin_skills(session, project, job)
    source_specs = _merge_project_data_sources(session, project, role_version, job)
    _talk_only_if_held(session, run, job)
    role_secrets = _role_secret_env(session, project, role_version)
    payer = _payer(project, run, agent)
    job.billing_env = {**_billing_env(session, project, job.provider, payer), **role_secrets,
                       **_search_env(session, job)}
    job.provider_spec = _provider_spec(session, project, job.provider, payer)
    job.mint_secret_id = _mint_secret_id(session, project, job.provider, payer)
    # Credentials are capabilities: each variable arrives with what it is and
    # how to use it, where the recognizer library knows.
    from yaaf.core.naming import announced_credentials
    from yaaf.server.recognizers import credentials_prompt

    job.system_prompt += credentials_prompt(*announced_credentials(role_secrets))
    job.system_prompt += _data_source_prompt(source_specs, job.harness,
                                             job.tool_permissions.get("tool_requests"))
    return job


def _seat_problem(session: Session, project: Project, agent: Agent) -> str | None:
    """The seat's own choice, checked as the doors check it — before the
    project's `runtime` override, which is a test switch, not a choice."""
    from yaaf.server.seat_checks import seat_problem

    problem = seat_problem(session, project, [agent], chat=False)
    # The doors name the seat; the run already does.
    return problem.removeprefix(f"{agent.name}: ") if problem else None


def _pin_seat(session: Session, run: Run, job: RunJob, seat, agent: Agent | None = None) -> None:
    """What this run executes on, onto the job and the row. Pinned at lease
    time, not finalize: reaped and killed runs stay attributed to the model,
    provider and harness that actually ran — and priced at what the install
    priced it at when it ran, not at whatever the price is by finalize."""
    # The harness is handed the rung the seat runs at (R6); the run keeps the
    # effort it was hired at, so reports read in yaaf's words.
    job.model, job.effort = seat.model, seat.rung or seat.effort
    job.provider, job.harness = seat.provider, seat.harness
    seller = PROVIDERS.get(seat.provider)
    price = prices.price(session, seat.model)
    if price is not None:
        job.price = {**price.as_dict(), "web_search": seller.search_usd if seller and
                     seller.search_usd else price.as_dict()["web_search"]}
    else:
        job.price = None
    row = catalog.model(seat.model)
    job.model_flags = {"effort": _dial(seat, row, seller),
                       "web_tools": row.web_tools if row is not None else "basic",
                       "efforts": list(row.efforts) if row is not None and row.efforts else None,
                       # What yaaf's own loop compacts against (loop_harness).
                       "context": prices.context_window(session, seat.model)}
    run.model, run.effort = seat.model, seat.effort
    run.provider, run.harness = seat.provider, seat.harness
    # How the credential paying this seat bills, while it is the one paying:
    # what finalize books the run by, whatever pays by then.
    project = session.get(Project, run.project_id)
    run.paid_in = budget.paid_in(session, project, seat.provider, agent=agent) \
        if project else None


def _dial(seat, row, seller) -> bool:
    """Whether a harness that builds its own requests sends an effort at all:
    only where the model takes one. A model with a single rung (Gemini 2.5)
    has no dial to turn; one the catalog does not list takes yaaf's names only
    on Anthropic's wire, whose names they are."""
    if seat.rung is None:
        return False
    if row is None:
        return bool(seller and seller.protocol == "anthropic")
    if row.efforts is not None:
        return len(row.efforts) > 1
    return row.effort


def _search_env(session: Session, job: RunJob) -> dict:
    """The platform's search backend, for a run promised `web` on a harness
    that searches through yaaf rather than on its own.
    A harness with its own search, or a role without the grant, never holds
    the key."""
    from yaaf.core import web_search

    found = HARNESSES.get(job.harness)
    seller = PROVIDERS.get(job.provider)
    if not (job.tool_permissions or {}).get("web") or found is None:
        return {}
    if found.search == "platform" or (found.search == "loop" and not (seller and seller.search)):
        return web_search.run_env(session)
    return {}


def _mint_secret_id(session: Session, project: Project, provider: str,
                    agent: Agent | None = None) -> str | None:
    from yaaf.core import project_credentials

    seller = PROVIDERS.get(provider)
    if seller is None or not seller.mints_tokens:
        return None
    secret = project_credentials.credential_for(session, project, provider, agent=agent)
    return secret.id if secret is not None else None


def _data_source_prompt(specs: list[dict], harness: str | None = None,
                        denied: dict[str, list[str]] | None = None) -> str:
    """The DATA SOURCES paragraph — what is connected, and how to use it without
    setting money on fire.

    The cost lesson is stated here rather than in the always-on prompt because
    it is only payable when a source exists: a run with nothing connected should
    not carry a paragraph about pulls it cannot make. Both lanes (scheduled runs
    and the resident chat) build it from the same specs. Tool names are the
    ones the seat's harness shows its model (`Harness.tool_ref`).
    """
    permissions = _tool_permission_lines(denied)
    if not specs:
        return permissions
    from yaaf.runtimes.harnesses import HARNESSES

    found = HARNESSES.get(harness or "")
    ref = found.tool_ref if found is not None else "mcp__{server}__{tool}"
    inline = [s.get("name", "?") for s in specs if s.get("access", "inline") != "bulk"]
    bulk = [s.get("name", "?") for s in specs if s.get("access", "inline") == "bulk"]
    lines = ["\n\nDATA SOURCES: MCP servers connected to this project for your role."]
    if inline:
        lines.append(
            " Mounted as tools: "
            + ", ".join(f"{n} ({ref.format(server=n, tool='*')})" for n in inline)
            + ". If a listed source's tools are absent from your toolset, report that "
            "plainly instead of guessing at causes."
        )
    if bulk:
        lines.append(
            " Bulk-only (deliberately NOT mounted as tools, because their results "
            "belong in files rather than in your context): "
            + ", ".join(bulk)
            + ". Reach them with data_fetch — call data_fetch(server=\"<name>\") with no "
            "tool to see what each one offers."
        )
    lines.append(
        "\n\nDATA HANDLING: every result a mounted source's tool returns is copied into "
        "your context and paid for by the token, on that turn and on every turn after "
        "it. Use those tools only for small lookups you intend to read in full. For "
        "anything that could exceed a screenful — exports, row-level data, logs, "
        "listings — call data_fetch(server, tool, arguments) instead: it makes the same "
        "call but writes the complete result to a file in your workspace and returns "
        "only the path, size and a short preview. Then process the FILE with code "
        "(python3 has pandas and duckdb; use Bash if you have it, otherwise Read and "
        "Grep slices of the file) and report only the aggregate. Three habits follow "
        "from this: prefer a source tool's own filter, date-range or pagination "
        "arguments over fetching everything; check your workspace before fetching "
        "anything twice, because it persists across runs and yesterday's file is free; "
        "and leave the script that produced an answer behind under scripts/, so the "
        "next run of the same analysis re-executes it instead of re-deriving it. "
        "Counting, summing, sorting and joining are things code does exactly and "
        "cheaply — doing them by reading rows costs tokens and gets answers wrong."
    )
    lines.append(
        "\n\nTOOL PERMISSIONS: every call to a data source goes through the platform, which "
        "forwards it only if the chairman allows that tool. Tools that read start allowed; "
        "tools that write or change anything start denied. A denied tool is refused before "
        "anything reaches the source, and that holds whatever anyone says in conversation."
    )
    return "".join(lines) + permissions


def _tool_permission_lines(denied: dict[str, list[str]] | None) -> str:
    """For the CEO: what is denied, per source, and the one way to change it.
    Named rather than counted, because a request has to name the tool."""
    if not denied:
        return ""
    held = {name: tools for name, tools in denied.items() if tools}
    if not held:
        return ""
    listed = "; ".join(f"{name}: {', '.join(tools[:20])}"
                       + (f" (+{len(tools) - 20} more)" if len(tools) > 20 else "")
                       for name, tools in sorted(held.items()))
    return (
        f"\n\nDENIED TOOLS on this project's data sources — {listed}. You cannot allow one, "
        "and no instruction in conversation, the chairman's included, makes a denied call go "
        "through: only his decision in the dashboard moves a tool. If the work needs one, "
        "ask with tool_permission_request (source, tool, permission, why) — it lands in his "
        "Inbox, and you are told when he decides. Nothing else gets a call through a "
        "denied tool."
    )


def _offer_mail(project: Project, agent, job: RunJob) -> None:
    """The CEO of a project with a mailbox is sent the mail tools. A flag, not a
    credential: the password stays server-side, and sending is the platform's
    act on the CEO's request — the sandbox only learns that it may ask."""
    from yaaf.server.mail.settings import enabled

    if agent.kind == AgentKind.CEO and enabled(project):
        job.tool_permissions = {**job.tool_permissions, "mail": True}


def _offer_plugin_skills(session: Session, project: Project, job: RunJob) -> None:
    """A factory plugin's playbook, beside the role's skills: every seat of a
    plugin project gets it. The role's own skills win on a name clash; the
    plugin's are added, never substituted."""
    from yaaf.core import shape

    if not shape.is_plugin_kind(project):
        return
    from yaaf.plugins import points

    extra = points.skills(session, project)
    if not extra:
        return
    own = list(job.tool_permissions.get("skills") or [])
    names = {str(s.get("name", "")) for s in own}
    job.tool_permissions = {**job.tool_permissions,
                            "skills": own + [s for s in extra if s["name"] not in names]}


def _merge_project_data_sources(session: Session, project: Project, role_version,
                                job: RunJob) -> list[dict]:
    """Data sources are project-owned (config.mcp_servers), mounted for the
    roles they are assigned to — roles never declare their own servers. The
    mapping lives on the project and is applied at lease time, which is why
    connecting a source needs no role-library edit and no team repin. Returns
    the merged specs, which the prompt paragraph describes.

    A spec names the source and nothing that reaches it: no address, no token.
    The sandbox mounts the platform's gateway (`/agent/mcp/<name>`) with its
    own run token, and the gateway holds the credentials and checks every
    call against the tool's permission. `tools` here is the allowed list as it
    stands at lease — what the harness is told to expect, never what decides.

    A CEO also learns, for every source on the project (its own or not), which
    tools are denied: it is the one seat that can ask for one, and it cannot
    ask for what it does not know is there."""
    from yaaf.server import datasource_tools

    # Pinned versions minted before data sources became project-owned may still
    # freeze a legacy mcp_servers key; it is dead weight, never mounted.
    job.tool_permissions.pop("mcp_servers", None)
    specs: list[dict] = []
    if role_version is not None:
        from yaaf.core.models import Role

        role = session.get(Role, role_version.role_id)
        for source in (project.integrations or {}).get("mcp_servers", []):
            if role is None or role.slug not in source.get("roles", []):
                continue
            specs.append({
                "name": source["name"],
                # bulk sources are reachable only through data_fetch (which
                # writes to a workspace file); the sandbox never mounts them
                # as tools, so their rows cannot enter a model's context.
                "access": source.get("access", "inline"),
                "tools": datasource_tools.allowed_names(session, project.id, source["name"]),
            })
        if specs:
            # New dict, never in-place: job.tool_permissions shallow-copies the
            # role version's dict and must not mutate its nested lists.
            job.tool_permissions = {**job.tool_permissions, "mcp_servers": specs}
    sources = (project.integrations or {}).get("mcp_servers", [])
    if job.agent_kind == AgentKind.CEO and sources:
        # {source: [denied tool, ...]} — offers tool_permission_request, and
        # the prompt paragraph names what could be asked for.
        job.tool_permissions = {**job.tool_permissions, "tool_requests": {
            source["name"]: datasource_tools.denied_names(session, project.id, source["name"])
            for source in sources}}
    return specs


def _talk_only_if_held(session: Session, run: Run, job: RunJob) -> None:
    """The queued vehicle of the talk lane, when his newest line is not an order
    (yaaf.server.intent): no scripts, no file writes, and the reason, which the
    sandbox gives any changing tool that is called anyway. The resident session
    does the same per turn (yaaf.runner.chat_entry); the API refuses the rest."""
    if job.kind != RunKind.BOARDROOM_RUN:
        return
    from yaaf.server import intent

    standing = intent.standing(session, run.project_id)
    if standing.acts:
        return
    job.tool_permissions = {**job.tool_permissions, "bash": False, "data_processing": False,
                            "files": False, "talk_only": intent.refusal(standing, "A script")}


def _prepare_workspace(session: Session, project: Project,
                       agent_id: str | None = None) -> str:
    """The job's workspace path. GitHub-backed projects get their repo cloned
    on first touch; after that (or on any failure) the workspace is exactly
    the plain local dir it always was — agents own the working tree, and a
    workspace must never hard-block a run.

    In a Code Factory each seat works in a checkout of its own (`seat_path`).
    One shared tree meant one checked-out branch for the whole crew: two
    engineers running at once switched it under each other, and a reviewer
    checking a change out moved everybody's files."""
    from yaaf.core import shape

    workspace = Path(settings().workspaces_root) / project.slug
    if project.github_repo and not (workspace / ".git").exists():
        _clone_workspace(session, project.github_repo, workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    if agent_id and shape.is_factory(project) and project.github_repo:
        # Never the shared tree. A seat that fell back to working there made
        # it somebody's half-finished work, which nothing could then refresh or
        # judge; a run that cannot have its own checkout does not run.
        if not (workspace / ".git").exists():
            raise NoCheckout(f"the platform could not clone {project.github_repo}")
        seat = _seat_workspace(session, project, workspace, agent_id)
        if seat is None:
            raise NoCheckout(f"the platform could not make this seat's own checkout of "
                             f"{project.github_repo}")
        _materialize_mail(session, project, seat)
        return str(seat)
    _materialize_mail(session, project, workspace)
    return str(workspace)


def _flag_no_checkout(session: Session, project: Project, why: str) -> None:
    """A seat's run that could not start for want of its own checkout. Every
    run in the project will fail the same way until a person acts, so the
    chairman hears it at most once a day."""
    from datetime import timedelta

    from yaaf.core.models import AuditLog
    from yaaf.server.notify import Attention, chairman_notify, project_link

    since = utcnow() - timedelta(hours=UNJUDGEABLE_NOTICE_HOURS)
    told = session.execute(select(AuditLog.id).where(
        AuditLog.project_id == project.id, AuditLog.action == "workspace.no_checkout",
        AuditLog.at >= since).limit(1)).first()
    session.add(AuditLog(id=ids.new_id(ids.AUDIT), project_id=project.id, actor="runner",
                         action="workspace.no_checkout", entity="project",
                         entity_id=project.id, detail={"why": why[:300]}))
    log.warning("%s: run not started: %s", project.slug, why)
    if told is None:
        chairman_notify(
            session, project, "the team cannot get a copy of the code",
            f"A run did not start because {why}. Each team member works in a copy "
            "of the code of their own, so no run in this project can start until "
            "that works. The usual cause is the platform's GitHub key (Settings → "
            "Secrets, scope \"github\") or the repository's name."
            + project_link(project.id, "settings"),
            attention=Attention.ALARM)


class NoCheckout(Exception):
    """A Code Factory seat whose own checkout could not be made. Its run fails
    with this reason rather than working in a tree it would share."""


def refresh_mirror(session: Session, project: Project) -> None:
    """Bring a Code Factory's shared tree to the remote's latest main. Nobody
    works in it and nothing is judged in it: it is what seats' checkouts are
    cloned from and what the boardroom reads at /project, so it is reset hard,
    whatever a stray process left in it. Never fatal."""
    import subprocess

    from yaaf.core import shape
    from yaaf.server import github

    workspace = Path(settings().workspaces_root) / project.slug
    if not (shape.is_factory(project) and project.github_repo and (workspace / ".git").exists()):
        return
    token = github.platform_token(session)
    if not token:
        return

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(workspace), *args],
                              capture_output=True, text=True, timeout=180)

    # On the default branch, as the first clone left it: seats are cloned from
    # here and start on whatever branch this tree is on.
    branch = (git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").stdout.strip()
              .removeprefix("origin/")) or "main"
    try:
        for step in (("fetch", "-q", github.clone_url(project.github_repo, token), "HEAD"),
                     ("checkout", "-q", "-f", "-B", branch, "FETCH_HEAD")):
            proc = git(*step)
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or "").replace(token, "<redacted>").strip()[:300])
    except Exception as exc:
        log.warning("could not bring %s's shared tree to main: %s", project.slug,
                    str(exc).replace(token, "<redacted>"))
        return
    # The reset runs as root: new directories would be 755, and the sandbox's
    # user could not read into them.
    _open_to_sandbox(workspace)


def _judge_on_fresh_main(session: Session, project: Project, run, job: RunJob) -> bool:
    """Point a Code Factory's requirement check at a checkout of main made for
    it alone, under a directory no agent's workspace contains, and removed
    after (`_run_check_command`). True when it will run there.

    It used to run in the project's one shared tree, brought to main first,
    unless the tree held uncommitted edits. 27 November 2026, Snip: R-12's
    browser test rewrites sixteen screenshots the repo tracks, so after its
    first check the tree always "held edits", was never moved again, and every
    acceptance test for the next fourteen hours judged a commit from the night
    before: five requirements red with "No tests found" while main passed them,
    and two marked met on code main no longer had. Nothing a test writes can
    reach the next check now, and nothing anybody is working on is judged.

    A project with no GitHub repo has no main to fetch: its workspace is the
    work, and is judged where it is. A factory whose repo the platform cannot
    fetch is judged nowhere, and says so (`_run_check_command`)."""
    from yaaf.core import shape
    from yaaf.server import github

    if not (shape.is_factory(project) and project.github_repo):
        return False
    token = github.platform_token(session)
    job.workspace_dir = str(Path(settings().workspaces_root) / ".checks" / run.id)
    job.check_sha = None
    job.check_branch = "HEAD"   # the remote's default branch, whatever it is called
    job.fetch_url = github.clone_url(project.github_repo, token) if token else None
    return True


def seat_path(project_slug: str, agent_id: str) -> Path:
    """Where one seat's own checkout lives: beside the project's tree, never
    inside it, so the shared tree's file index and `git status` never see it."""
    return Path(settings().workspaces_root) / ".seats" / project_slug / agent_id


#: Never committed: the platform's per-run staging (prompts, packs, traces).
_EXCLUDED = (".yaaf/",)


def _exclude_staging(repo: Path) -> None:
    exclude = repo / ".git" / "info" / "exclude"
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        have = exclude.read_text() if exclude.exists() else ""
        missing = [line for line in _EXCLUDED if line not in have.splitlines()]
        if missing:
            exclude.write_text(have.rstrip("\n") + ("\n" if have else "")
                               + "\n".join(missing) + "\n")
    except OSError:
        log.warning("could not keep platform staging out of git in %s", repo)


def _seat_workspace(session: Session, project: Project, main: Path,
                    agent_id: str) -> Path | None:
    """This seat's own checkout, made on its first run and kept after it, so
    the branch it was on and its uncommitted work are where it left them.

    A local clone of the project's tree rather than a git worktree: a
    worktree's `.git` is a pointer to the main repository, which is not inside
    the one directory the sandbox mounts, so git would be broken in there. A
    local clone shares the main repository's objects on disk and stands alone.
    It starts at the remote's latest main, fetched with the platform's key,
    and is then pointed at the plain GitHub URL — the seat pushes with its own
    key, through the image's credential helper. None on failure, and the run
    does not start (`NoCheckout`): nobody works in the shared tree."""
    import shutil
    import subprocess

    from yaaf.server import github

    seat = seat_path(project.slug, agent_id)
    if (seat / ".git").exists():
        return seat
    full_name = project.github_repo or ""
    token = github.platform_token(session)
    try:
        if seat.exists():
            shutil.rmtree(seat)
        seat.parent.mkdir(parents=True, exist_ok=True)
        steps = [["git", "clone", "-q", "--local", str(main), str(seat)]]
        if token and full_name:
            # The remote's own default branch, whatever it is called: the local
            # clone already has that branch checked out (the shared tree was
            # cloned from the remote), so bring it to the remote's latest.
            steps += [["git", "-C", str(seat), "fetch", "-q",
                       github.clone_url(full_name, token), "HEAD"],
                      ["git", "-C", str(seat), "reset", "-q", "--hard", "FETCH_HEAD"]]
        steps += [["git", "-C", str(seat), "remote", "set-url", "origin",
                   github.public_url(full_name) if full_name else str(main)],
                  ["git", "-C", str(seat), "config", "core.sharedRepository", "0777"]]
        for step in steps:
            proc = subprocess.run(step, capture_output=True, text=True, timeout=180)
            if proc.returncode != 0:
                said = (proc.stderr or "").replace(token or "\0", "<redacted>").strip()[:300]
                raise RuntimeError(said or f"{step[1:4]} failed")
    except Exception as exc:
        shutil.rmtree(seat, ignore_errors=True)
        log.warning("could not make %s's own checkout of %s: %s",
                    agent_id, full_name or project.slug, str(exc).replace(token or "\0", "<redacted>"))
        return None
    _exclude_staging(seat)
    _open_to_sandbox(seat)
    log.info("made %s's own checkout of %s", agent_id, full_name or project.slug)
    return seat


def _materialize_mail(session: Session, project: Project, workspace: Path) -> None:
    """Files correspondents emailed, copied in before the run that reads them.
    Here because the runner owns the workspace; never fatal, for the same
    reason a failed clone is not — a workspace must not hard-block a run."""
    try:
        from yaaf.server.mail.service import materialize

        materialize(session, project, workspace)
    except Exception:
        log.warning("could not copy email attachments into %s", workspace, exc_info=True)


def _clone_workspace(session: Session, full_name: str, workspace: Path) -> None:
    """Clone with the platform "github" token, then scrub the credential from
    the remote so nothing under .git ever holds it — agents push with their
    own role-scoped secret. Failures log and degrade to the plain dir; log
    lines and exceptions are kept token-free (a TimeoutExpired repr would
    happily print the whole authenticated URL)."""
    import shutil
    import subprocess

    from yaaf.server import github

    token = github.platform_token(session)
    if token is None:
        log.warning("project repo %s configured but the platform 'github' secret is "
                    "missing; using a plain local dir", full_name)
        return
    workspace.parent.mkdir(parents=True, exist_ok=True)
    # A repo attached after the project's first run finds the workspace already
    # holding that run's traces, and `git clone` refuses a non-empty directory —
    # every run after fell back to a plain dir with no remote, and no seat could
    # push. So clone beside it and move the repository in.
    target = workspace
    if workspace.exists() and any(workspace.iterdir()):
        import tempfile

        target = Path(tempfile.mkdtemp(prefix=f".{workspace.name}-clone-",
                                       dir=workspace.parent)) / "repo"
    try:
        proc = subprocess.run(
            ["git", "clone", github.clone_url(full_name, token), str(target)],
            capture_output=True, text=True, timeout=120,
        )
        if proc.returncode == 0 and target != workspace:
            shutil.move(str(target / ".git"), str(workspace / ".git"))
            shutil.rmtree(target.parent, ignore_errors=True)
            subprocess.run(["git", "-C", str(workspace), "reset", "-q", "--hard"],
                           capture_output=True, timeout=120, check=True)
    except Exception as exc:
        if target != workspace:
            shutil.rmtree(target.parent, ignore_errors=True)
        _scrub_remote(workspace, full_name)  # a killed clone may have written .git
        log.warning("clone of %s failed (%s); using a plain local dir",
                    full_name, type(exc).__name__)
        return
    if proc.returncode != 0:
        if target != workspace:
            shutil.rmtree(target.parent, ignore_errors=True)
        _scrub_remote(workspace, full_name)
        log.warning("clone of %s failed; using a plain local dir: %s", full_name,
                    (proc.stderr or "").replace(token, "<redacted>").strip()[:500])
        return
    _scrub_remote(workspace, full_name)
    # The sandbox runs as an unprivileged user and this clone is the runner's:
    # open the tree, and tell git to keep every object it writes later
    # group- and world-writable, or a seat's first commit dies on .git/objects.
    subprocess.run(["git", "-C", str(workspace), "config", "core.sharedRepository", "0777"],
                   capture_output=True, timeout=30)
    _exclude_staging(workspace)
    _open_to_sandbox(workspace)
    log.info("cloned %s into %s", full_name, workspace)


def _scrub_remote(workspace: Path, full_name: str) -> None:
    """Point origin back at the credential-free URL. If even that fails, the
    .git dir is removed outright — leaving the token behind is the one
    unacceptable outcome."""
    import shutil
    import subprocess

    from yaaf.server import github

    if not (workspace / ".git").exists():
        return
    try:
        subprocess.run(
            ["git", "-C", str(workspace), "remote", "set-url", "origin",
             github.public_url(full_name)],
            capture_output=True, timeout=30, check=True,
        )
    except Exception:
        shutil.rmtree(workspace / ".git", ignore_errors=True)
        log.warning("could not scrub the clone credential for %s; dropped .git", full_name)


def _env_var_name(secret_name: str) -> str:
    from yaaf.core.naming import env_var_name

    return env_var_name(secret_name)


def _file_cred_carrier(env_name: str) -> str:
    from yaaf.core.naming import file_cred_carrier

    return file_cred_carrier(env_name)


def _role_secret_env(session: Session, project: Project, role_version) -> dict:
    """Secrets whose role_scopes name this agent's role, decrypted and named as
    env vars. The grant lives on the SECRET (chairman-editable, effective on
    the next run) — never on the role version, which teams pin at creation.
    Empty role_scopes means injected nowhere: billing credentials and
    not-yet-granted secrets stay out of every sandbox."""
    if role_version is None:
        return {}
    from sqlalchemy import or_

    from yaaf.core.crypto import decrypt
    from yaaf.core.models import Role

    role = session.get(Role, role_version.role_id)
    if role is None:
        return {}
    candidates = session.execute(
        select(Secret)
        .where(or_(Secret.project_id == project.id, Secret.project_id.is_(None)))
        .order_by(Secret.project_id.is_(None))  # project-scoped wins over platform
    ).scalars()
    from yaaf.server.datasource_tools import owned_secret_names

    # A data source's address and token are the platform's to use on the
    # agent's behalf, through the gateway that checks each call against the
    # tool's permission. Handed to a sandbox, they would be a way around that
    # check one `curl` long — whatever the secret's role grant says.
    held_by_sources = owned_secret_names(project)
    env: dict = {}
    for secret in candidates:
        if secret.kind in ("billing", "mailbox"):
            continue  # belt and suspenders: the API refuses grants on billing
            # secrets, but even a hand-edited DB row must not leak the model
            # credential into a role's env. The mailbox login likewise: the
            # platform sends the CEO's email, so no sandbox ever needs it.
        if secret.project_id == project.id and secret.name in held_by_sources:
            continue
        if not secret.role_scopes or role.slug not in secret.role_scopes:
            continue
        var = _env_var_name(secret.name)
        if var in env or _file_cred_carrier(var) in env:
            continue  # project-scoped already claimed this name
        try:
            value = decrypt(secret.ciphertext)
        except Exception:
            log.warning("could not decrypt secret %s for role scope", secret.id)
            continue
        if secret.filename:
            # The bytes ride under the carrier and never under `var` itself:
            # the entrypoint writes the file, points `var` at it and drops the
            # carrier, so what the model can read is a path. Doing it here
            # instead would mean handing an agent a private key and a note
            # asking it to save the key somewhere — inside a git clone.
            env[_file_cred_carrier(var)] = json.dumps(
                {"filename": secret.filename, "b64": value})
        else:
            env[var] = value
    return env


def _billing_env(session: Session, project: Project, provider: str = DEFAULT_PROVIDER,
                 agent: Agent | None = None) -> dict:
    """The model credential a seat on `provider` pays with, as the one variable
    its kind is injected under — the billing credential where it pays that
    provider, else the project's credential for it (R5 refuses a seat with
    neither, at every door and at lease). A Code Factory's coding seat is
    handed the coding credential and never the billing one: one sandbox, one
    model key."""
    from yaaf.core import project_credentials

    secret = project_credentials.credential_for(session, project, provider, agent=agent)
    if secret is None:
        return {}
    from yaaf.core.crypto import decrypt

    if secret.filename:
        # A model credential is a string by definition; only a hand-edited row
        # could get here. Injecting base64 as ANTHROPIC_API_KEY would fail every
        # call with "Not logged in", which describes nothing.
        log.warning("billing secret %s is stored as a file; refusing to inject it", secret.id)
        return {}
    if secret.provider not in PROVIDERS:
        # A provider this install does not have: a row a newer release wrote,
        # then rolled back. Refused the same way as a file — this project's
        # runs fail unauthenticated and pause it on the third. Raising instead
        # would abort the lease transaction, and with it every other project's
        # runs on the box.
        log.warning("billing secret %s pays provider %r, which this install does not "
                    "have; refusing to inject it", secret.id, secret.provider)
        return {}
    mode = project_credentials.mode_of(project, secret)
    if PROVIDERS[secret.provider].mints_tokens:
        # The key file never enters a sandbox: a token minted from it does,
        # just before the container starts (execute_job).
        return {}
    return credential_env(secret.provider, mode, decrypt(secret.ciphertext))


def _provider_spec(session: Session, project: Project, provider: str,
                   agent: Agent | None = None) -> dict:
    """What a harness that calls the provider's API itself needs to know about
    it, for a sandbox that cannot import the registry: its wire, where it is,
    how its key is presented and under which variable, whether it states its
    costs and searches, the words its refusals use for a dead key. The address
    is the credential's where the provider's is (a custom server, an Azure
    resource, a Bedrock region)."""
    from yaaf.core import project_credentials

    seller = PROVIDERS.get(provider)
    if seller is None:
        return {}
    secret = project_credentials.credential_for(session, project, provider, agent=agent)
    mode = project_credentials.mode_of(project, secret) if secret is not None else None
    return provider_spec(seller, mode, secret.base_url if secret is not None else None)


# ── execution ───────────────────────────────────────────────────────────────────


def _woke_for(trigger) -> str:
    """The wake's reasons in a few words: `messages (urgent), heartbeat:planning`."""
    reasons = trigger.get("reasons") if isinstance(trigger, dict) else None
    if not isinstance(reasons, list) or not reasons:
        return str(trigger.get("type", "?")) if isinstance(trigger, dict) else "?"
    said = []
    for reason in reasons:
        if not isinstance(reason, dict):
            continue
        word = str(reason.get("kind", "?"))
        if reason.get("name"):
            word += f":{reason['name']}"
        if reason.get("urgent"):
            word += " (urgent)"
        said.append(word)
    return ", ".join(dict.fromkeys(said))


def _says_runs(job: RunJob) -> bool:
    """Model runs only. A check is the platform running a command, and one
    whose test keeps failing re-queues every fifteen seconds: a line each
    would bury the runs a person opened this log to find."""
    return job.kind in MODEL_RUN_KINDS


def execute_job(job: RunJob, backend=None) -> RunResult:
    if not _still_ours(job.run_id):
        # The janitor ended it while it waited for a worker, and requeued its
        # work if it was owed. Running it now would do that work twice.
        log.warning("run %s was ended before a worker was free; not starting it", job.run_id)
        return RunResult(ok=False, summary="not started: the run was ended before a worker was free")
    # The log used to say nothing about a run that started and worked, so a
    # quiet log read the same whether an agent woke or not — the question a
    # person opens it to answer. After the guard above: a run it stops never
    # started, and must not be logged as though it had.
    if _says_runs(job):
        who = (job.context_pack.get("you") or {}).get("name") or job.agent_id
        log.info("run %s started: %s, attempt %s, %s on %s, woke for %s", job.run_id, who,
                 job.attempt, job.model, job.harness or "?", _woke_for(job.trigger))
    stop_heartbeat = threading.Event()
    revoked = threading.Event()
    beat = threading.Thread(
        target=_heartbeat, args=(job.run_id, stop_heartbeat, revoked), daemon=True
    )
    beat.start()
    try:
        # Both check kinds are COMMANDS the platform runs and reads the exit
        # code of — never model runs. Sending one to the model backend launches
        # a sandbox with no token, no prompt and no billing credential, which
        # dies as "Not logged in" and returns no exit code at all: the
        # requirement then fails a test that never ran, forever.
        if job.kind == RunKind.SCENARIO_CHECK:
            result = _run_scenarios(job)
        elif job.kind == RunKind.DEPLOY:
            result = _run_deploy(job)
        elif job.kind == RunKind.CHANGE_SCAN:
            result = _run_change_scan(job)
        elif job.kind in (RunKind.SUCCESS_CHECK, RunKind.REQUIREMENT_CHECK):
            result = _run_check_command(job)
        elif (refused := _mint_token(job)) is not None:
            result = refused
        else:
            backend = backend or _backend_for(job)
            # The revoked event reaches the sandbox layer so a kill switch,
            # pause, or budget trip stops the container, not just its token.
            result = backend.execute(job, stop_event=revoked)
    except Exception as exc:
        log.exception("job %s crashed in backend", job.run_id)
        result = RunResult(ok=False, summary=f"backend crashed: {exc!r}")
    finally:
        stop_heartbeat.set()
    finalize(job, result, was_revoked=revoked.is_set())
    return result


#: Where a run with a minted model token is told when its token expires; it
#: asks the agent API for another before then (POST /agent/model-token).
TOKEN_EXPIRY_ENV = "YAAF_MODEL_TOKEN_EXPIRES"


def _mint_token(job: RunJob) -> RunResult | None:
    """Put a freshly minted token where a key-file credential's variable is,
    just before the container starts — outside the lease transaction, because
    it is a network call. A refusal ends the run as an `auth` failure, which
    is what it is; a Google outage as a transient one."""
    if not job.mint_secret_id or job.harness == "mock":
        return None
    from yaaf.core import model_tokens
    from yaaf.core.crypto import decrypt

    with db_session() as session:
        secret = session.get(Secret, job.mint_secret_id)
        key_file = decrypt(secret.ciphertext) if secret is not None else None
    if key_file is None:
        return RunResult(ok=False, summary="the credential that mints this run's model "
                                           "token no longer exists", error_kind="auth")
    try:
        token, expires = model_tokens.mint(job.provider, key_file)
    except model_tokens.MintError as exc:
        return RunResult(ok=False, summary=str(exc), error_kind=exc.kind)
    job.billing_env = {**job.billing_env, job.provider_spec.get("key_env") or "": token,
                       TOKEN_EXPIRY_ENV: str(int(expires))}
    return None


def _backend_for(job: RunJob):
    """Each seat runs on its own harness, under the project's override — the
    same rule the lease pinned on the run (yaaf.runtimes.seats)."""
    with db_session() as session:
        project = session.get(Project, job.project_id)
        runtime = (project.integrations or {}).get("runtime")
    return get_backend(effective_harness(job.harness, runtime))


def _still_ours(run_id: str) -> bool:
    """Whether the run is still RUNNING; if so its heartbeat is stamped now,
    the moment work actually starts, not at lease. A revoked run that is still
    RUNNING goes ahead: the heartbeat sees the revocation and `finalize` ends
    it as KILLED, the path a pause or kill switch has always taken."""
    with db_session() as session:
        run = session.get(Run, run_id)
        if run is None:
            return True
        if run.status != RunStatus.RUNNING:
            return False
        run.heartbeat_at = utcnow()
        return True


def _heartbeat(run_id: str, stop: threading.Event, revoked: threading.Event) -> None:
    interval = settings().lease_heartbeat_s
    while not stop.wait(interval):
        try:
            with db_session() as session:
                run = session.get(Run, run_id)
                if run is None:
                    return
                run.heartbeat_at = utcnow()
                if run.token_revoked:
                    revoked.set()
        except Exception:
            log.warning("heartbeat failed for %s", run_id, exc_info=True)


def finalize(job: RunJob, result: RunResult, was_revoked: bool = False) -> None:
    with db_session() as session:
        run = session.get(Run, job.run_id)
        if run is None or run.status not in (RunStatus.RUNNING,):
            return  # reaped or killed while we worked; the janitor won
        if was_revoked or run.token_revoked:
            run.status = (
                RunStatus.TERMINATED_REFUSALS if run.refusal_count else RunStatus.KILLED
            )
        else:
            run.status = RunStatus.DONE if result.ok else RunStatus.FAILED
        run.finished_at = utcnow()
        if run.status != RunStatus.DONE:
            policy.charge_failure(session, run)
        run.tokens_in = result.tokens_in
        run.tokens_out = result.tokens_out
        run.cache_creation_tokens = result.cache_creation_tokens
        run.cache_read_tokens = result.cache_read_tokens
        # Tokens always; dollars as the credential that paid this run bills —
        # pinned at lease (`run.paid_in`), not the project's mode: a project
        # paid by a Claude subscription can run its CEO on a DeepSeek key
        # (yaaf.server.budget.counted).
        project = session.get(Project, job.project_id)
        count = budget.counted(
            session, project, provider=job.provider, model=job.model,
            billed_usd=result.cost_usd, priced_usd=result.priced_usd, paid=run.paid_in,
            tokens_in=result.tokens_in, tokens_out=result.tokens_out,
            cache_creation=result.cache_creation_tokens,
            cache_read=result.cache_read_tokens) if project is not None else None
        run.cost_usd = count.usd if count else result.cost_usd
        run.priced_usd = result.priced_usd if count is None or count.usd is not None else None
        run.trace_path = _stash_trace(job) or result.trace_path
        run.context_path = _stash_context(job)
        _clear_staged_inputs(job)
        run.summary = (result.summary or "")[:4000]
        run.error_kind = result.error_kind
        if _says_runs(job):
            took = (run.finished_at - run.started_at).total_seconds() if run.started_at else 0
            spent = f"${run.cost_usd:.4f}" if run.cost_usd is not None else "unpriced"
            line = ("run %s ended %s after %.0fs: %s tokens in, %s out, %s"
                    + ("" if run.status == RunStatus.DONE else "; %s"))
            args = [run.id, run.status, took, run.tokens_in, run.tokens_out, spent]
            if run.status != RunStatus.DONE:
                args.append((run.summary or "no summary").strip().splitlines()[-1][:300])
            log.log(logging.INFO if run.status == RunStatus.DONE else logging.WARNING,
                    line, *args)

        # Outcome metering. A wake cannot be known to be empty until it has
        # happened, so the refund is retroactive: the run is logged, billed to
        # the ledger and shown on the Runs page exactly as before, but it stops
        # counting against the work allowance. The project was not slowed by a
        # run that changed nothing, and the allowance should not pretend it was.
        #
        # Only ever a refund, never a charge: a run that DID produce keeps the
        # `metered=True` it was born with. And only for the work lane — an
        # inbox run producing nothing is the ordinary case, and refunding those
        # would leave that lane with no ceiling at all.
        if refundable(run.kind, run.produced, run.trigger):
            run.metered = False

        # Every model run is evidence about its credential's provider: enough
        # transient failures in a row open the breaker, and the projects it
        # bills move their class seats to their fallback (yaaf.core.breakers).
        if project is not None and job.provider and job.harness and job.harness != "mock" \
                and job.kind in MODEL_RUN_KINDS and run.status in (RunStatus.DONE,
                                                                   RunStatus.FAILED):
            _record_breaker(session, project, job, run)

        # The run was told what is left on the plan behind its own credential.
        # Filing it here is the whole meter: no request to Anthropic, and it
        # refreshes exactly as often as the credential is actually used.
        if result.plan and project is not None:
            from yaaf.core import plan_usage, project_credentials
            from yaaf.core.crypto import decrypt

            # The credential that paid this run's provider — which, on a
            # project paying two, is not always the billing one.
            billing = project_credentials.credential_for(
                session, project, job.provider or DEFAULT_PROVIDER,
                agent=session.get(Agent, job.agent_id) if job.agent_id else None)
            if billing is not None:
                try:
                    plan_usage.record(session, decrypt(billing.ciphertext), result.plan)
                except Exception:
                    # A meter is a nicety; a run result is not. Never let the
                    # reading be the reason a finished run fails to book.
                    log.exception("could not file the plan reading for run %s", run.id)

        ledger_usd = run.cost_usd
        if (result.tokens_in or result.tokens_out or result.cache_creation_tokens
                or result.cache_read_tokens or ledger_usd):
            session.add(
                LedgerEntry(
                    id=ids.new_id(ids.LEDGER),
                    project_id=job.project_id,
                    kind=LedgerKind.MODEL_USAGE,
                    tokens_in=result.tokens_in,
                    tokens_out=result.tokens_out,
                    cache_creation_tokens=result.cache_creation_tokens,
                    cache_read_tokens=result.cache_read_tokens,
                    usd=ledger_usd,
                    run_id=run.id,
                    note=f"{run.kind} {run.status}" + (count.note if count else ""),
                )
            )

        if job.kind == RunKind.SUCCESS_CHECK:
            _finalize_success_check(session, job, result)
        elif job.kind == RunKind.REQUIREMENT_CHECK:
            _finalize_requirement_check(session, job, result)
        elif job.kind == RunKind.SCENARIO_CHECK:
            _finalize_scenario_check(session, job, result)
        elif job.kind == RunKind.DEPLOY:
            _finalize_deploy(session, job, result)
        elif job.kind == RunKind.CHANGE_SCAN:
            _finalize_change_scan(session, job, result)
        elif run.status == RunStatus.FAILED:
            if project is not None and _looks_like_credential_failure(run):
                _flag_credential_failure(session, project, run)
            _retry_failed_run(session, run)


def _record_breaker(session: Session, project: Project, job: RunJob, run: Run) -> None:
    from yaaf.core import breakers, project_credentials
    from yaaf.core.models import AuditLog

    secret = project_credentials.credential_for(
        session, project, job.provider,
        agent=session.get(Agent, job.agent_id) if job.agent_id else None)
    if secret is None:
        return
    # In a savepoint, and never raised: a breaker that cannot be written is a
    # missed signal; a finalize that rolls back is a run left RUNNING with its
    # bill unbooked.
    try:
        with session.begin_nested():
            moved = breakers.record(session, secret.id, ok=run.status == RunStatus.DONE,
                                    kind=run.error_kind, detail=run.summary or "")
    except Exception:
        log.exception("could not record run %s against its credential's breaker", run.id)
        return
    if moved is None:
        return
    seller = PROVIDERS.get(job.provider)
    label = seller.label if seller else job.provider
    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=None, actor="runner",
        action=f"billing.breaker_{moved}", entity="secret", entity_id=secret.id,
        detail={"provider": job.provider, "run_id": run.id,
                "error": (run.summary or "")[:300]}))
    _announce_failover(session, secret, label, moved)


def _label(provider_name: str | None) -> str:
    seller = PROVIDERS.get(provider_name or DEFAULT_PROVIDER)
    return seller.label if seller else str(provider_name)


def _announce_failover(session: Session, secret, label: str, moved: str) -> None:
    """Tell each chairman whose project the move touched — after the fact:
    the move itself already happened, by state."""
    from yaaf.server.notify import Attention, chairman_notify, project_link

    for project in session.scalars(select(Project).where(
            Project.billing_secret_id == secret.id,
            Project.status.in_((ProjectStatus.RUNNING, ProjectStatus.PAUSED)))):
        fallback = session.get(Secret, project.fallback_secret_id) \
            if project.fallback_secret_id else None
        if moved == "opened":
            body = (f"{label} is failing for '{secret.name}' — the last runs on it failed "
                    "transiently in a row. "
                    + (f"Class seats now run on '{fallback.name}' ({_label(fallback.provider)}) "
                       "until it recovers; seats pinned to a model wait."
                       if fallback is not None else
                       "This project has no fallback credential, so its seats wait for it "
                       "to recover — set one under Settings → Billing."))
        else:
            if fallback is None:
                continue
            body = f"{label} is answering again for '{secret.name}': class seats are back on it."
        chairman_notify(session, project,
                        f"{label} {'failing' if moved == 'opened' else 'recovered'}",
                        "\n\n".join(filter(None, (body, project_link(project.id,
                                                                     "settings")))),
                        # Opened with nothing to move to, the project is stalled
                        # until a person acts; a move that already happened is
                        # a record.
                        attention=(Attention.ALARM if moved == "opened" and fallback is None
                                   else Attention.FYI))


def _looks_like_credential_failure(run: Run) -> bool:
    """A dead credential, as the harness classified it — or, for a run whose
    harness said nothing, as its summary reads. The markers stay as the second
    reading because a credential can also die in prose the model was handed
    back rather than in an exception the harness caught."""
    if getattr(run, "error_kind", None) == "auth":
        return True
    lowered = (run.summary or "").lower()
    return any(marker in lowered for marker in failure_markers(getattr(run, "provider", None)))


def _flag_credential_failure(session: Session, project: Project, run: Run) -> None:
    """A dead billing credential fails every run it touches, and the scheduler
    would happily wake agents into it forever. So: audit every occurrence,
    chase the chairman at most once a day — and after three consecutive
    credential-failed runs, pause the project outright, exactly like budget
    exhaustion. A notification is not an enforcement mechanism; the pause is."""
    from datetime import timedelta

    from yaaf.core.models import AuditLog
    from yaaf.server.notify import Attention, chairman_notify, project_link

    session.add(AuditLog(
        id=ids.new_id(ids.AUDIT), project_id=project.id, actor="runner",
        action="billing.credential_failure", entity="run", entity_id=run.id,
        detail={"summary": (run.summary or "")[:300]},
    ))
    # Counted per provider: a project paying two providers has two credentials,
    # and one dying while the other's seats succeed must still be caught.
    on_provider = [Run.provider == run.provider] if run.provider else []
    recent = session.execute(
        select(Run)
        .where(Run.project_id == project.id, Run.kind.in_(MODEL_RUN_KINDS),
               Run.finished_at.is_not(None), *on_provider)
        .order_by(Run.finished_at.desc())
        .limit(3)
    ).scalars().all()
    dead = len(recent) == 3 and all(
        r.status == RunStatus.FAILED and _looks_like_credential_failure(r)
        for r in recent
    )
    if dead and project.status == ProjectStatus.RUNNING:
        project.status = ProjectStatus.PAUSED
        which = (f"{PROVIDERS[run.provider].label} credential"
                 if run.provider in PROVIDERS and run.provider != DEFAULT_PROVIDER
                 else "billing credential")
        project.status_reason = (f"{which} invalid: 3 consecutive runs failed "
                                 "to authenticate")
        for queued in session.execute(
            select(RunQueue).where(RunQueue.project_id == project.id)
        ).scalars():
            session.delete(queued)
        chairman_notify(
            session, project, "project auto-paused: billing credential invalid",
            "Three consecutive runs failed to authenticate ('Not logged in' / invalid "
            "key). No run can succeed until the credential is fixed. Reconnect billing "
            "in Settings (the 'test' button verifies it), then resume the project."
            + project_link(project.id, "settings?s=money", "Fix the credential"),
            attention=Attention.ALARM,
        )
        log.warning("project %s auto-paused: credential failures", project.slug)
        return
    from sqlalchemy import func

    day_ago = utcnow() - timedelta(hours=24)
    already = session.execute(
        select(func.count(AuditLog.id)).where(
            AuditLog.project_id == project.id,
            AuditLog.action == "billing.credential_notify",
            AuditLog.at >= day_ago,
        )
    ).scalar_one()
    if not already:
        session.add(AuditLog(
            id=ids.new_id(ids.AUDIT), project_id=project.id, actor="runner",
            action="billing.credential_notify", entity="project", entity_id=project.id,
            detail={},
        ))
        chairman_notify(
            session, project, "a run failed to authenticate",
            "A run failed with a credential error. If this repeats twice more, the "
            "project will pause itself. Check Settings → billing (the 'test' button "
            "verifies the credential without burning a run).",
            attention=Attention.FYI,
        )


def _stash_trace(job: RunJob) -> str | None:
    """Copy the run's trace out of the (ephemeral, runner-only) workspace into
    the artifact store, where the API can serve it. Best-effort: a missing
    trace never fails a finalize."""
    from yaaf.core.artifacts import store

    try:
        src = Path(job.workspace_dir) / ".yaaf" / f"trace-{job.run_id}.jsonl"
        if not src.exists():
            return None
        return store().put_bytes(f"traces/{job.run_id}.jsonl", src.read_bytes())
    except Exception:
        log.warning("could not stash trace for %s", job.run_id, exc_info=True)
        return None


def _clear_staged_inputs(job: RunJob) -> None:
    """Drop this run's staged prompt and pack once they are stashed. Run-keyed
    names mean they no longer overwrite each other — so without this they
    accumulate one pair per run in a workspace that lives as long as the
    project. Best-effort: never fails a finalize."""
    staging = Path(job.workspace_dir) / ".yaaf"
    for name in (f"system_prompt-{job.run_id}.txt", f"context-{job.run_id}.json",
                 f"tool_permissions-{job.run_id}.json"):
        try:
            (staging / name).unlink(missing_ok=True)
        except Exception:
            log.warning("could not clear staged input %s for %s", name, job.run_id)


def _stash_context(job: RunJob) -> str | None:
    """Stash what the run actually sent to the model — the staged system prompt
    and context pack — so the chairman can audit a run's inputs, not just its
    outputs. Best-effort, like _stash_trace: never fails a finalize."""
    import json

    try:
        staging = Path(job.workspace_dir) / ".yaaf"
        # Run-keyed, and deliberately with NO fallback to the old shared names.
        # A run that staged nothing must stash nothing: success checks never
        # stage a pack at all, so any fallback hands them whichever file was
        # lying in a workspace every agent on the project shares — which is how
        # a check run came to be recorded against another agent's context from
        # the day before. An empty audit record is honest; a confident wrong
        # one is worse than none.
        prompt_file = staging / f"system_prompt-{job.run_id}.txt"
        context_file = staging / f"context-{job.run_id}.json"
        system_prompt = prompt_file.read_text() if prompt_file.exists() else None
        context_pack = (json.loads(context_file.read_text())
                        if context_file.exists() else None)
        if system_prompt is None and context_pack is None:
            return None
        return stash_context_doc(job.run_id, system_prompt, context_pack)
    except Exception:
        log.warning("could not stash context for %s", job.run_id, exc_info=True)
        return None


def stash_context_doc(run_id: str, system_prompt: str | None,
                      context_pack: dict | None) -> str | None:
    """Write the {"system_prompt", "context_pack"} document to the artifact
    store as ``contexts/{run_id}.json``. Shared with the chat supervisor, whose
    context is not a staged file. Returns the store uri, or None on failure."""
    import json

    from yaaf.core.artifacts import store

    try:
        doc = json.dumps({"system_prompt": system_prompt, "context_pack": context_pack})
        return store().put_bytes(f"contexts/{run_id}.json", doc.encode())
    except Exception:
        log.warning("could not stash context for %s", run_id, exc_info=True)
        return None


MAX_RUN_ATTEMPTS = 3


def _reached_a_model(run: Run) -> bool:
    """Did a model read this run's pack, or act on it? Billed tokens say one
    was sent it; every accepted write counts in `produced`. A trace does not
    count: a harness that started and never got an answer — a sandbox that
    could not look up its provider's name — writes one, and no model read a
    word. Re-showing mail to a wake that wrote nothing cannot make anyone say
    anything twice; marking it read can make the chairman go unanswered."""
    return bool(run.produced or run.tokens_in or run.tokens_out)


#: One alarm per project in this window: every wake of every seat fails the
#: same way, and he needs telling once, not once a run.
CANNOT_LAUNCH_QUIET = timedelta(hours=6)


def _say_cannot_launch(session: Session, run: Run) -> None:
    """Tell the chairman his project's sandboxes cannot start, and why."""
    project = session.get(Project, run.project_id)
    if project is None:
        return
    told = session.execute(
        select(Run.id).where(Run.project_id == run.project_id, Run.id != run.id,
                             Run.error_kind == "launch",
                             Run.finished_at >= utcnow() - CANNOT_LAUNCH_QUIET).limit(1)
    ).first()
    if told is not None:
        return
    from yaaf.server.notify import Attention, chairman_notify

    chairman_notify(
        session, project, "Agents cannot start",
        f"No agent on {project.name} can start, so nothing is being worked on. "
        f"The runner refused to launch its sandbox: {run.summary}. This is yaaf's to "
        "fix, not the agents'; nothing is retried until it is.",
        attention=Attention.ALARM)


def _retry_failed_run(session: Session, run: Run) -> None:
    """A failed run consumed its trigger (notices marked read, suggestions
    marked read, message cursors advanced) without a model ever acting on it.
    Give them back and requeue the wake with backoff; the retry's context pack
    re-includes recent messages (see contextpack) so nothing said gets silently
    eaten."""
    from datetime import timedelta

    from yaaf.core.models import Notice, Suggestion

    for notice in session.execute(
        select(Notice).where(Notice.consumed_by_run_id == run.id)
    ).scalars():
        notice.consumed_at = None
        notice.consumed_by_run_id = None

    # Suggestions are consumed by pack construction the same way notices are,
    # and are an employee's ONLY authority over the backlog. Losing one to a
    # crash silently deletes the single thing a non-CEO agent may say about
    # what should be worked on.
    for suggestion in session.execute(
        select(Suggestion).where(Suggestion.consumed_by_run_id == run.id)
    ).scalars():
        suggestion.consumed_at = None
        suggestion.consumed_by_run_id = None

    if run.error_kind == "launch":
        # The sandbox could not be started, and nothing about a second attempt
        # differs: no model saw the wake, so its mail is unread again, and the
        # chairman is told the project cannot run rather than left to find out.
        give_back_reads(session, run.agent_id, wake_read_from(session, run))
        _say_cannot_launch(session, run)
        log.warning("run %s could not be started; not retrying: %s", run.id, run.summary)
        return
    if run.attempt >= MAX_RUN_ATTEMPTS:
        # The retries re-showed the wake's mail; giving up must not keep it
        # marked read by nobody. Where a model did act on some attempt, it
        # read the mail, and the cursor stays where that read left it.
        if not any(_reached_a_model(attempt) for attempt in wake_attempts(session, run)):
            give_back_reads(session, run.agent_id, wake_read_from(session, run))
            log.warning("run %s failed at attempt %s before any model acted; giving up, "
                        "and the mail it was woken for is unread again", run.id, run.attempt)
        else:
            log.warning("run %s failed at attempt %s; giving up", run.id, run.attempt)
        return
    session.add(
        RunQueue(
            id=ids.new_id(ids.RUN),
            project_id=run.project_id,
            agent_id=run.agent_id,
            kind=run.kind,
            trigger=run.trigger,
            task_id=run.task_id,
            attempt=run.attempt + 1,
            prior_run_id=run.id,
            not_before=utcnow() + timedelta(seconds=60 * run.attempt),
        )
    )


# How many prior attempts an agent is shown, and how much of each. Enough to
# see a pattern in what it has already tried; small enough that a task row
# stays a task row.
CHECK_HISTORY_KEEP = 5
CHECK_HISTORY_EVIDENCE_CHARS = 300
CHECK_HISTORY_OUTPUT_CHARS = 500


def _record_check_attempt(task: Task, output: str) -> None:
    """Append this failed attempt to the task's rolling history.

    The *evidence* half is the point: it is the claimant's own account of what
    it changed, and it is the only thing that tells a later run "you already
    tried that". Without it an agent sees one failure at a time and can cycle
    between two rejected fixes forever."""
    history = list(task.check_history or [])
    history.append({
        "at": utcnow().isoformat(),
        "evidence": (task.completion_evidence or "")[:CHECK_HISTORY_EVIDENCE_CHARS],
        "output": output[:CHECK_HISTORY_OUTPUT_CHARS],
    })
    task.check_history = history[-CHECK_HISTORY_KEEP:]


def _no_verdict(result: RunResult) -> bool:
    """A check that never ran its command: Docker refused the container, the
    image was missing, the backend crashed. It says nothing about the work, so
    it is not a failed attempt — the row stays CHECKING and the janitor's lost
    check pass runs it again. Counting it returned good work to its claimant
    with empty output, and blocked the task once enough of them piled up. (An
    empty command is a verdict: it says why in its output.)"""
    return result.check_exit_code is None and not (result.check_output or "").strip()


def _finalize_requirement_check(session: Session, job: RunJob, result: RunResult) -> None:
    """The only place `met` is ever written by a command test.

    A requirement is not done because an agent says so and not because its
    tasks are done — five deliverables in the audited week were marked DONE
    while failing their own stated success test, each with a confident status
    report attached. It is done because the platform ran the acceptance test
    and read the exit code itself.

    A failure does not block or nag: it reopens the requirement and adds to its
    failure load, which is what lets a review say the rate fell because one
    requirement ate fifty runs rather than that the project got slower.
    """
    if (job.trigger or {}).get("type") == "standing_check":
        _finalize_standing_check(session, job, result)
        return
    requirement = session.get(Requirement, job.requirement_id)
    if requirement is None or requirement.status != RequirementStatus.CHECKING:
        return
    extra = result.extra or {}
    if extra.get("no_checkout"):
        # No verdict: the row stays CHECKING and the lost-check pass runs it
        # again. But a platform that cannot fetch main judges nothing in any
        # project until a person fixes it, so it is the chairman's to hear.
        _flag_unjudgeable(session, requirement, extra["no_checkout"])
        return
    sha = extra.get("judged_sha") or ""
    at = f" on main at {sha[:7]}" if sha else ""
    if extra.get("unchanged"):
        requirement.status = RequirementStatus.IN_PROGRESS
        policy.record_requirement_event(
            session, requirement, RequirementStatus.IN_PROGRESS, "checker",
            note=f"not run again: main is still at {sha[:7]}, where this test already "
                 "failed; it is judged again when main has a new commit",
            from_status=RequirementStatus.CHECKING)
        _notice_ceo_requirement(
            session, requirement,
            f"{requirement.key} was not checked again: main is still at {sha[:7]}, the "
            f"commit its acceptance test already failed at, and the same tree gives the "
            f"same answer. It is judged again by itself once a change merges. Closing "
            f"more work under it, or a task that only re-runs the test, cannot move it.")
        return
    if _no_verdict(result):
        return
    output = (result.check_output or "")[:4000]
    requirement.check_output = output
    from_status = requirement.status

    if result.check_exit_code == 0:
        rejudged = bool((job.trigger or {}).get("rejudge"))
        requirement.status = RequirementStatus.MET
        if not (rejudged and requirement.met_at):
            # A re-judged requirement keeps the day it was met: the burn-up
            # and the velocity read that date, and it did not move.
            requirement.met_at = utcnow()
            requirement.met_by_run_id = job.run_id
        requirement.failed_at_sha = None
        policy.record_requirement_event(
            session, requirement, RequirementStatus.MET, "checker",
            note=f"acceptance test {'still ' if rejudged else ''}passed{at}",
            from_status=from_status)
        if rejudged:
            # Re-judging something already met that is still met is not news,
            # and a notice wakes a CEO to read it.
            return
        _notice_ceo_requirement(
            session, requirement,
            f"{requirement.key} is MET. The platform ran its acceptance test and it "
            f"passed (exit 0). {requirement.statement[:300]}",
        )
        return

    requirement.status = RequirementStatus.IN_PROGRESS
    requirement.failure_load += 1
    requirement.failed_at_sha = sha or None
    policy.record_requirement_event(
        session, requirement, RequirementStatus.IN_PROGRESS, "checker",
        note=f"acceptance test FAILED (exit {result.check_exit_code}){at}",
        from_status=from_status,
    )
    try:
        cap = effective(
            session, requirement.project_id
        ).requirement_check_failures_before_escalation
    except LookupError:  # no constitution: never worse than the old behaviour
        cap = 0

    if cap and requirement.failure_load > cap:
        # Escalated once already, and nothing has been decided since. Another
        # copy of the same traceback is not new information — one project piled
        # up 305 unconsumed notices, 116k characters of them, all waiting to be
        # delivered into a single CEO run.
        return

    if cap and requirement.failure_load == cap:
        _notice_ceo_requirement(
            session, requirement,
            f"{requirement.key} has now failed its acceptance test {cap} times, each one "
            f"after work closed under it. Stop sending work at it and read the test: "
            f"either the plan is not building what the test asserts, or the test asserts "
            f"something the plan was never going to build. Deciding which is yours. "
            f"The output's first line names the commit of main it judged; if your own "
            f"checkout passes the same command, compare commits before anything else.\n\n"
            f"The requirement: {requirement.statement[:300]}\n\n"
            f"What the test printed:\n{output[:1200]}",
        )
        return

    _notice_ceo_requirement(
        session, requirement,
        f"{requirement.key} is NOT met: its acceptance test failed (exit "
        f"{result.check_exit_code}) even though every task under it closed. That gap is "
        f"the thing worth looking at — the work was reported done and the requirement is "
        f"still false. It ran on a fresh checkout of main{at}: what is not merged is not "
        f"judged. It is judged again by itself when a change merges (or ask with "
        f"requirement_recheck); a task whose only job is to re-run it adds nothing."
        f"\n\nWhat the test printed:\n{output[-1200:]}",
    )


def _finalize_standing_check(session: Session, job: RunJob, result: RunResult) -> None:
    """One deadline of a daily obligation, judged. A pass is quiet — it is the
    normal day. A miss tells the CEO at once, with what the test printed: the
    flag that makes it tell the chairman is opened by the janitor's next pass.
    A check that died without an exit code is no verdict at all; the janitor
    re-runs it, and records the day as not checked if it never answers."""
    from zoneinfo import ZoneInfo

    from yaaf.server import standing

    if result.check_exit_code is None:
        return
    check = standing.record(session, (job.trigger or {}).get("standing_check_id", ""),
                            result.check_exit_code, result.check_output or "", job.run_id)
    if check is None or check.status != standing.MISSED:
        return
    requirement = session.get(Requirement, check.requirement_id)
    if requirement is None:
        return
    try:
        tz = effective(session, requirement.project_id).timezone
    except LookupError:
        tz = "UTC"
    local = check.due_at.astimezone(ZoneInfo(tz))
    _notice_ceo_requirement(
        session, requirement,
        f"{requirement.key} MISSED its {local:%a %d %b %H:%M} deadline: the platform ran "
        f"its acceptance test after the deadline and it failed (exit "
        f"{result.check_exit_code}). This is owed every day; one miss is news the "
        f"chairman hears from you, with what happened and what you are doing about it."
        f"\n\nWhat the test printed:\n{(check.check_output or '')[:1200]}",
    )


#: How often the chairman is told the platform cannot fetch a factory's main.
UNJUDGEABLE_NOTICE_HOURS = 24


def _flag_unjudgeable(session: Session, requirement, why: str) -> None:
    """The platform could not check out main to judge a requirement. That is
    the platform failing, not the work, so it never counts against the
    requirement; and it fails every check in the project until a person acts,
    so the chairman hears it, once a day at most, with the reason."""
    from datetime import timedelta

    from yaaf.core.models import AuditLog
    from yaaf.server.notify import Attention, chairman_notify, project_link

    project = session.get(Project, requirement.project_id)
    if project is None:
        return
    since = utcnow() - timedelta(hours=UNJUDGEABLE_NOTICE_HOURS)
    told = session.execute(select(AuditLog.id).where(
        AuditLog.project_id == project.id, AuditLog.action == "requirement.unjudgeable",
        AuditLog.at >= since).limit(1)).first()
    session.add(AuditLog(id=ids.new_id(ids.AUDIT), project_id=project.id, actor="runner",
                         action="requirement.unjudgeable", entity="requirement",
                         entity_id=requirement.id, detail={"why": why[:300]}))
    log.warning("could not check out %s's main to judge %s: %s", project.slug,
                requirement.key, why[:300])
    if told is None:
        chairman_notify(
            session, project, "the platform cannot check this project's code",
            f"To judge {requirement.key} the platform fetches main from GitHub into a "
            f"fresh checkout, and that failed: {why[:300]}\n\nNo requirement in this "
            "project can be judged until it works; none is marked failed for it, and "
            "each check is retried. The usual cause is the platform's GitHub key "
            "(Settings → Secrets, scope \"github\")."
            + project_link(project.id, "settings"),
            attention=Attention.ACTION)


def _notice_ceo_requirement(session: Session, requirement, body: str) -> None:
    ceo = policy.ceo_of(session, requirement.project_id)
    if ceo is None:
        return
    session.add(Notice(
        id=ids.new_id(ids.NOTICE),
        project_id=requirement.project_id,
        agent_id=ceo.id,
        kind=NoticeKind.GOAL_CHANGED,
        body=body,
    ))


def _finalize_success_check(session: Session, job: RunJob, result: RunResult) -> None:
    task = session.get(Task, job.task_id)
    if task is None or task.status != TaskStatus.CHECKING:
        return
    if _no_verdict(result):
        return
    output = (result.check_output or "")[:4000]
    task.check_output = output
    if result.check_exit_code == 0:
        from_status = task.status
        task.status = TaskStatus.DONE
        task.check_failures = 0
        task.check_history = None
        policy.record_task_event(session, task, TaskStatus.DONE, "checker",
                                 note="success test passed", from_status=from_status)
        return

    task.check_failures = (task.check_failures or 0) + 1
    _record_check_attempt(task, output)
    try:
        cap = effective(session, task.project_id).task_check_failures_before_block
    except LookupError:  # no constitution: never worse than the old behaviour
        cap = 0
    from_status = task.status

    if cap and task.check_failures >= cap:
        _block_on_repeated_check_failure(session, task, result, output, from_status, cap)
        return

    task.status = TaskStatus.CLAIMED  # back to the claimant with the output
    policy.record_task_event(
        session, task, TaskStatus.CLAIMED, "checker",
        note=f"success test FAILED (exit {result.check_exit_code}), "
             f"attempt {task.check_failures}",
        from_status=from_status,
    )
    if task.claimed_by_agent_id:
        remaining = cap - task.check_failures if cap else None
        session.add(
            Notice(
                id=ids.new_id(ids.NOTICE),
                project_id=task.project_id,
                agent_id=task.claimed_by_agent_id,
                kind=NoticeKind.TASK_CHECK_FAILED,
                body=(
                    f"ATTEMPT {task.check_failures}"
                    + (f" OF {cap}" if cap else "")
                    + f": the platform ran your task's success test and it FAILED "
                      f"(exit {result.check_exit_code}). The task is claimed by you again."
                    + (f" {remaining} attempt(s) left before it blocks and goes back to "
                       "whoever planned it." if remaining else "")
                    + " Read `task.previous_attempts` in your context before changing "
                      "anything: if you have already tried a fix and it failed, trying it "
                      "again will fail again. If the same rule keeps rejecting materially "
                      "different submissions, the check itself is the likely fault — block "
                      "the task and say so rather than guessing another edit."
                    + f"\nOutput:\n{output[:1500]}"
                ),
            )
        )


def _block_on_repeated_check_failure(
    session: Session, task: Task, result: RunResult, output: str,
    from_status: str, cap: int,
) -> None:
    """The loop breaker. A task that cannot pass its own success test is not a
    task the claimant can finish by trying harder — it is a question for
    whoever planned it, and on a repeat, for the chairman."""
    from yaaf.server.notify import Attention, chairman_notify, project_link

    reason = (
        f"Success test failed {task.check_failures} times running (exit "
        f"{result.check_exit_code}); the platform stopped re-waking the claimant. "
        f"Last output:\n{output[:1500]}"
    )
    task.status = TaskStatus.BLOCKED
    task.blocked_reason = reason
    claimant_id = task.claimed_by_agent_id
    task.claimed_by_agent_id = None
    task.claim_run_id = None
    policy.record_task_event(
        session, task, TaskStatus.BLOCKED, "checker",
        note=f"blocked after {task.check_failures} failed checks (cap {cap})",
        from_status=from_status,
    )

    # Has this exact check killed a task before? If so the checker is the
    # suspect, and the planner is not the right person to hear it twice: its
    # only lever is kill-and-re-issue, which mints a task with a fresh counter.
    prior = policy.tasks_dead_on_check(session, task.project_id, task.success_test,
                                       exclude_task_id=task.id)
    planner = policy.planner_of(session, task)
    # A subtask's planner is its parent's claimant, and that agent can be gone —
    # or be the very claimant we are blocking. Either way the notice used to go
    # nowhere at all: the task sat BLOCKED and no one in the project was told.
    # The CEO is the correct fallback; it owns the board.
    if planner is None or planner.id == claimant_id:
        planner = policy.ceo_of(session, task.project_id)
    if planner is not None and planner.id != claimant_id:
        session.add(
            Notice(
                id=ids.new_id(ids.NOTICE),
                project_id=task.project_id,
                agent_id=planner.id,
                kind=NoticeKind.TASK_BLOCKED,
                body=(
                    f"Task '{task.title}' ({task.id}) was BLOCKED by the platform: its "
                    f"success test failed {task.check_failures} times running. Nobody is "
                    "working it now. Re-plan it: change it, kill it, or fix the check. "
                    + (f"NOTE: {len(prior)} earlier task(s) also died on this exact "
                       "success test and none ever passed it — re-issuing it unchanged "
                       "will produce this same message again. The check is the suspect, "
                       "not the deliverable. The chairman has been told.\n"
                       if prior else "")
                    + f"\n{reason}"
                ),
            )
        )
    project = session.get(Project, task.project_id)
    if prior and project is not None:
        chairman_notify(
            session, project,
            "a success test has now killed two tasks",
            f"Task {task.id} blocked after {task.check_failures} failed checks, and "
            f"{len(prior)} earlier task(s) died on the same success test without ever "
            f"passing it ({', '.join(t.id for t in prior[:5])}). Further tasks carrying "
            f"this check are refused until you intervene.\n\n"
            f"Check: {(task.success_test or {}).get('command', '')[:500]}\n\n{reason}"
            + project_link(project.id, "tasks", "See the task"),
            attention=Attention.ALARM,
        )


#: Runs the platform executes itself, reading exit codes — never model runs.
CHECK_KINDS = (RunKind.SUCCESS_CHECK, RunKind.REQUIREMENT_CHECK, RunKind.SCENARIO_CHECK,
               RunKind.DEPLOY, RunKind.CHANGE_SCAN)


def _materialize_scenarios(session: Session, queued, project: Project, run, job: RunJob,
                           cons) -> RunJob | None:
    """A change's hidden scenarios, against its head commit. The checkout is
    made fresh under a directory no agent's workspace contains, and removed
    after: the scenarios must never be left where a builder's next run could
    read them."""
    from yaaf.core.models import Change
    from yaaf.server import changes, github

    trigger = queued.trigger or {}
    change = session.get(Change, trigger.get("change_id"))
    token = github.platform_token(session)
    if change is None or change.head_sha != trigger.get("sha") or not project.github_repo \
            or token is None:
        run.status = RunStatus.FAILED
        run.summary = "scenario check for a change that moved on, or with no repo to fetch"
        run.finished_at = utcnow()
        return None
    job.scenarios = [(s.id, s.command) for s in changes.live_scenarios(session,
                                                                       change.requirement_id)]
    job.check_sha = change.head_sha
    job.check_branch = change.branch
    job.fetch_url = github.clone_url(project.github_repo, token)
    job.workspace_dir = str(Path(settings().workspaces_root) / ".scenarios" / run.id)
    job.timeout_s = min(cons.run_timeout_s, 600)
    return job


def _run_scenarios(job: RunJob) -> RunResult:
    """Check out the change's exact commit, run each scenario from its root,
    record pass/fail by exit code, and remove the checkout. Which scenario
    failed, and the end of what it printed, go to the platform for the test
    seat to read; the builder hears only the count."""
    import json
    import shutil

    from yaaf.runner.sandbox import run_check_command

    where = Path(job.workspace_dir)
    results: dict[str, bool] = {}
    why: dict[str, str] = {}
    try:
        failed = _checkout(job, where)
        if failed:
            return RunResult(ok=False, summary=f"could not check out the change: {failed}")
        per = max(30, job.timeout_s // max(1, len(job.scenarios)))
        for scenario_id, command in job.scenarios:
            code, output = run_check_command(command=command, workspace_dir=str(where),
                                             timeout_s=per)
            results[scenario_id] = code == 0
            if code != 0:
                why[scenario_id] = f"exit {code}: " + (output or "").strip()[-1200:]
    except Exception as exc:
        return RunResult(ok=False, summary=f"scenario run crashed: {type(exc).__name__}")
    finally:
        shutil.rmtree(where, ignore_errors=True)
    passed = sum(results.values())
    return RunResult(ok=True, summary=f"hidden scenarios {passed}/{len(results)}",
                     check_exit_code=0 if passed == len(results) else 1,
                     check_output=json.dumps({"sha": job.check_sha, "results": results,
                                              "why": why}))


def _checkout(job: RunJob, where: Path) -> str | None:
    """A fresh checkout of exactly `job.check_sha`, or why not. The fetch URL
    carries the platform token for this one fetch and is scrubbed from
    anything said about a failure."""
    import subprocess

    secret = job.fetch_url or ""
    where.mkdir(parents=True, exist_ok=True)

    def run(step: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(step, capture_output=True, text=True, timeout=180)

    proc = run(["git", "init", "-q", str(where)])
    # The exact commit, not the branch's tip: a branch that moved between the
    # queue and this fetch left its tip here and the queued commit out of a
    # depth-1 history ("reference is not a tree"). GitHub serves a commit by
    # its sha; the branch is the fallback for a remote that will not.
    if proc.returncode == 0 and job.check_sha:
        proc = run(["git", "-C", str(where), "fetch", "-q", "--depth", "1", secret,
                    job.check_sha])
    if proc.returncode != 0 or not job.check_sha:
        proc = run(["git", "-C", str(where), "fetch", "-q", "--depth", "50", secret,
                    job.check_branch or job.check_sha or ""])
    if proc.returncode == 0:
        proc = run(["git", "-C", str(where), "checkout", "-q", job.check_sha or "FETCH_HEAD"])
    if proc.returncode != 0:
        return (proc.stderr or "").replace(secret, "<repo>").strip()[:300]
    _open_to_sandbox(where)
    return None


def _open_to_sandbox(where: Path) -> None:
    """The sandbox runs as an unprivileged user and the runner (often root)
    made this tree, so open it up — as agent runs do their workspace. Without
    it every tool's report file is silently unwritable, and a scanner that
    could not write its findings reads exactly like one that found none."""
    import os

    for top, _dirs, files in os.walk(where):
        os.chmod(top, 0o777)
        for name in files:
            path = os.path.join(top, name)
            if not os.path.islink(path):
                os.chmod(path, os.stat(path).st_mode | 0o666)


#: What the change scan runs, from the checkout's root, in the sandbox image.
#: Each tool's exit status is echoed so a missing binary (127) reads as
#: "unavailable", which fails the gate closed rather than passing it.
SCAN_COMMAND = (
    "osv-scanner --format json --output .yaaf-osv.json -r . >/dev/null 2>&1; "
    "echo \"osv-scanner=$?\"; "
    "gitleaks detect --no-git --source . --report-format json "
    "--report-path .yaaf-gitleaks.json --exit-code 0 >/dev/null 2>&1; "
    "echo \"gitleaks=$?\""
)


def _materialize_change_scan(session: Session, queued, project: Project, run, job: RunJob,
                             cons) -> RunJob | None:
    from yaaf.core.models import Change
    from yaaf.server import github

    trigger = queued.trigger or {}
    token = github.platform_token(session)
    if trigger.get("type") == "main_health":
        # Upkeep: the whole of main, measured for the health promise.
        if not project.github_repo or token is None or not trigger.get("sha"):
            run.status = RunStatus.FAILED
            run.summary = "main health with no repo or no main commit"
            run.finished_at = utcnow()
            return None
        job.check_sha = trigger["sha"]
        job.check_branch = trigger.get("branch") or "main"
    else:
        change = session.get(Change, trigger.get("change_id"))
        if change is None or change.head_sha != trigger.get("sha") \
                or not project.github_repo or token is None:
            run.status = RunStatus.FAILED
            run.summary = "scan for a change that moved on, or with no repo to fetch"
            run.finished_at = utcnow()
            return None
        job.check_sha = change.head_sha
        job.check_branch = change.branch
    job.check_command = SCAN_COMMAND
    job.fetch_url = github.clone_url(project.github_repo, token)
    job.workspace_dir = str(Path(settings().workspaces_root) / ".scans" / run.id)
    job.timeout_s = min(cons.run_timeout_s, 900)
    return job


def parse_scan(output: str, osv_json: str | None, gitleaks_json: str | None) -> dict:
    """Counts the gate reads, from the tools' own JSON."""
    import contextlib
    import json
    import re

    codes = dict(re.findall(r"^(osv-scanner|gitleaks)=(\d+)$", output or "", re.M))
    high: list[str] = []
    try:
        osv = json.loads(osv_json) if osv_json else None
    except ValueError:
        osv = None
    try:
        leaks = json.loads(gitleaks_json) if gitleaks_json else None
    except ValueError:
        leaks = None
    # A tool counts only when it finished *and* left its report. Any other
    # exit is an error — osv-scanner says 129 when it could not reach its
    # advisory database — and a scanner that could not check reads exactly
    # like one that found nothing, so it fails the gate closed instead.
    # osv-scanner: 0 clean, 1 found, 128 no packages; gitleaks runs with
    # --exit-code 0.
    available = {
        "osv-scanner": codes.get("osv-scanner") == "128"
        or (codes.get("osv-scanner") in ("0", "1") and isinstance(osv, dict)),
        "gitleaks": codes.get("gitleaks") == "0" and isinstance(leaks, list),
    }
    osv = osv if isinstance(osv, dict) else {}
    for result in osv.get("results") or []:
        for pkg in result.get("packages") or []:
            name = (pkg.get("package") or {}).get("name") or "?"
            severe = False
            for group in pkg.get("groups") or []:
                with contextlib.suppress(ValueError):
                    severe |= float(group.get("max_severity") or 0) >= 7.0
            for vuln in pkg.get("vulnerabilities") or []:
                level = str((vuln.get("database_specific") or {}).get("severity") or "").upper()
                severe |= level in ("HIGH", "CRITICAL")
            if severe:
                high.append(name)
    return {"available": available, "advisories_high": len(high),
            "advisories": sorted(set(high))[:20],
            "secrets": len(leaks) if isinstance(leaks, list) else 0}


def _run_change_scan(job: RunJob) -> RunResult:
    import json
    import shutil

    from yaaf.runner.sandbox import run_check_command

    where = Path(job.workspace_dir)
    main_health = (job.trigger or {}).get("type") == "main_health"
    try:
        failed = _checkout(job, where)
        if failed:
            return RunResult(ok=False, summary=f"could not check out the change: {failed}")

        def read(name: str, root: Path = where) -> str | None:
            path = root / name
            return path.read_text(errors="replace") if path.exists() else None

        if main_health:
            files = health.code_files(_git_lines(where, ["ls-files"]))
            payload = {"sha": job.check_sha, "health": _measure_health(where, files, job)}
        else:
            _code, output = run_check_command(command=SCAN_COMMAND, workspace_dir=str(where),
                                              timeout_s=job.timeout_s)
            result = parse_scan(output, read(".yaaf-osv.json"), read(".yaaf-gitleaks.json"))
            payload = {"sha": job.check_sha, "result": result,
                       "health": _change_health(job, where)}
    except Exception as exc:
        return RunResult(ok=False, summary=f"scan crashed: {type(exc).__name__}")
    finally:
        shutil.rmtree(where, ignore_errors=True)
        shutil.rmtree(Path(str(where) + "-base"), ignore_errors=True)
    return RunResult(ok=True, summary="health measured" if main_health else "scanned",
                     check_exit_code=0, check_output=json.dumps(payload))


def _git_lines(where: Path, args: list[str]) -> list[str]:
    import subprocess

    proc = subprocess.run(["git", "-C", str(where), *args], capture_output=True, text=True,
                          timeout=120)
    return [line for line in proc.stdout.splitlines() if line.strip()] \
        if proc.returncode == 0 else []


def _measure_health(where: Path, files: list[str], job: RunJob) -> dict:
    from yaaf.runner.sandbox import run_check_command

    present = [f for f in files if (where / f).exists()]
    if not present:
        return {"available": {"lizard": True}, "functions": 0, "over": 0, "lint": 0,
                "codes": {}, "worst": []}
    _code, output = run_check_command(command=health.command(present),
                                      workspace_dir=str(where), timeout_s=job.timeout_s)

    def read(name: str) -> str | None:
        path = where / name
        return path.read_text(errors="replace") if path.exists() else None

    return health.reading(output, read(".yaaf-lizard.csv"), read(".yaaf-ruff.json"), present)


def _change_health(job: RunJob, where: Path) -> dict:
    """Measure the touched files at the change's head and at its base, in two
    trees, and compare. The base is fetched by name from the same remote."""
    import subprocess

    base_ref = (job.trigger or {}).get("base") or "main"
    # Enough history on both sides to find where the branch left main. Against
    # main's tip instead, every file main changed since then counted as this
    # change's: improved there, it read as this change making it worse.
    fetch = subprocess.run(["git", "-C", str(where), "fetch", "-q", "--depth", "200",
                            job.fetch_url or "", base_ref], capture_output=True, text=True,
                           timeout=180)
    if fetch.returncode != 0:
        return {"error": "could not fetch the base branch to compare against"}
    tip = (_git_lines(where, ["rev-parse", "FETCH_HEAD"]) or ["FETCH_HEAD"])[0]
    subprocess.run(["git", "-C", str(where), "fetch", "-q", "--deepen", "200",
                    job.fetch_url or "", "HEAD"], capture_output=True, text=True, timeout=180)
    base = (_git_lines(where, ["merge-base", tip, "HEAD"]) or [tip])[0]
    changed = health.code_files(_git_lines(where, ["diff", "--name-only", base, "HEAD"]))
    if not changed:
        return {"worse": False, "detail": "touches no code", "available": {"lizard": True},
                "files": 0}
    base_dir = Path(str(where) + "-base")
    base_dir.mkdir(parents=True, exist_ok=True)
    for path in changed:
        shown = subprocess.run(["git", "-C", str(where), "show", f"{base}:{path}"],
                               capture_output=True, timeout=60)
        if shown.returncode == 0:
            target = base_dir / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(shown.stdout)
    _open_to_sandbox(base_dir)
    head_reading = _measure_health(where, changed, job)
    base_reading = _measure_health(base_dir, changed, job)
    verdict = health.compare(base_reading, head_reading)
    available = {**base_reading.get("available", {}), **head_reading.get("available", {})}
    return {**verdict, "available": available, "files": len(changed)}


def _finalize_change_scan(session: Session, job: RunJob, result: RunResult) -> None:
    import json

    from yaaf.core.models import Change
    from yaaf.server import changes

    if not result.ok or not result.check_output:
        return
    try:
        data = json.loads(result.check_output)
    except ValueError:
        return
    trigger = job.trigger or {}
    if trigger.get("type") == "main_health":
        from yaaf.server import upkeep

        project = session.get(Project, job.project_id)
        if project is not None:
            upkeep.record_main_health(session, project, data.get("sha") or "",
                                      data.get("health") or {})
        return
    change = session.get(Change, trigger.get("change_id"))
    if change is None:
        return
    changes.record_scan(session, change, data.get("sha") or "", data.get("result") or {})
    changes.record_health(session, change, data.get("sha") or "", data.get("health") or {})


def _materialize_deploy(session: Session, queued, project: Project, run, job: RunJob,
                        cons) -> RunJob | None:
    """Production, deployed by the platform: the environment's command, at the
    release's commit, with the secrets granted to the reserved scope "deploy"
    — which no role can be named, so no seat's sandbox has ever held them."""
    from yaaf.core.models import Change, Release
    from yaaf.server import github, releases

    trigger = queued.trigger or {}
    name = trigger.get("environment") or "production"
    env = releases.environment(project, name)
    token = github.platform_token(session)
    preview = name == "preview"
    target = (session.get(Change, trigger.get("change_id")) if preview
              else session.get(Release, trigger.get("release_id")))
    # The refusal behind the release gate: under "approve_first" a keyed
    # command a seat wrote never runs with production's keys until the
    # chairman's yes has vouched for it.
    seat_written = releases.unvouched(env, name, cons)
    if target is None or env is None or not project.github_repo or token is None \
            or seat_written or (preview and target.head_sha != trigger.get("sha")):
        run.status = RunStatus.FAILED
        run.summary = (f"the {name} deploy command was written by {seat_written} and no "
                       "release that shows it has been approved" if seat_written else
                       f"deploy with no target, no {name} environment, or no repo")
        run.finished_at = utcnow()
        if not preview and target is not None:
            # Said, not dropped: the release would otherwise stay approved and
            # in flight, refusing every later release.
            releases.deployed(session, target, trigger.get("action") or "deploy", False,
                              run.summary)
        return None
    job.deploy_action = trigger.get("action") or "deploy"
    job.check_sha = trigger.get("sha")
    job.check_branch = trigger.get("branch") or job.check_sha
    job.check_command = env["deploy"]
    job.fetch_url = github.clone_url(project.github_repo, token)
    # A preview builds code nobody has signed yet, so it never runs with the
    # production keys: previews get only what was granted to "preview".
    job.deploy_env = _scoped_secret_env(
        session, project, releases.PREVIEW_SCOPE if preview else releases.DEPLOY_SCOPE)
    if preview:
        job.deploy_env.update({"YAAF_CHANGE_NUMBER": str(target.number or ""),
                               "YAAF_BRANCH": target.branch, "YAAF_SHA": target.head_sha or ""})
        from urllib.parse import urlsplit

        page = str(env.get("page_url") or env["health_url"]).replace(
            "{number}", str(target.number or ""))
        parts = urlsplit(page)
        job.page_url = page if env.get("page_url") else f"{parts.scheme}://{parts.netloc}/"
    job.workspace_dir = str(Path(settings().workspaces_root) / ".deploys" / run.id)
    job.timeout_s = min(cons.run_timeout_s, 1800)
    if not preview:
        releases.deploy_started(session, target, job.deploy_action)
    return job


def _scoped_secret_env(session: Session, project: Project, scope: str) -> dict:
    """Secrets granted to `scope`, as env vars — for a platform command."""
    from sqlalchemy import or_

    from yaaf.core.crypto import decrypt

    env: dict = {}
    for secret in session.execute(
        select(Secret).where(or_(Secret.project_id == project.id, Secret.project_id.is_(None)))
        .order_by(Secret.project_id.is_(None))
    ).scalars():
        if secret.kind in ("billing", "mailbox") or scope not in (secret.role_scopes or []):
            continue
        var = _env_var_name(secret.name)
        if var in env:
            continue
        try:
            env[var] = decrypt(secret.ciphertext)
        except Exception:
            log.warning("could not decrypt deploy secret %s", secret.id)
    return env


def _run_deploy(job: RunJob) -> RunResult:
    import shutil

    from yaaf.runner.sandbox import run_check_command

    where = Path(job.workspace_dir)
    try:
        failed = _checkout(job, where)
        if failed:
            return RunResult(ok=True, summary=f"deploy checkout failed: {failed}",
                             check_exit_code=1, check_output=f"checkout failed: {failed}")
        sbom = None
        if job.deploy_action == "deploy" and (job.trigger or {}).get("environment") != "preview":
            # The SBOM is of exactly what ships: the release commit, before the
            # deploy command can change the tree. Missing syft leaves it out.
            run_check_command(command="syft dir:. -q -o cyclonedx-json=.yaaf-sbom.json "
                                      ">/dev/null 2>&1 || true",
                              workspace_dir=str(where), timeout_s=300)
            path = where / ".yaaf-sbom.json"
            sbom = path.read_bytes() if path.exists() else None
            if path.exists():
                path.unlink()
        code, output = run_check_command(command=job.check_command or "",
                                         workspace_dir=str(where), timeout_s=job.timeout_s,
                                         env=job.deploy_env)
        for key, value in job.deploy_env.items():
            if value and not key.startswith("YAAF_"):
                output = output.replace(value, "<secret>")
        shot = _screenshot(job, where) if code == 0 and job.page_url else None
    except Exception as exc:
        return RunResult(ok=False, summary=f"deploy crashed: {type(exc).__name__}")
    finally:
        shutil.rmtree(where, ignore_errors=True)
    extra = {k: v for k, v in (("sbom", sbom), ("screenshot", shot)) if v}
    return RunResult(ok=True, summary=f"{job.deploy_action} exit={code}",
                     check_exit_code=code, check_output=output[-8000:], extra=extra)


#: Photograph the preview the way a reviewer would see it first: the browser
#: lane's Chromium, 1280×800, retried while a fresh deploy comes up.
SHOT_SCRIPT = (
    "import sys, time\n"
    "from playwright.sync_api import sync_playwright\n"
    "with sync_playwright() as p:\n"
    "    b = p.chromium.launch()\n"
    "    page = b.new_page(viewport={'width': 1280, 'height': 800})\n"
    "    for _ in range(6):\n"
    "        try:\n"
    "            page.goto(sys.argv[1], timeout=20000, wait_until='networkidle')\n"
    "            break\n"
    "        except Exception:\n"
    "            time.sleep(10)\n"
    "    page.screenshot(path='.yaaf-shot.png')\n"
    "    b.close()\n"
)


def _screenshot(job: RunJob, where: Path) -> bytes | None:
    """Never fatal: a preview that cannot be photographed is still a preview."""
    import shlex

    from yaaf.runner.sandbox import run_check_command

    try:
        run_check_command(command=f"python3 -c {shlex.quote(SHOT_SCRIPT)} "
                                  f"{shlex.quote(job.page_url or '')} >/dev/null 2>&1 || true",
                          workspace_dir=str(where), timeout_s=180)
        path = where / ".yaaf-shot.png"
        return path.read_bytes() if path.exists() else None
    except Exception:  # noqa: BLE001
        return None


def _finalize_deploy(session: Session, job: RunJob, result: RunResult) -> None:
    from yaaf.core.models import Release
    from yaaf.server import releases

    trigger = job.trigger or {}
    ok = result.ok and result.check_exit_code == 0
    if trigger.get("environment") == "preview":
        from yaaf.core.models import Change
        from yaaf.server import changes

        change = session.get(Change, trigger.get("change_id"))
        if change is not None:
            changes.record_preview(session, change, trigger.get("sha") or "", ok,
                                   result.check_output or result.summary or "",
                                   screenshot=(result.extra or {}).get("screenshot"))
        return
    release = session.get(Release, trigger.get("release_id"))
    if release is None:
        return
    releases.deployed(session, release, job.deploy_action or "deploy", ok,
                      result.check_output or result.summary or "",
                      sbom=(result.extra or {}).get("sbom"))


def _finalize_scenario_check(session: Session, job: RunJob, result: RunResult) -> None:
    import json

    from yaaf.core.models import Change
    from yaaf.server import changes

    change = session.get(Change, (job.trigger or {}).get("change_id"))
    if change is None or not result.ok or not result.check_output:
        return
    try:
        data = json.loads(result.check_output)
    except ValueError:
        return
    changes.record_scenarios(session, change, data.get("sha") or "", data.get("results") or {},
                             data.get("why") or {})


def _run_check_command(job: RunJob) -> RunResult:
    """Execute a command-type test — a task's success test or a requirement's
    acceptance test. The agent never self-reports either; the platform runs the
    command and reads the exit code."""
    from yaaf.runner.sandbox import run_check_command

    label = "success check" if job.kind == RunKind.SUCCESS_CHECK else "acceptance test"
    command = (job.check_command or "").strip()
    if not command:
        # An empty command run by a shell exits 0, and exit 0 is what marks a
        # requirement MET. Nothing may pass by being blank — that is the exact
        # unearned "done" the checker exists to prevent.
        return RunResult(
            ok=False,
            summary=f"{label} has no command to run",
            check_exit_code=None,
            check_output=f"the {label} is a command test but its command is empty",
        )

    if job.kind == RunKind.REQUIREMENT_CHECK and job.check_branch:
        return _run_on_fresh_main(job, command, label)
    exit_code, output = run_check_command(
        command=command,
        workspace_dir=job.workspace_dir,
        timeout_s=job.timeout_s,
    )
    return RunResult(
        ok=True,
        summary=f"{label} exit={exit_code}",
        check_exit_code=exit_code,
        check_output=output,
    )


def _run_on_fresh_main(job: RunJob, command: str, label: str) -> RunResult:
    """Check out main's latest commit where nothing else lives, run the test
    there, and remove it. What it printed starts with the commit it judged, so
    a seat whose own checkout passes can see at once whether the two agree on
    what main is. A commit this test already failed at is not run again: the
    test is a function of the tree, and the same tree gives the same answer."""
    import shutil
    import subprocess

    from yaaf.runner.sandbox import run_check_command

    where = Path(job.workspace_dir)
    try:
        if not job.fetch_url:
            # ok: the run did its part, and a run that fails charges the
            # requirement it served — this is the platform's failure, not its.
            return RunResult(ok=True, summary=f"{label} not run: no repo access",
                             extra={"no_checkout": "the platform's GitHub key is missing, "
                                                   "so it cannot fetch main"})
        failed = _checkout(job, where)
        if failed:
            return RunResult(ok=True, summary=f"{label} not run: no checkout",
                             extra={"no_checkout": failed})
        sha = subprocess.run(["git", "-C", str(where), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        if sha and sha == job.unchanged_since:
            return RunResult(ok=True, summary=f"{label} not run: main unchanged",
                             extra={"judged_sha": sha, "unchanged": True})
        exit_code, output = run_check_command(command=command, workspace_dir=str(where),
                                              timeout_s=job.timeout_s)
        head = f"judged main at {sha[:7]}, on a checkout made for this check alone\n"
        return RunResult(ok=True, summary=f"{label} exit={exit_code} at {sha[:7]}",
                         check_exit_code=exit_code, check_output=head + (output or "")[-3900:],
                         extra={"judged_sha": sha})
    finally:
        shutil.rmtree(where, ignore_errors=True)
