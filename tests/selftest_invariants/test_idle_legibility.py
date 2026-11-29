"""Invariant selftests: a quiet project must always be able to say why.

The bug these pin down is not that projects go idle — most idle is correct and
costs nothing. It is that every *kind* of idle rendered as the same reassuring
sentence. A board whose only task was gated until 03:00 read "nothing blocking —
a run should start shortly — 1 task(s) ready" for two hours, and the chairman
paused the project with the reason "been idle and I have no idea why".

Two properties are enforced here:

1. Every gate the dispatcher's ladder can name has a sentence written for it.
   `pacing` shipped in the backend and never got one in the browser, so a brake
   that stops work every hour said nothing for months. A new gate now cannot
   ship without prose.
2. Work that exists but cannot be reached names its own wall, rather than
   counting as "ready" beside a promise that a run is about to start.
"""

from __future__ import annotations

import inspect
import re
from datetime import timedelta

from tests.conftest import (
    ADMIN,
    agent_by_name,
    bearer,
    ceo_read_the_boardroom,
    channel_of,
    live_token,
    make_project,
)
from yaaf.core import ids
from yaaf.core.constitution import effective
from yaaf.core.db import db_session
from yaaf.core.models import (
    Agent,
    AgentStatus,
    Message,
    Notice,
    NoticeKind,
    Project,
    Run,
    RunQueue,
    RunStatus,
    Task,
    TaskStatus,
    Team,
    utcnow,
)
from yaaf.server import dispatcher

# Every value the ladder in `activity_state` and `_board_reachability` can put
# in `blocked_by`. None is the fifteenth: "nothing is stopping this".
GATES = {
    "daily_runs", "pacing", "governance_reserve", "concurrency", "agents_busy",
    "wake_ceiling", "coalescing", "scheduled", "no_lead", "paused_agents",
    # The other half of "not active", and it needed its own rung because the
    # fix is the opposite one. `paused_agents` says go resume somebody;
    # a stood-down seat FINISHED, so resuming it is advice to undo a correct
    # decision, and the work has to move instead.
    "stood_down_agents",
    "stalled_requirement", "rework_owed", "awaiting_chairman", "awaiting_ceo",
    "blocked_tasks", "checks_lost", "checking",
    # Everyone holding anything is holding only unread mail and the reading
    # allowance is spent. NOT in FINE — the project is stopped, not working —
    # and not in WAITS, because which clock ends it depends on whether the
    # daily or the hourly ceiling is the binding one.
    "inbox_runs",
    # Finished work waiting on a reader who is not its author. In FINE: the
    # project is working — this is a step the board passes through, and the
    # reviewer's own wake clears it — but it is not a clock, so not in WAITS.
    "review_owed",
    # Everything is true and only his click is left. See QUEUED below.
    "delivery_ready",
    # The job budget is down to its hand-in reserve. A banner and not a wait:
    # no clock ends it, only the chairman raising the budget, and the work
    # that stopped behind it is the reason he would want to.
    "budget_reserve",
    # Today's share of a job budget spread to its deadline is spent. A wait:
    # midnight UTC ends it, with a new share.
    "daily_money",
}
# Stopped and waiting on him, but drawn as a decision in his queue rather than
# as a banner. Finishing was once "the one quiet that earns a banner", because
# the banner was the only place he would learn of it. It is a sign-off row in
# the Inbox now, on the badge, like every approval — and approvals have never
# had a banner. As a banner as well it was the same sixty words three times on
# one page, beside a queue that said nothing needed him.
# test_a_finished_delivery_is_in_the_queue_not_a_banner holds the replacement.
QUEUED = {"delivery_ready"}
# Gates that mean the project is fine — working, or the platform verifying its
# finished work. These never raise the banner.
FINE = {"concurrency", "agents_busy", "checking", "review_owed", "awaiting_ceo"}
# The gates that are waiting out a clock. Only these may be dismissed in the
# UI, and each has to name the moment it ends — a wait with no falsifiable time
# in it reads as a permanent fault.
WAITS = {"daily_runs", "pacing", "governance_reserve", "wake_ceiling",
         "coalescing", "scheduled", "daily_money"}
