"""Invariant selftests: every name the platform hands an agent works where it
names that thing (yaaf/server/refs.py).

Agents are shown requirements as keys, teams and colleagues by name, rooms by
kind. The routes took internal ids, so using the name you were just handed was
a refusal. The resolver at the door of /agent swaps an exact, unique name for
its id before any route reads the request; anything else reaches the route
untouched and is refused as before. Each test here is a call an agent made, or
would make, with the name it was given.
"""

from __future__ import annotations

from tests.conftest import agent_by_name, bearer, live_token
from tests.selftest_invariants.test_requirements import (
    accept,
    ceo_token,
    deliver_project,
    make_task,
    propose,
)
from yaaf.core.db import db_session
from yaaf.core.models import Evidence, RequirementEdge, Run, Task


def test_a_task_names_its_team_and_its_requirement_as_it_was_shown_them(client):
    project = deliver_project(client)
    token = ceo_token(project)
    requirement = propose(client, token)
    accept(client, requirement["requirement_id"], project)
    made = client.post("/agent/tasks", json={
        "team_id": "alpha", "requirement_id": "R-01", "title": "do the thing",
        "goal": "and prove it",
        "success_test": {"type": "observable",
                         "target": "https://example.org/report.pdf exists and loads"},
    }, headers=bearer(token))
    assert made.status_code == 200, made.text
    with db_session() as session:
        task = session.get(Task, made.json()["id"])
        assert task.team_id == project["teams"][0]["id"]
        assert task.requirement_id == requirement["requirement_id"]


def test_a_link_between_requirements_takes_their_keys(client):
    project = deliver_project(client)
    token = ceo_token(project)
    first = propose(client, token)
    second = propose(client, token, statement="The report is read by the buyer, on record")
    linked = client.post("/agent/requirement_edges", json={
        "requirement_id": second["key"], "depends_on_requirement_id": "r1",
    }, headers=bearer(token))
    assert linked.status_code == 200, linked.text
    with db_session() as session:
        edge = session.query(RequirementEdge).filter_by(
            to_requirement_id=second["requirement_id"]).one()
        assert edge.from_requirement_id == first["requirement_id"]


def test_a_room_is_named_by_what_it_is(client):
    """The lead talks in its team room and in leadership by name. The boardroom
    is still not its room: the resolver finds the room, the rule still says no,
    and that refusal still counts against the run — the rewritten request
    carries the run it came from."""
    project = deliver_project(client)
    run_id, token = live_token(project["id"], agent_by_name(project, "Lead"))
    for room in ("team", "leadership", "Alpha"):
        said = client.post("/agent/messages", json={"channel_id": room, "body": "Starting R-01 now."},
                           headers=bearer(token))
        assert said.status_code == 200, (room, said.text)
    refused = client.post("/agent/messages", json={"channel_id": "boardroom", "body": "Hello."},
                          headers=bearer(token))
    assert refused.status_code == 403
    with db_session() as session:
        assert session.get(Run, run_id).refusal_count == 1


def test_a_name_that_matches_nothing_is_still_refused_and_not_guessed(client):
    project = deliver_project(client)
    token = ceo_token(project)
    accept(client, propose(client, token)["requirement_id"], project)
    refused = make_task(client, token, project, "R-01", team_id="Bravo")
    assert refused.status_code == 404
    assert "Not counted" in refused.json()["error"]


def test_evidence_belongs_to_the_one_task_its_author_holds(client):
    """Five runs ended in a month on "Evidence needs task_id". Holding exactly
    one task, there is only one thing an observation can have come from."""
    project = deliver_project(client)
    token = ceo_token(project)
    accept(client, propose(client, token)["requirement_id"], project)
    task = make_task(client, token, project, "R-01").json()
    _, lead = live_token(project["id"], agent_by_name(project, "Lead"))
    assert client.post(f"/agent/tasks/{task['id']}/claim", headers=bearer(lead)).status_code == 200
    added = client.post("/agent/evidence", json={
        "kind": "internal", "description": "Ran the export; the report has 14 rows."},
        headers=bearer(lead))
    assert added.status_code == 200, added.text
    with db_session() as session:
        assert session.query(Evidence).one().task_id == task["id"]
