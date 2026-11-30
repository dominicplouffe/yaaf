"""Invariant selftests: silence has to be justified, not activity.

The planning wake used to ask which states count as work, and only scope in
progress or being checked did. A state nobody listed slept. On 30 November
2026 a CEO's first planning run filed R-01, was cut off for refusals at 13:18
mid-plan, and the project then had no work run until its chairman nudged it,
two hours later: R-00 pending and R-01 proposed, on a project where the CEO
accepts its own scope, were "nothing to plan".

Now every open requirement is the CEO's move unless the chairman, the platform
or the team holds it (`dispatcher._scope_on_the_ceo`), a dead work run brings
a recovery wake instead of waiting out the cadence, and the next run is handed
what the dead one said it would do.
"""

from __future__ import annotations

from datetime import timedelta

from tests.conftest import bearer, live_token
from tests.selftest_invariants.test_requirements import (
    accept,
    ceo_token,
    deliver_project,
    propose,
)
from yaaf.core import ids
from yaaf.core.constitution import effective
from yaaf.core.db import db_session
from yaaf.core.models import (
    Agent,
    Heartbeat,
    Notice,
    NoticeKind,
    Project,
    Run,
    RunKind,
    RunStatus,
    utcnow,
)
from yaaf.server import dispatcher, janitor


def _owed_and_reasons(project: dict) -> tuple[int, list[dict]]:
    """How much scope is the CEO's move, and what would wake it right now with
    its last planning beat a full cadence old."""
    with db_session() as session:
        row = session.get(Project, project["id"])
        cons = effective(session, row.id)
        ceo = session.get(Agent, project["ceo_agent_id"])
        stale = utcnow() - timedelta(hours=float(cons.ceo_heartbeat_hours) + 1)
        beat = session.query(Heartbeat).filter_by(agent_id=ceo.id, name="planning").one_or_none()
        if beat is None:
            session.add(Heartbeat(agent_id=ceo.id, name="planning", last_fired_at=stale))
        else:
            beat.last_fired_at = stale
        session.flush()
        owed = dispatcher._scope_on_the_ceo(session, row, cons)
        reasons = dispatcher._wake_reasons(session, row, cons, ceo)
        session.rollback()   # read, do not fire
    return owed, reasons


def _planning(reasons: list[dict]) -> list[str]:
    return [r["name"] for r in reasons if r.get("kind") == "heartbeat"]


def test_a_plan_the_ceo_is_still_filing_wakes_it(client):
    """The incident's state, exactly: the CEO accepts its own scope, R-00 is
    pending and R-01 is proposed with nothing under it."""
    project = deliver_project(client, constitution={"plan_authority": "ceo"})
    propose(client, ceo_token(project))
    owed, reasons = _owed_and_reasons(project)
    assert owed == 2   # R-00, the unfinished plan; R-01, its to accept
    assert _planning(reasons) == ["planning"]


def test_a_plan_waiting_on_the_chairman_is_his_silence_not_a_stall(client):
    """Supervised: everything proposed is on his desk, so R-00 is too. Waking
    the CEO here would buy a run to conclude "still waiting on him"."""
    project = deliver_project(client)
    propose(client, ceo_token(project))
    owed, reasons = _owed_and_reasons(project)
    assert owed == 0
    assert _planning(reasons) == []


def test_a_plan_with_nothing_proposed_yet_is_the_ceos_move_on_any_dial(client):
    project = deliver_project(client)
    owed, _ = _owed_and_reasons(project)
    assert owed == 1   # R-00: nobody but the CEO can propose the first requirement


def test_accepted_scope_nobody_has_started_is_the_ceos_move(client):
    """PENDING with no tasks slept the same way PROPOSED did. Scope waiting on
    an unfinished dependency does not count: the upstream one carries it."""
    project = deliver_project(client)
    token = ceo_token(project)
    first = propose(client, token)
    second = propose(client, token, statement="The report is read by the buyer, on record",
                     depends_on=[first["requirement_id"]])
    accept(client, first["requirement_id"], project)
    accept(client, second["requirement_id"], project)
    owed, reasons = _owed_and_reasons(project)
    assert owed == 1   # R-01; R-02 waits on it
    assert _planning(reasons) == ["planning"]