# The waits that clear on their own within the hour, or at a moment the CEO
# already chose, and need nothing from anybody. Stopped, but not a banner:
# their own sentences say "nothing here needs you", and a box raised for them
# was up over a resting project most of the day.
QUIET_WAITS = {"pacing", "wake_ceiling", "coalescing", "scheduled"}
# The day-long stops. They used to stay loud whatever they cost, until the
# chairman asked what he was losing to one and the answer was "a notice and six
# messages read tonight instead of now". So they are a banner only when ready
# work is sitting idle behind them, and then they name it. Reading used up is
# never that: its gate only fires when nobody holds ready work.
COSTED = {"daily_runs", "governance_reserve"}
# The same ruling for money: a spread job budget's share for today is spent.
# A banner only when ready work waits behind it, and it says so in money,
# not in runs — so it is its own set rather than a member of COSTED.
COSTED_MONEY = {"daily_money"}
QUIET_STOPS = {"inbox_runs"}


def _drain(max_rounds: int = 6) -> None:
    for _ in range(max_rounds):
        with db_session() as session:
            if dispatcher.dispatch_once(session) == 0:
                return
            session.query(RunQueue).delete()
    raise AssertionError("dispatcher would not settle")


def _activity(project: dict) -> dict:
    with db_session() as session:
        row = session.get(Project, project["id"])
        return dispatcher.activity_state(session, row, effective(session, row.id))


def _synthetic(gate: str | None) -> dict:
    """A state shaped like `activity_state`'s output, pinned to one gate.

    Building thirteen live scenarios would test the ladder, not the prose; this
    tests that every branch of the prose exists and says something.
    """
    at = "2026-08-20T03:00:00+00:00"
    return {
        "blocked_by": gate,
        "daily_runs": {"used": 150, "cap": 150, "resets_at": at},
        "pacing": {"used": 15, "cap": 15, "frees_at": at},
        # `wall` mirrors activity_state: the daily cap is the plan and ordinary
        # work stops short of the wall above it.
        "governance_reserve": {"reserved": 3, "ordinary_cap": 222, "active": True,
                               "wall": 225},
        "wake_ceiling": {"cap": 6, "frees_at": at, "agents_held": 1},
        "coalescing": {"ripe_at": at, "agents_held": 1},
        "concurrency": {"in_flight": 3, "cap": 3},
        "daily_money": {"share": 40.0, "spent_today": 41.5, "days_left": 12,
                        "unit": "USD", "resets_at": at},
        "job_budget": {"budget": 2000.0, "spent": 1910.0, "unit": "USD", "left": 90.0,
                       "reserve_line": 1900.0, "in_reserve": True},
        "inbox_runs": {"used_today": 40, "cap_today": 40,
                       "used_this_hour": 3, "cap_this_hour": 8},
        "waiting": {"ready_tasks": 1, "claimable_tasks": 0, "gated_tasks": 1,
                    "claimed_tasks": 0, "blocked_tasks": 1, "checking_tasks": 1,
                    "reviewing_tasks": 1, "notices": 2, "unread": 4,
                    "open_scope_no_board": 0, "agents_with_work": 1},
        "board": {"claimable": 0, "gated": 1, "next_gate_at": at, "blocked": 1,
                  "checking": 1, "reviewing": 1,
                  "checks_lost": ["Shortlist the models"],
                  "leaderless_teams": ["Alpha"], "paused_agents": ["Mike"],
                  "stood_down_agents": ["Rae"],
                  "stalled_requirements": ["R-02"],
                  "rework_owed": ["R-06"],
                  "proposed_requirements": ["R-03"],
                  "observable_checking": ["R-01"], "plan_open": True,
                  "ceo_decides": ["scope", "verdicts"],
                  "unreachable": gate},
        "agents": [],
    }


def test_every_gate_the_ladder_can_name_has_a_sentence():
    """Read the ladder out of the source rather than trusting a hand-kept list.
    A gate added to the dispatcher without prose fails here, which is the whole
    point: `pacing` was added to the backend, never got a sentence, and a brake
    that fires every hour reported "nothing blocking" instead."""
    source = inspect.getsource(dispatcher)
    named = set(re.findall(r'(?:blocked_by|unreachable) = "([a-z_]+)"', source))
    assert named == GATES, (
        f"the ladder names {sorted(named ^ GATES)} that this test does not know "
        "about — add it to GATES and give it a sentence in _activity_brief")

    for gate in [*sorted(GATES), None]:
        brief = dispatcher._activity_brief(_synthetic(gate))
        assert brief["short"], f"{gate}: no tile sentence"
        assert brief["headline"], f"{gate}: no headline"
        assert len(brief["detail"]) > 40, f"{gate}: detail a chairman can act on"
        assert brief["tone"] in ("ok", "warn", "serious", "critical")
        # A dismissible brief must name the moment it stops being true, or the
        # reader is hiding a banner with no idea when it comes back.
        if brief["sig"]:
            assert brief["sig"] == gate
            assert brief["clears_at"], f"{gate}: dismissible with no clearing time"
            assert gate in WAITS
        else:
            assert gate not in WAITS or not brief["banner"]


