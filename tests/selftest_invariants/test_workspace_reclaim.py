"""A stopped project's disk goes back only when its chairman said so.

The request is made as the project is stopped and carried out by the runner.
The attacks are the ways a workspace could be deleted that nobody asked for,
or while something still needs it: a project that is not stopped, a verb that
is not stop, an agent's token, and a run still alive in the tree.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from tests.conftest import ADMIN, bearer, live_token, make_project
from tests.selftest_invariants.test_mcp_attribution import confirmed
from tests.selftest_invariants.test_mcp_confirm import call, steerer
from yaaf.core import ids
from yaaf.core.config import settings
from yaaf.core.db import db_session
from yaaf.core.models import AuditLog, Project, Run, RunStatus, utcnow
from yaaf.runner.reclaim import reclaim_once, trees


@pytest.fixture
def slug() -> str:
    """One per test: xdist workers share a workspaces root, and a test here
    deletes whatever sits under its project's name."""
    return "reclaim-" + ids.new_id(ids.RUN)[-10:].lower().replace("_", "-")


def fill(slug: str) -> list[Path]:
    """Put a file in each of the project's folders, and one beside them."""
    made = []
    for tree in trees(slug):
        (tree / "deep").mkdir(parents=True, exist_ok=True)
        (tree / "deep" / "notes.txt").write_text("work in progress")
        made.append(tree)
    return made


def stop(client, project, **body):
    response = client.post(f"/admin/projects/{project['id']}/stop", json=body, headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()


def dashboard(client, project) -> dict:
    return client.get(f"/observe/projects/{project['id']}", headers=ADMIN).json()


def test_stopping_with_the_answer_yes_deletes_every_tree_the_project_had(client, slug):
    project = make_project(client, slug=slug)
    made = fill(slug)
    neighbour = fill(slug + "-neighbour")

    stopped = stop(client, project, reason="done", delete_workspace=True)
    assert stopped["workspace_delete_requested"] is True
    assert dashboard(client, project)["workspace_deleted_at"] is None

    assert reclaim_once() == [slug]

    assert not any(tree.exists() for tree in made)
    assert all(tree.exists() for tree in neighbour)
    assert Path(settings().workspaces_root, ".seats").exists()
    assert dashboard(client, project)["workspace_deleted_at"] is not None
    with db_session() as session:
        row = session.query(AuditLog).filter_by(action="project.workspace_deleted").one()
        assert row.project_id == project["id"] and row.actor == "runner"
    # Once: a second pass finds nothing owed.
    assert reclaim_once() == []


def test_a_plain_stop_keeps_the_workspace(client, slug):
    project = make_project(client, slug=slug)
    made = fill(slug)

    assert stop(client, project, reason="done")["workspace_delete_requested"] is False
    assert reclaim_once() == []
    assert all(tree.exists() for tree in made)


def test_a_project_stopped_earlier_can_be_cleared_by_stopping_it_again(client, slug):
    project = make_project(client, slug=slug)
    made = fill(slug)
    stop(client, project, reason="the market moved")

    stop(client, project, delete_workspace=True)
    assert reclaim_once() == [slug]

    assert not any(tree.exists() for tree in made)
    assert dashboard(client, project)["status_reason"] == "the market moved"


def test_pause_cannot_ask_for_it(client, slug):
    project = make_project(client, slug=slug)
    made = fill(slug)

    client.post(f"/admin/projects/{project['id']}/pause",
                json={"reason": "quiet week", "delete_workspace": True}, headers=ADMIN)

    assert reclaim_once() == []
    assert all(tree.exists() for tree in made)


def test_an_agent_cannot_ask_for_it(client, slug):
    project = make_project(client, slug=slug)
    made = fill(slug)
    _, token = live_token(project["id"], project["ceo_agent_id"])

    refused = client.post(f"/admin/projects/{project['id']}/stop",
                          json={"delete_workspace": True}, headers=bearer(token))

    assert refused.status_code in (401, 403)
    assert reclaim_once() == []
    assert all(tree.exists() for tree in made)


def test_the_request_alone_never_deletes_a_project_that_is_not_stopped(client, slug):
    """The mark is a column, and a column can be written by something other
    than the stop handler. A running project's tree is not reclaimed on it."""
    project = make_project(client, slug=slug)
    made = fill(slug)
    with db_session() as session:
        session.get(Project, project["id"]).workspace_delete_requested_at = utcnow()

    assert reclaim_once() == []
    assert all(tree.exists() for tree in made)


def test_it_waits_for_a_run_still_alive_in_the_tree_but_not_for_a_dead_one(client, slug):
    project = make_project(client, slug=slug)
    made = fill(slug)
    run_id, _ = live_token(project["id"], project["ceo_agent_id"])

    stop(client, project, delete_workspace=True)
    # Revoked, not ended: it still has a trace to stash from the workspace.
    assert reclaim_once() == []
    assert all(tree.exists() for tree in made)

    # Its runner died. Nothing reaps a stopped project's runs, so the stale
    # heartbeat is the only thing that says so.
    with db_session() as session:
        run = session.get(Run, run_id)
        assert run.status == RunStatus.RUNNING
        run.heartbeat_at = utcnow() - timedelta(seconds=settings().lease_ttl_s + 5)
    assert reclaim_once() == [slug]
    assert not any(tree.exists() for tree in made)


def test_through_mcp_the_preview_says_the_workspace_goes(client, slug):
    project = make_project(client, slug=slug)
    made = fill(slug)
    token = steerer(client)["token"]
    _, preview = call(client, token, "lifecycle",
                      {"project": slug, "verb": "stop", "delete_workspace": True})
    assert preview["about_to"]["delete_workspace"] is True
    # A confirmation covers exactly what was previewed, this argument included.
    failed, _ = call(client, token, "lifecycle",
                     {"project": slug, "verb": "stop", "confirm": preview["confirm"]})
    assert failed is True
    assert dashboard(client, project)["status"] != "stopped"

    confirmed(client, token, "lifecycle",
              {"project": slug, "verb": "stop", "delete_workspace": True})
    assert reclaim_once() == [slug]
    assert not any(tree.exists() for tree in made)


def test_a_project_named_like_another_ones_chat_folder_keeps_its_tree(client, slug):
    """`<slug>-chat` is the chat's scratch folder, and also a legal slug."""
    project = make_project(client, slug=slug)
    fill(slug)
    client.post("/admin/projects", headers=ADMIN, json={
        "slug": f"{slug}-chat", "name": "Unlucky name",
        "goal": "A second project whose slug collides with the first one's chat folder."})
    with db_session() as session:
        assert session.query(Project).filter_by(slug=f"{slug}-chat").first() is not None

    stop(client, project, delete_workspace=True)
    assert reclaim_once() == [slug]

    root = Path(settings().workspaces_root)
    assert not (root / slug).exists()
    assert (root / f"{slug}-chat" / "deep" / "notes.txt").exists()
