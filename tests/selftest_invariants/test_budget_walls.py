"""Invariant selftests: one money limit, said the same way everywhere.

On 1 December 2026 a chairman wrote "make it 1,000,000,000 tokens". The CEO
raised the monthly cap, told him it was in force, and the job budget — a
different number, still 100M — paused the project eleven minutes later. He
pressed Start; the janitor paused it again within seconds, cutting the CEO's
run and its reply to "why did you pause?", and nothing answered him.

Three promises now hold:

1. With a budget for the whole job, the month is never above it. Asking for a
   month above the job is refused with the setting that does what was meant,
   and the month follows the job when the job moves.
2. A project past a wall does not start. The Start button and the janitor read
   the same walls (`budget.walls`) and say the same sentence.
3. A paused project answers its chairman: why, and what starts it again.
"""

from __future__ import annotations

from tests.conftest import ADMIN, bearer, live_token, make_project
from tests.selftest_invariants.test_chairman_cadence import _chairman_says, _file_directive
from tests.selftest_invariants.test_job_budget import _amend, _book, _enforce, _rules, _status
from yaaf.core.constitution import ConstitutionDoc
from yaaf.core.db import db_session
from yaaf.core.models import Message, Project, ProjectStatus, Run
from yaaf.server import paused


def _job(client, budget: float = 1000.0, slug: str = "walls", **cons) -> dict:
    return make_project(client, slug=slug, mode="deliver",
                        constitution={"project_usd_budget": budget, **cons})


# ── 1. the month never above the job ────────────────────────────────────────────


def test_a_month_above_the_job_is_refused_with_the_setting_that_was_meant(client):
    project = _job(client)
    refused = _amend(client, project, {"monthly_usd_cap": 5000.0})
    assert refused.status_code == 422
    assert "raise project_usd_budget" in refused.text
    assert _rules(project)["monthly_usd_cap"] == 1000.0


def test_the_month_follows_the_job_it_was_matched_to(client):
    """Raising only the job would leave the month's hard stop below the money
    he just gave: the same trap from the other side."""
    project = _job(client)
    assert _amend(client, project, {"project_usd_budget": 5000.0}).status_code == 200
    rules = _rules(project)
    assert rules["project_usd_budget"] == 5000.0 and rules["monthly_usd_cap"] == 5000.0

    assert _amend(client, project, {"project_usd_budget": 800.0}).status_code == 200
    assert _rules(project)["monthly_usd_cap"] == 800.0   # never left above it


def test_a_month_set_apart_from_the_job_is_left_alone(client):
    project = _job(client, budget=2500.0, monthly_usd_cap=400.0)
    assert _amend(client, project, {"project_usd_budget": 5000.0}).status_code == 200
    assert _rules(project)["monthly_usd_cap"] == 400.0


def test_a_stored_month_above_the_job_loads_within_it():
    """A version written before the rule still loads, and reads as the rule
    says: refusing it on load would stop the project it belongs to."""
    doc = ConstitutionDoc.model_validate({"project_usd_budget": 350.0, "monthly_usd_cap": 425.0})
    assert doc.monthly_usd_cap == 350.0


def test_the_ceo_raising_the_month_is_told_to_raise_the_job(client):
    """The incident, as a directive. The wrong setting is a correction, not a
    refusal against the run; the right one carries the month, and the echo
    says where the project now pauses."""
    project = _job(client)
    said = _chairman_says(client, project, "make it $5,000 for the audit")
    run_id, token = live_token(project["id"], project["ceo_agent_id"])
    wrong = client.post("/agent/directives", headers=bearer(token), json={
        "from_message_id": said, "changes": {"monthly_usd_cap": 5000.0},
        "reason": "He raised the budget to $5,000."})
    assert wrong.status_code == 422, wrong.text
    assert "project_usd_budget" in wrong.text and "Not counted" in wrong.text
    with db_session() as session:
        assert session.get(Run, run_id).refusal_count == 0

    right = _file_directive(client, project, said, {"project_usd_budget": 5000.0},
                            reason="He raised the job budget to $5,000.")
    assert right.status_code == 200, right.text
    with db_session() as session:
        echo = session.query(Message).filter(Message.thread_id == said).one()
    assert "project_usd_budget = 5000.0 (was 1000.0)" in echo.body
    assert "monthly_usd_cap = 5000.0 (was 1000.0)" in echo.body
    assert "pauses at 5,000 USD, the budget for the whole job" in echo.body


def test_the_ceo_is_shown_where_the_project_pauses(client):
    project = _job(client)
    _book(project["id"], 250.0)
    _, token = live_token(project["id"], project["ceo_agent_id"])
    pack = client.get("/agent/context", headers=bearer(token)).json()
    pauses_at = pack["situation"]["pauses_at"]
    assert "pauses at 1,000 USD, the budget for the whole job" in pauses_at
    assert "750 left" in pauses_at and "raise project_usd_budget" in pauses_at


# ── 2. a project past a wall does not start ─────────────────────────────────────


def test_start_past_the_wall_is_refused_with_what_to_raise(client):
    project = _job(client)
    _book(project["id"], 1000.0)
    _enforce(project["id"])
    assert _status(project) == ProjectStatus.PAUSED

    refused = client.post(f"/admin/projects/{project['id']}/start", headers=ADMIN)
    assert refused.status_code == 409
    assert "is spent: 1,000 of 1,000 USD" in refused.text
    assert "raise project_usd_budget above 1,000" in refused.text
    assert _status(project) == ProjectStatus.PAUSED

    assert _amend(client, project, {"project_usd_budget": 3000.0}).status_code == 200
    assert client.post(f"/admin/projects/{project['id']}/start",
                       headers=ADMIN).status_code == 200
    _enforce(project["id"])   # the janitor agrees: it stays running
    assert _status(project) == ProjectStatus.RUNNING


# ── 3. a paused project answers ─────────────────────────────────────────────────


def _say(client, project: dict, body: str) -> str:
    said = client.post(f"/admin/projects/{project['id']}/boardroom", json={"body": body},
                       headers=ADMIN)
    assert said.status_code == 200, said.text
    return said.json()["id"]


def _platform_replies(project: dict) -> list[Message]:
    with db_session() as session:
        return list(session.query(Message).filter(
            Message.project_id == project["id"],
            Message.sender_agent_id.is_(None), Message.sender_user_id.is_(None),
            Message.body.startswith(paused.OPENING)))


def test_a_paused_project_says_why_once(client):
    project = _job(client)
    _book(project["id"], 1000.0)
    _enforce(project["id"])
    asked = _say(client, project, "why did you pause?")
    [reply] = _platform_replies(project)
    assert reply.thread_id == asked
    assert "It paused itself: hard stop" in reply.body
    assert "raise project_usd_budget above 1,000" in reply.body
    assert "the CEO reads it first" in reply.body

    _say(client, project, "hello?")
    assert len(_platform_replies(project)) == 1   # told once per pause


def test_a_project_paused_by_hand_says_so(client):
    project = _job(client, slug="by-hand")
    assert client.post(f"/admin/projects/{project['id']}/pause",
                       json={"reason": "holiday"}, headers=ADMIN).status_code == 200
    _say(client, project, "status?")
    [reply] = _platform_replies(project)
    assert "It was paused from its page: holiday." in reply.body
    assert "Start it again from the project page." in reply.body


def test_a_running_project_is_left_to_its_ceo(client):
    project = _job(client, slug="running")
    _say(client, project, "status?")
    assert _platform_replies(project) == []
    with db_session() as session:
        assert session.get(Project, project["id"]).status == ProjectStatus.RUNNING