def test_a_day_long_stop_is_a_banner_only_when_ready_work_waits():
    """Out of runs with nothing ready loses nothing worth a box: it is a quiet
    line that says so. Out of runs with a ready task loses that task's
    afternoon, so the box names the task, how long it waits, and the setting
    that would start it sooner."""
    for gate in sorted(COSTED):
        idle = dispatcher._activity_brief(_synthetic(gate))
        assert idle["banner"] is False, gate
        assert "Nothing ready is held up" in idle["headline"], gate

        state = _synthetic(gate)
        state["waiting"]["claimable_tasks"] = 1
        state["board"]["claimable"] = 1
        state["board"]["claimable_titles"] = ["Review the Nov 26 post"]
        costly = dispatcher._activity_brief(state)
        assert costly["banner"] is True, gate
        assert "“Review the Nov 26 post” is ready but can't start" in costly["headline"], gate
        assert "Runs per day" in costly["detail"] and "ask the CEO what to drop" in costly["detail"]
        assert costly["clears_at"], gate


def test_only_stopped_gates_raise_the_banner():
    """Concurrency, busy agents and checks in flight mean the project is
    *working*. A banner that fires when things are fine is how a reader learns
    to stop reading it.

    And a stop is a banner only when somebody has to act on it, or it will not
    end by itself. This said "every stopped gate" until the chairman named the
    scheduled box useless: it, pacing, the wake ceiling and batching all clear
    on their own and say so, so they print as a quiet line instead."""
    for gate in (*FINE, *QUIET_WAITS, *QUEUED, *QUIET_STOPS, None):
        assert dispatcher._activity_brief(_synthetic(gate))["banner"] is False, gate
    for gate in sorted(GATES - FINE - QUIET_WAITS - QUEUED - QUIET_STOPS - COSTED
                       - COSTED_MONEY):
        assert dispatcher._activity_brief(_synthetic(gate))["banner"] is True, gate
    # Quiet is not silent: each still names the moment it ends.
    for gate in QUIET_WAITS:
        assert dispatcher._activity_brief(_synthetic(gate))["clears_at"], gate


def test_a_task_scheduled_for_later_is_not_counted_as_ready(client):
    """The exact shape of the live failure. A gated task woke nobody — correctly
    — while `ready_tasks` counted it, so the screen promised a run that could
    not start for two hours."""
    project = make_project(client)
    _drain()
    team_id = project["teams"][0]["id"]
    with db_session() as session:
        session.add(Task(
            id=ids.new_id(ids.TASK), project_id=project["id"], team_id=team_id,
            created_by_agent_id=project["ceo_agent_id"],
            title="Compute the distributions", goal="Only once the pull lands.",
            success_test={"type": "command", "command": "test -f /workspace/x"},
            produces_external_evidence=False, status=TaskStatus.READY,
            not_before=utcnow() + timedelta(hours=2),
            created_at=utcnow(), updated_at=utcnow(),
        ))

    state = _activity(project)
    assert state["blocked_by"] == "scheduled"
    assert state["waiting"]["gated_tasks"] == 1
    assert state["waiting"]["claimable_tasks"] == 0
    assert state["board"]["next_gate_at"]
    assert "scheduled for" in state["brief"]["headline"]
    # And the dispatcher agrees: the reading and the refusal are one fact.
    with db_session() as session:
        assert dispatcher.dispatch_once(session) == 0


def test_a_team_with_no_lead_says_its_queue_is_unclaimable(client):
    """Two or more members and nobody named: the team's tasks can never be
    claimed and nobody is ever woken for them. It does not clear on its own, so
    it is the one gate that is a hard failure rather than a wait."""
    project = make_project(client)
    _drain()
    team_id = project["teams"][0]["id"]
    with db_session() as session:
        session.get(Team, team_id).lead_agent_id = None
        session.add(Task(
            id=ids.new_id(ids.TASK), project_id=project["id"], team_id=team_id,
            created_by_agent_id=project["ceo_agent_id"],
            title="Pull every ad from the server", goal="Paginate to exhaustion.",
            success_test={"type": "command", "command": "test -f /workspace/x"},
            produces_external_evidence=True, status=TaskStatus.READY,
            created_at=utcnow(), updated_at=utcnow(),
        ))

    state = _activity(project)
    assert state["blocked_by"] == "no_lead"
    assert state["board"]["leaderless_teams"] == ["Alpha"]
    assert state["brief"]["tone"] == "critical"
    assert state["brief"]["clears_at"] is None, "this one never clears itself"
    with db_session() as session:
        assert dispatcher.dispatch_once(session) == 0