def _dead_ceo_run(project: dict, status: str = RunStatus.TERMINATED_REFUSALS,
                  minutes_ago: int = 15, summary: str | None = None) -> str:
    with db_session() as session:
        # The run the setup proposed with is over, and long ago: what the
        # CEO did last is the run that died.
        for live in session.query(Run).filter_by(agent_id=project["ceo_agent_id"],
                                                 status=RunStatus.RUNNING):
            live.status = RunStatus.DONE
            live.created_at = live.finished_at = utcnow() - timedelta(hours=2)
        run = Run(id=ids.new_id(ids.RUN), project_id=project["id"],
                  agent_id=project["ceo_agent_id"], kind=RunKind.AGENT_RUN,
                  trigger={"type": "wake", "reasons": [{"kind": "heartbeat", "name": "planning"}]},
                  attempt=1, status=status, token_revoked=status != RunStatus.DONE,
                  refusal_count=5 if status == RunStatus.TERMINATED_REFUSALS else 0,
                  tokens_in=0, tokens_out=0, cache_creation_tokens=0, cache_read_tokens=0,
                  created_at=utcnow() - timedelta(minutes=minutes_ago + 2),
                  started_at=utcnow() - timedelta(minutes=minutes_ago + 2),
                  finished_at=utcnow() - timedelta(minutes=minutes_ago),
                  summary=summary)
        session.add(run)
        return run.id


def _reasons_after_a_fresh_beat(project: dict) -> list[dict]:
    """Wake reasons with the planning beat fired just before the death, as
    when the dead run was itself the planning wake."""
    with db_session() as session:
        row = session.get(Project, project["id"])
        ceo = session.get(Agent, project["ceo_agent_id"])
        beat = session.query(Heartbeat).filter_by(agent_id=ceo.id, name="planning").one_or_none()
        stamp = utcnow() - timedelta(minutes=20)
        if beat is None:
            session.add(Heartbeat(agent_id=ceo.id, name="planning", last_fired_at=stamp))
        else:
            beat.last_fired_at = stamp
        session.flush()
        reasons = dispatcher._wake_reasons(session, row, effective(session, row.id), ceo)
        session.rollback()
    return reasons


def test_a_ceo_run_that_dies_mid_plan_is_followed_up_within_minutes(client):
    project = deliver_project(client, constitution={"plan_authority": "ceo",
                                                    "ceo_heartbeat_hours": 4})
    propose(client, ceo_token(project))
    _dead_ceo_run(project, minutes_ago=15)
    assert _planning(_reasons_after_a_fresh_beat(project)) == ["recovery"]


def test_recovery_waits_out_its_minutes_and_skips_a_kill_and_a_finished_plan(client):
    project = deliver_project(client, constitution={"plan_authority": "ceo",
                                                    "ceo_heartbeat_hours": 4})
    propose(client, ceo_token(project))
    _dead_ceo_run(project, minutes_ago=3)
    assert _planning(_reasons_after_a_fresh_beat(project)) == []   # too soon

    killed = deliver_project(client, slug="killed", constitution={"plan_authority": "ceo",
                                                                  "ceo_heartbeat_hours": 4})
    propose(client, ceo_token(killed))
    _dead_ceo_run(killed, status=RunStatus.KILLED)
    assert _planning(_reasons_after_a_fresh_beat(killed)) == []   # his decision


def test_recovery_stops_after_three_deaths_in_a_row(client):
    """A run that dies every time is a fault for a person to see, not
    something to retry at speed: the cadence and the watchdog take over."""
    project = deliver_project(client, constitution={"plan_authority": "ceo",
                                                    "ceo_heartbeat_hours": 4})
    propose(client, ceo_token(project))
    for minutes in (50, 35, 15):
        _dead_ceo_run(project, minutes_ago=minutes)
    assert _planning(_reasons_after_a_fresh_beat(project)) == []


def test_the_next_run_is_handed_what_the_dead_one_said_it_would_do(client):
    project = deliver_project(client, constitution={"plan_authority": "ceo"})
    _dead_ceo_run(project, summary="Next run: file the remaining five requirements "
                                   "without dependency links, then wire the links.")
    _, token = live_token(project["id"], project["ceo_agent_id"])
    pack = client.get("/agent/context", headers=bearer(token))
    assert pack.status_code == 200, pack.text
    died = pack.json()["last_run_died"]
    assert died["status"] == RunStatus.TERMINATED_REFUSALS
    assert "file the remaining five" in died["its_last_words"]


def test_the_watchdog_hears_a_half_filed_plan(client):
    """The stall alarm read the same blind count, so the chairman was never
    told either."""
    project = deliver_project(client, constitution={"plan_authority": "ceo", "stall_hours": 2})
    propose(client, ceo_token(project))
    with db_session() as session:
        for notice in session.query(Notice).filter(Notice.consumed_at.is_(None)):
            notice.consumed_at = utcnow()
        for run in session.query(Run).all():
            run.created_at = utcnow() - timedelta(hours=4)
    with db_session() as session:
        janitor.janitor_once(session)
    with db_session() as session:
        assert session.query(Notice).filter(Notice.project_id == project["id"],
                                            Notice.kind == NoticeKind.STALLED).count() == 1

