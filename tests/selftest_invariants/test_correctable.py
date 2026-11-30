"""Invariant selftests: "no" and "not like that" are different answers.

The refusal cap stops an agent pushing against a wall: five times told "only
the CEO may", and the run is over. It used to count every refusal the same,
so a run that was simply corrected — a name it got wrong, a field in the wrong
shape — died exactly like a run that defied a rule. In the thirty days before
this split, 20 of 23 runs ended for refusals died on a correction. One was a
CEO filing its plan: it named the requirement it had just filed by the key
the platform had just handed back ("R-01"), the route wanted the internal id,
five sibling calls in one turn were refused together, and the project then
went hours with no work run at all.

These tests drive that story, and the line between the two answers.
"""

from __future__ import annotations

from tests.conftest import agent_by_name, bearer, live_token
from tests.selftest_invariants.test_requirements import (
    CMD_TEST,
    ceo_token,
    deliver_project,
    propose,
)
from yaaf.core.db import db_session
from yaaf.core.models import RequirementEdge, Run
from yaaf.server import app as app_module
from yaaf.server.policy import Correctable, Refusal, counted


def test_a_plan_links_its_requirements_by_the_key_it_was_handed(client):
    """The CEO's own move: file R-01, then file the next one depending on
    "R-01". The key is what the propose answer, every screen and every brief
    call it, so it is what the link takes."""
    project = deliver_project(client)
    token = ceo_token(project)
    first = propose(client, token)
    assert first["key"] == "R-01"
    second = propose(client, token, statement="The report is read by the buyer, on record",
                     depends_on=["R-01"])
    with db_session() as session:
        edge = session.query(RequirementEdge).filter_by(
            to_requirement_id=second["requirement_id"]).one()
        assert edge.from_requirement_id == first["requirement_id"]


def test_a_run_corrected_six_times_in_one_turn_is_still_running(client):
    """Six sibling calls naming a requirement that is not filed yet, all in
    one turn, as the CEO sent them. Each is told how to fix it; none is
    counted; the run carries on and its next call lands."""
    project = deliver_project(client)
    run_id, token = live_token(project["id"], project["ceo_agent_id"])
    for _ in range(6):
        response = client.post(
            "/agent/requirements",
            json={"statement": "A later step, filed before its dependency",
                  "acceptance_test": CMD_TEST, "est_runs": 3, "depends_on": ["R-07"]},
            headers=bearer(token))
        assert response.status_code == 404
        body = response.json()
        assert "Not counted" in body["error"]
        assert "requirement_depends_on" in body["error"]   # the way through
        assert body["refusals_remaining"] == 5
    with db_session() as session:
        run = session.get(Run, run_id)
        assert run.refusal_count == 0 and run.token_revoked is False
        # Still on the record: the Runs page and the redraft check read it.
        assert "R-07" in run.last_refusal
    propose(client, token)   # the token still works


def test_a_rule_still_counts(client):
    """The other answer is unchanged: an employee filing scope is a wall."""
    project = deliver_project(client)
    run_id, token = live_token(project["id"], agent_by_name(project, "Lead"))
    response = client.post(
        "/agent/requirements",
        json={"statement": "I would like a pony, verifiably", "acceptance_test": CMD_TEST},
        headers=bearer(token))
    assert response.status_code == 403
    assert response.json()["refusals_remaining"] == 4
    assert "Not counted" not in response.json()["error"]
    with db_session() as session:
        assert session.get(Run, run_id).refusal_count == 1


def test_a_run_that_loops_on_corrections_is_still_stopped(client):
    """Free to correct is not free to loop. The backstop sits far above the
    cap, and when it trips the run is told to stop and say what it wanted."""
    project = deliver_project(client)
    run_id, token = live_token(project["id"], project["ceo_agent_id"])
    for _ in range(app_module.CORRECTION_CEILING):
        response = client.post(
            "/agent/requirements",
            json={"statement": "Still naming a step that does not exist",
                  "acceptance_test": CMD_TEST, "est_runs": 3, "depends_on": ["R-42"]},
            headers=bearer(token))
        assert response.status_code == 404
    assert "revoked" in response.json()["error"]
    with db_session() as session:
        run = session.get(Run, run_id)
        # Only the call that tripped it counts, so the run ends as refused
        # (terminated_refusals), not as killed by somebody.
        assert run.token_revoked is True and run.refusal_count == 1
    assert client.get("/agent/board", headers=bearer(token)).status_code == 401


def test_what_counts():
    """The whole rule, in one place: a wall counts; a correction and the
    platform's own failure do not."""
    assert counted(Refusal("Only the CEO may.", status_code=403))
    assert counted(Refusal("The queue is full.", status_code=409))
    assert not counted(Correctable("No such task.", status_code=404))
    assert not counted(Refusal("GitHub did not answer.", status_code=502))
    assert not counted(Refusal("The plugin could not be consulted.", status_code=503))