def test_a_requirement_the_chairman_sent_back_is_not_a_quiet_board(client):
    """The state the loop-fix creates, and the reason it needs a name.

    Once a rejection sticks, the requirement sits open with an empty board and
    will not go back to the chairman until new work closes under it. Every
    counter reads zero and nothing is wrong with any of them — which is exactly
    the shape of quiet this ladder exists to refuse. It is the CEO's move, and
    the screen has to say so.
    """
    from tests.selftest_invariants.test_requirements import (
        _park_an_observable,
        _verdict,
        deliver_project,
    )

    project = deliver_project(client, slug="sent-back")
    rid = _park_an_observable(client, project)
    assert _verdict(client, rid, False, "The margins are wrong. Rebuild it.").status_code == 200

    # The CEO has been woken and has read it; what is left is that it has not
    # acted. An unread notice is a different sentence, and so is a run still
    # going — the tokens that built the deliverable are still RUNNING here.
    with db_session() as session:
        for notice in session.query(Notice).filter(Notice.consumed_at.is_(None)):
            notice.consumed_at = utcnow()
        for run in session.query(Run).filter(Run.status == RunStatus.RUNNING):
            run.status = RunStatus.DONE
    # His reason for sending it back is also his line in the boardroom: read.
    ceo_read_the_boardroom(project["id"])
    _drain()

    state = _activity(project)
    assert state["blocked_by"] == "rework_owed", state["brief"]
    assert state["board"]["rework_owed"] == ["R-01"]
    assert state["brief"]["tone"] == "serious"
    assert state["brief"]["clears_at"] is None, "no clock ends this one"
    assert "rework" in state["brief"]["short"]


def test_work_owned_by_a_paused_agent_is_not_silent(client):
    """A paused agent is skipped by the dispatcher entirely — and a claim only
    ever wakes its own claimant — so its work wakes nobody and left no trace in
    any counter on any screen."""
    project = make_project(client)
    _drain()
    team_id = project["teams"][0]["id"]
    worker = agent_by_name(project, "Lead")
    with db_session() as session:
        session.get(Agent, worker).status = AgentStatus.PAUSED
        session.add(Task(
            id=ids.new_id(ids.TASK), project_id=project["id"], team_id=team_id,
            created_by_agent_id=project["ceo_agent_id"],
            title="Pull every ad from the server", goal="Paginate to exhaustion.",
            success_test={"type": "command", "command": "test -f /workspace/x"},
            produces_external_evidence=True, status=TaskStatus.CLAIMED,
            claimed_by_agent_id=worker, claimed_at=utcnow(),
            created_at=utcnow(), updated_at=utcnow(),
        ))

    state = _activity(project)
    assert state["blocked_by"] == "paused_agents"
    assert state["board"]["paused_agents"] == ["Lead"]
    assert "Lead" in state["brief"]["headline"]
    with db_session() as session:
        assert dispatcher.dispatch_once(session) == 0


def test_a_batched_wake_names_the_minute_it_lands(client):
    """Two ordinary notices are deliberately not worth a full-price run, so the
    dispatcher holds them. That wait is minutes long, entirely correct, and was
    named nowhere — the most common reason a healthy project looks stopped."""
    project = make_project(client)
    _drain()
    with db_session() as session:
        for _ in range(2):
            session.add(Notice(
                id=ids.new_id(ids.NOTICE), project_id=project["id"],
                agent_id=project["ceo_agent_id"], kind=NoticeKind.GOAL_CHANGED,
                body="R-01 is met.", created_at=utcnow() - timedelta(minutes=1)))

    state = _activity(project)
    assert state["blocked_by"] == "coalescing"
    assert state["coalescing"]["ripe_at"], "a batching window must name its end"
    assert state["brief"]["clears_at"] == state["coalescing"]["ripe_at"]
    # The rule travels with the wait, so the screen states the dispatcher's
    # numbers rather than a copy of them.
    assert state["coalescing"]["rule"] == {
        "count": dispatcher.MESSAGE_COALESCE_COUNT,
        "message_minutes": dispatcher.MESSAGE_COALESCE_MINUTES,
        "notice_count": dispatcher.NOTICE_COALESCE_COUNT,
        "notice_minutes": dispatcher.NOTICE_COALESCE_MINUTES,
    }
    with db_session() as session:
        assert dispatcher.dispatch_once(session) == 0

    # Past the window it stops being a gate, and the run the chairman was
    # waiting for is enqueued.
    with db_session() as session:
        for notice in session.query(Notice).all():
            notice.created_at = utcnow() - timedelta(
                minutes=dispatcher.NOTICE_COALESCE_MINUTES + 1)
    assert _activity(project)["blocked_by"] != "coalescing"
    with db_session() as session:
        assert dispatcher.dispatch_once(session) == 1


def test_an_urgent_notice_never_waits_out_the_window(client):
    """A budget trip or the chairman's own words skip the batch. If those were
    reported as 'batching' the brief would be telling the chairman to wait for
    something that is already on its way."""
    project = make_project(client)
    _drain()
    with db_session() as session:
        session.add(Notice(
            id=ids.new_id(ids.NOTICE), project_id=project["id"],
            agent_id=project["ceo_agent_id"], kind=NoticeKind.BUDGET_WARNING,
            body="80% spent.", created_at=utcnow()))

    assert _activity(project)["blocked_by"] is None
    with db_session() as session:
        assert dispatcher.dispatch_once(session) == 1


def test_an_empty_board_is_still_quiet_not_stuck(client):
    """The counterweight to everything above. Idle with nothing waiting must
    stay unremarkable, or the new gates turn into noise and get ignored."""
    project = make_project(client)
    _drain()
    state = _activity(project)
    assert state["blocked_by"] is None
    assert state["brief"]["banner"] is False
    assert state["brief"]["tone"] == "ok"


def test_work_cannot_be_gated_further_out_than_the_rule_allows(client):
    """not_before is a real verb — it is how work is sequenced — but a gate the
    CEO guessed at is how a project goes silent with nobody able to say why.
    Past the limit the refusal tells it to sequence on the predecessor landing."""
    project = make_project(client)
    _, ceo = live_token(project["id"], project["ceo_agent_id"])
    team_id = project["teams"][0]["id"]

    def create(hours: float):
        return client.post(
            "/agent/tasks",
            json={"team_id": team_id, "title": "Compute the distributions",
                  "goal": "Bin the ACOS and spend columns and write the findings.",
                  "success_test": {"type": "command", "command": "test -f /w/x.json"},
                  "produces_external_evidence": True,
                  "not_before": (utcnow() + timedelta(hours=hours)).isoformat()},
            headers=bearer(ceo))

    within = create(1)
    assert within.status_code == 200, within.text

    beyond = create(48)
    assert beyond.status_code == 422
    assert "not_before" in beyond.json()["error"]
    assert "wakes nobody" in beyond.json()["error"]


def test_a_leaderless_team_is_given_a_lead_rather_than_left_unclaimable(client):
    """The one stall with an unambiguous correct action in code. Disclosed, not
    done quietly: a silent promotion is its own kind of invisible."""
    from yaaf.core.models import AuditLog
    from yaaf.server import janitor

    project = make_project(client)
    _drain()
    team_id = project["teams"][0]["id"]
    with db_session() as session:
        session.get(Team, team_id).lead_agent_id = None

    with db_session() as session:
        janitor.janitor_once(session)

    with db_session() as session:
        team = session.get(Team, team_id)
        assert team.lead_agent_id is not None
        elected = session.get(Agent, team.lead_agent_id)
        assert elected.name == "Lead", "the earliest member, same as a sole member"
        assert session.query(Notice).filter_by(
            kind=NoticeKind.LEAD_ELECTED).count() == 1
        assert session.query(AuditLog).filter_by(
            action="team.lead_elected").count() == 1

    # Idempotent: the second sweep must not re-elect or re-announce.
    with db_session() as session:
        janitor.janitor_once(session)
    with db_session() as session:
        assert session.query(Notice).filter_by(
            kind=NoticeKind.LEAD_ELECTED).count() == 1


def test_the_watchdog_speaks_when_a_project_goes_quiet_with_work_open(client):
    """Every gate under this is individually correct and individually invisible.
    What nobody had was the fact that they add up to a project doing nothing."""
    from yaaf.server import janitor

    project = make_project(client, constitution={"stall_hours": 2})
    _drain()
    team_id = project["teams"][0]["id"]
    with db_session() as session:
        # Work on the board, owned by an agent nobody can wake, and every run
        # this project ever had is hours old.
        session.get(Agent, agent_by_name(project, "Lead")).status = AgentStatus.PAUSED
        session.add(Task(
            id=ids.new_id(ids.TASK), project_id=project["id"], team_id=team_id,
            created_by_agent_id=project["ceo_agent_id"],
            title="Pull every ad from the server", goal="Paginate to exhaustion.",
            success_test={"type": "command", "command": "test -f /workspace/x"},
            produces_external_evidence=True, status=TaskStatus.CLAIMED,
            claimed_by_agent_id=agent_by_name(project, "Lead"), claimed_at=utcnow(),
            created_at=utcnow(), updated_at=utcnow(),
        ))
        for run in session.query(RunQueue).all():
            session.delete(run)

    with db_session() as session:
        janitor.janitor_once(session)

    with db_session() as session:
        stalls = session.query(Notice).filter_by(kind=NoticeKind.STALLED).all()
        assert len(stalls) == 1
        # The CEO reads the dispatcher's own sentence, not a paraphrase of it —
        # a second opinion on why the project is quiet is how it invents one.
        assert "is paused and holds the work" in stalls[0].body

    # Told once per stall, not once per fifteen seconds — and not once per
    # window either: a stall that outlives `stall_hours` is the same stall.
    with db_session() as session:
        janitor.janitor_once(session)
        session.query(Notice).filter_by(kind=NoticeKind.STALLED).one().created_at = \
            utcnow() - timedelta(hours=30)
    with db_session() as session:
        janitor.janitor_once(session)
    with db_session() as session:
        assert session.query(Notice).filter_by(kind=NoticeKind.STALLED).count() == 1


def test_the_watchdog_stays_quiet_while_a_gate_names_its_own_clock(client):
    """A wait the product already explains, with a moment attached, is not a
    stall. Crying stalled at it is how the notice stops being believed."""
    from yaaf.server import janitor

    project = make_project(client, constitution={"stall_hours": 2,
                                                 "runs_per_project_per_day": 1})
    with db_session() as session:
        # Spends the day's single run. The queue row is deliberately left in
        # place: the ceiling counts queued and historical runs alike, which is
        # what stops a burst from overshooting it.
        assert dispatcher.dispatch_once(session) == 1
    with db_session() as session:
        session.add(Notice(
            id=ids.new_id(ids.NOTICE), project_id=project["id"],
            agent_id=project["ceo_agent_id"], kind=NoticeKind.BUDGET_WARNING,
            body="80% spent.", created_at=utcnow() - timedelta(hours=4)))

    assert _activity(project)["blocked_by"] == "daily_runs"
    with db_session() as session:
        janitor.janitor_once(session)
    with db_session() as session:
        assert session.query(Notice).filter_by(kind=NoticeKind.STALLED).count() == 0


def test_one_broken_project_does_not_stop_every_other_one(client):
    """The whole tick used to share a transaction, so a single bad row rolled
    back and abandoned every project on the box — reported by one stderr line."""
    import yaaf.server.dispatcher as disp

    good = make_project(client, slug="good")
    bad = make_project(client, slug="bad")
    real = disp._dispatch_project

    def explode(session, project, cons):
        if project.id == bad["id"]:
            raise RuntimeError("this project has a broken row")
        return real(session, project, cons)

    disp._dispatch_project = explode
    try:
        assert disp.dispatch_all() >= 1, "the healthy project still got its tick"
    finally:
        disp._dispatch_project = real

    with db_session() as session:
        queued = {q.project_id for q in session.query(RunQueue).all()}
    assert good["id"] in queued
    assert bad["id"] not in queued


def test_the_health_page_carries_the_same_sentence(client):
    """One reader asking one question deserves one answer. The health check
    used to re-write three of the gates by hand and knew nothing of the rest.

    It carries the sentence for exactly the gates that raise the banner. A
    scheduled start used to be the example here; it is a quiet wait now, and a
    quiet wait on the health card would light the header badge over a project
    doing what it was told — the same box by another door."""
    project = make_project(client)
    _drain()
    team_id = project["teams"][0]["id"]
    with db_session() as session:
        session.add(Task(
            id=ids.new_id(ids.TASK), project_id=project["id"], team_id=team_id,
            created_by_agent_id=project["ceo_agent_id"],
            title="Compute the distributions", goal="Only once the pull lands.",
            success_test={"type": "command", "command": "test -f /workspace/x"},
            produces_external_evidence=False, status=TaskStatus.READY,
            not_before=utcnow() + timedelta(hours=2),
            created_at=utcnow(), updated_at=utcnow(),
        ))

    def activity_checks() -> list[dict]:
        health = client.get(f"/observe/projects/{project['id']}/health",
                            headers=ADMIN).json()
        return [c for c in health["checks"] if c["key"] == "activity"]

    assert _activity(project)["blocked_by"] == "scheduled"
    assert activity_checks() == []

    # A team nobody may claim for does not end by itself: banner, and the
    # health card says it in the dispatcher's words.
    with db_session() as session:
        session.get(Team, team_id).lead_agent_id = None
        session.query(Task).filter(Task.project_id == project["id"]).update(
            {Task.not_before: None})
    state = _activity(project)
    assert state["blocked_by"] == "no_lead"
    activity = activity_checks()
    assert len(activity) == 1
    assert state["brief"]["headline"] in activity[0]["detail"]


def test_a_spent_reading_allowance_is_a_gate_with_a_name(client):
    """The rung the ladder never had.

    `_dispatch_project` refuses every inbox run once the reading allowance is
    gone — correctly; reading must not crowd out working — and nothing above it
    knew. So a project with agents holding sixty-five unread messages between
    them, and no way to read any of them until midnight, reported that a run
    should start on the next tick. For eleven hours.
    """
    project = make_project(client, constitution={"inbox_runs_per_project_per_day": 0})
    _drain()
    team_room = channel_of(client, project["id"], "team")
    with db_session() as session:
        session.add(Message(
            id=ids.new_id(ids.MESSAGE), project_id=project["id"],
            channel_id=team_room, sender_agent_id=agent_by_name(project, "Lead"),
            body="the numbers in section four do not add up",
            created_at=utcnow() - timedelta(minutes=30)))

    state = _activity(project)
    assert state["waiting"]["unread"] >= 1
    assert state["blocked_by"] == "inbox_runs", state["brief"]
    # Zero is reading switched off, not an allowance spent: no refill is
    # coming at midnight, so the sentence must not promise one.
    said = state["brief"]["headline"] + " " + state["brief"]["detail"]
    assert "1 unread message is waiting for the next work wake" in state["brief"]["headline"]
    assert "spent" not in said and "00:00" not in said, said
    # And it is a quiet, not a stop. This was "serious" with a banner until the
    # chairman measured five zero-allowance projects: the box was up whenever
    # they rested, over mail that was mostly status updates, with nothing stuck
    # behind it. A setting doing what it says is not news on every page — and
    # not a health finding either, which is the same box by another door.
    assert state["brief"]["tone"] == "ok"
    assert state["brief"]["banner"] is False
    health = client.get(f"/observe/projects/{project['id']}/health", headers=ADMIN).json()
    assert not [c for c in health["checks"] if c["key"] == "activity"], health["checks"]

    # And the dispatcher agrees, which is the property the sentence claims.
    with db_session() as session:
        assert dispatcher.dispatch_once(session) == 0


def test_a_platform_line_is_nobodys_unread_mail(client):
    """A need or assist the platform announces in the boardroom has no sender
    and is addressed to the chairman; `_wake_reasons` never wakes anyone for
    it. Counting it as the CEO's unread mail put a number on the inbox with no
    wake behind it, which is the one thing the inbox exists not to do."""
    project = make_project(client, constitution={"inbox_runs_per_project_per_day": 0})
    _drain()
    boardroom = channel_of(client, project["id"], "boardroom")
    with db_session() as session:
        session.add(Message(
            id=ids.new_id(ids.MESSAGE), project_id=project["id"], channel_id=boardroom,
            body="The CEO needs a credential for the analytics API.",
            created_at=utcnow() - timedelta(minutes=30)))

    assert _activity(project)["waiting"]["unread"] == 0
    inbox = client.get(f"/observe/projects/{project['id']}/inbox", headers=ADMIN).json()
    assert inbox["unread"] == 0
    ceo = next(a for a in inbox["agents"] if a["id"] == project["ceo_agent_id"])
    assert ceo["messages"] == []


def test_the_banner_button_turns_reading_back_on(client):
    """The inbox banner's button sends one amendment: the working-hours card's
    reading allowance, 12 a day and 4 an hour (`nextInboxStep` in
    web/src/inbox.tsx). On a project with reading switched off at BOTH
    ceilings — what the few-times-daily card ships — the daily number alone
    would change nothing, so this checks the pair lands and that the wake it
    promises is actually bought."""
    project = make_project(client, constitution={"inbox_runs_per_project_per_day": 0,
                                                 "inbox_runs_per_project_per_hour": 0})
    _drain()
    team_room = channel_of(client, project["id"], "team")
    with db_session() as session:
        session.add(Message(
            id=ids.new_id(ids.MESSAGE), project_id=project["id"],
            channel_id=team_room, sender_agent_id=agent_by_name(project, "Lead"),
            body="can somebody check the totals before I send this",
            created_at=utcnow() - timedelta(minutes=30)))
    assert _activity(project)["blocked_by"] == "inbox_runs"

    response = client.post(
        f"/admin/projects/{project['id']}/amendments", headers=ADMIN,
        json={"reason": "Let agents wake up to read their messages (from the inbox banner).",
              "changes": {"inbox_runs_per_project_per_day": 12,
                          "inbox_runs_per_project_per_hour": 4}})
    assert response.status_code == 200, response.text

    state = _activity(project)
    assert state["blocked_by"] != "inbox_runs", state["brief"]
    assert state["inbox_runs"]["cap_today"] == 12
    with db_session() as session:
        assert dispatcher.dispatch_once(session) >= 1


def test_the_inbox_lists_exactly_what_the_banner_counts(client):
    """"20 messages unread" with nowhere to read them is a number nobody can
    check. The inbox is that number opened up: the same rows, under the agents
    who have not read them — and never under the agent who wrote one."""
    project = make_project(client, constitution={"inbox_runs_per_project_per_day": 0})
    _drain()
    team_room = channel_of(client, project["id"], "team")
    lead = agent_by_name(project, "Lead")
    with db_session() as session:
        session.add(Message(
            id=ids.new_id(ids.MESSAGE), project_id=project["id"],
            channel_id=team_room, sender_agent_id=lead,
            body="the numbers in section four do not add up",
            created_at=utcnow() - timedelta(minutes=30)))

    inbox = client.get(f"/observe/projects/{project['id']}/inbox", headers=ADMIN).json()
    assert inbox["unread"] == _activity(project)["waiting"]["unread"] >= 1
    assert inbox["reading"]["cap_today"] == 0

    holding = [a for a in inbox["agents"] if a["unread"]]
    assert holding and lead not in {a["id"] for a in holding}
    for seat in holding:
        message = seat["messages"][0]
        assert message["body"] == "the numbers in section four do not add up"
        assert message["from_name"] == "Lead"
        assert message["channel"].endswith("team room")
    lead_seat = next(a for a in inbox["agents"] if a["id"] == lead)
    assert lead_seat["unread"] == 0 and lead_seat["messages"] == []


def test_a_used_up_reading_allowance_says_when_it_comes_back():
    """The other half of the inbox rung: a real allowance, all of it used. This
    one does refill, so it names the moment — and the hourly brake, which
    clears continuously, must not borrow midnight from the daily one."""
    daily = _synthetic("inbox_runs")
    brief = dispatcher._activity_brief(daily)
    assert brief["headline"] == (
        "4 unread messages are waiting, and today's 40 inbox reads are used up.")
    assert brief["detail"].startswith("Inbox reads reset at 00:00 UTC.")

    hourly = _synthetic("inbox_runs")
    hourly["inbox_runs"] = {"used_today": 10, "cap_today": 40,
                            "used_this_hour": 8, "cap_this_hour": 8}
    brief = dispatcher._activity_brief(hourly)
    assert "this hour's 8 inbox reads are used up" in brief["headline"]
    assert "00:00" not in brief["detail"]


def test_a_quiet_board_does_not_claim_nobody_has_mail(client):
    """The fallback sentence asserted something it had never checked. `behind`
    was built from claimable, gated and notices — never unread — so "the board
    is empty and nobody has unread work" printed over three agents holding
    sixty-five messages."""
    project = make_project(client)
    _drain()
    team_room = channel_of(client, project["id"], "team")
    with db_session() as session:
        session.add(Message(
            id=ids.new_id(ids.MESSAGE), project_id=project["id"],
            channel_id=team_room, sender_agent_id=agent_by_name(project, "Lead"),
            body="picking this up in the morning",
            created_at=utcnow() - timedelta(minutes=30)))

    brief = _activity(project)["brief"]
    assert "nobody is holding unread work" not in brief["detail"]
    assert "unread" in brief["short"] or "unread" in brief["detail"]


def test_a_reset_is_said_in_the_readers_zone_too():
    """Midnight UTC is somebody's evening. A project with a zone hears its own
    time beside it; the UTC moment stays, so nothing is lost for a reader
    comparing it with a log."""
    daily = _synthetic("inbox_runs")
    daily["timezone"] = "America/New_York"
    daily["daily_runs"] = {**daily.get("daily_runs", {}),
                           "resets_at": "2026-10-24T00:00:00+00:00"}
    brief = dispatcher._activity_brief(daily)
    assert brief["detail"].startswith(
        "Inbox reads reset at 00:00 UTC (Fri 23 Oct, 8:00 pm EDT).")


def test_todays_share_of_the_money_is_a_banner_only_when_work_waits():
    idle = dispatcher._activity_brief(_synthetic("daily_money"))
    assert idle["banner"] is False and "Nothing ready is held up" in idle["detail"]
    state = _synthetic("daily_money")
    state["waiting"]["claimable_tasks"] = 2
    costly = dispatcher._activity_brief(state)
    assert costly["banner"] is True and "2 ready task(s) wait for it" in costly["detail"]
    assert costly["clears_at"]
