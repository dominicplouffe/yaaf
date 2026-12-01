"""Invariant selftests: what the chairman is talking about is his to decide.

1 December 2026, Abani Audit v4. He asked "how can R-05 finish before R-04?",
then two more questions. The CEO's chat answered each with a proposal ("Say
the word and I'll do it"), and could not act: his lines were questions. Two
minutes later a work run, woken by team messages, read the boardroom and
reopened R-05 on the authority dial: "You asked the same question twice and
the change is reversible." The talk lane's gate held only the talk lane.

The lines these tests hold:

  * a requirement named in his open conversation is refused to the dial in
    every run, not only the talk lane, and the reason names his line
  * the CEO's answers filed under his lines are part of the conversation
  * what he is not talking about stays the dial's
  * his order closes the conversation; so does an ask on it lapsing unanswered
  * adding a dependency to a requirement he is talking about is held too
  * the CEO's plan view says which requirements are his before it tries
  * clicking one of an ask's options is read as his approval, not parsed
"""

from __future__ import annotations

from datetime import timedelta

from tests.conftest import ADMIN, bearer, channel_of, live_token
from tests.selftest_invariants.test_authority_dial import AUTONOMOUS
from tests.selftest_invariants.test_scope_verbs import (
    add_requirement,
    deliver_project,
    settle,
)
from yaaf.core import ids
from yaaf.core.db import db_session
from yaaf.core.models import Ask, AskStatus, Message, Requirement, RequirementStatus, utcnow

#: Verbatim, as he wrote them on 1 December.
HIS_QUESTION = "how can R-02 finish before R-01?"
HIS_FOLLOW_UP = "what is the right thing to do here?  why wasn't this in your plan?"


def _project(client, slug: str = "his"):
    project = deliver_project(client, slug=slug, constitution=AUTONOMOUS)
    first = add_requirement(client, project, "The investigation is done", stage=1)
    second = add_requirement(client, project, "The scale answer is priced", stage=1)
    third = add_requirement(client, project, "An unrelated page exists", stage=1)
    for row in (first, second, third):
        settle(row["id"], RequirementStatus.MET)
    return project, first, second, third


def _work_token(project: dict) -> str:
    """The kind of run that reopened R-05: an inbox run, not the talk lane."""
    _, token = live_token(project["id"], project["ceo_agent_id"], kind="inbox_run")
    return token


def _he_says(client, project: dict, body: str, **extra) -> str:
    response = client.post(f"/admin/projects/{project['id']}/boardroom",
                           json={"body": body, **extra}, headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _ceo_answers(client, project: dict, under: str, body: str) -> None:
    with db_session() as session:
        session.add(Message(id=ids.new_id(ids.MESSAGE), project_id=project["id"],
                            channel_id=channel_of(client, project["id"], "boardroom"),
                            sender_agent_id=project["ceo_agent_id"], thread_id=under,
                            body=body))


def _reopen(client, project: dict, key: str, token: str | None = None):
    return client.post(
        "/agent/scope", headers=bearer(token or _work_token(project)),
        json={"action": {"kind": "reopen", "requirement_key": key},
              "reason": "It rests on the investigation, which is still being graded."})


def _status(requirement: dict) -> str:
    with db_session() as session:
        return session.get(Requirement, requirement["id"]).status


def test_a_work_run_cannot_decide_what_he_is_asking_about(client):
    project, _, second, _ = _project(client)
    _he_says(client, project, HIS_QUESTION)

    refused = _reopen(client, project, second["key"])

    assert refused.status_code == 409, refused.text
    assert "his decision, not the dial's, in every run" in refused.text
    assert "how can R-02 finish" in refused.text
    assert "ask_chairman" in refused.text
    assert _status(second) == RequirementStatus.MET


def test_the_ceos_answer_under_his_line_names_it_too(client):
    """His third line named nothing; the CEO's answer filed under it did."""
    project, _, second, _ = _project(client, slug="his-thread")
    line = _he_says(client, project, HIS_FOLLOW_UP)
    _ceo_answers(client, project, line,
                 f"The right thing is to reopen {second['key']}. Tell me to go.")

    assert _reopen(client, project, second["key"]).status_code == 409
    assert _status(second) == RequirementStatus.MET


def test_what_he_is_not_talking_about_stays_the_dials(client):
    project, _, _, third = _project(client, slug="his-other")
    _he_says(client, project, HIS_QUESTION)

    done = _reopen(client, project, third["key"])

    assert done.status_code == 200, done.text
    assert _status(third) == RequirementStatus.PENDING


def test_his_order_closes_the_conversation(client):
    project, _, second, _ = _project(client, slug="his-order")
    _he_says(client, project, HIS_QUESTION)
    _he_says(client, project, "Reopen R-02 and make it wait for R-01.")

    assert _reopen(client, project, second["key"]).status_code == 200


def test_an_ask_that_lapses_unanswered_hands_back_its_default(client):
    """No clock on his attention, but the CEO's own written default is one."""
    project, _, second, _ = _project(client, slug="his-lapse")
    _he_says(client, project, HIS_QUESTION)
    with db_session() as session:
        session.add(Ask(
            id=ids.new_id(ids.ASK), project_id=project["id"],
            asked_by_agent_id=project["ceo_agent_id"],
            title=f"Reopen {second['key']}?", body="It rests on R-01's findings.",
            answer_by=utcnow() - timedelta(minutes=1), status=AskStatus.LAPSED,
            lapsed_at=utcnow(), default_action=f"Reopen {second['key']}.",
            asked_in_message_id=ids.new_id(ids.MESSAGE)))

    assert _reopen(client, project, second["key"]).status_code == 200


def test_sequencing_what_he_is_talking_about_is_held(client):
    project, first, second, _ = _project(client, slug="his-edge")
    _he_says(client, project, HIS_QUESTION)

    refused = client.post(
        "/agent/requirement_edges", headers=bearer(_work_token(project)),
        json={"requirement_id": second["key"], "depends_on_requirement_id": first["key"]})

    assert refused.status_code == 409, refused.text
    assert "his decision" in refused.text


def test_the_ceo_sees_which_requirements_are_his_before_it_tries(client):
    project, first, second, third = _project(client, slug="his-view")
    _he_says(client, project, HIS_QUESTION)

    rows = {r["key"]: r for r in client.get(
        "/agent/requirements", headers=bearer(_work_token(project))).json()["requirements"]}

    assert "his_to_decide" in rows[first["key"]]
    assert "his_to_decide" in rows[second["key"]]
    assert "his_to_decide" not in rows[third["key"]]


def _open_ask(project: dict, options: list[str]) -> str:
    ask_id = ids.new_id(ids.ASK)
    with db_session() as session:
        session.add(Ask(
            id=ask_id, project_id=project["id"], asked_by_agent_id=project["ceo_agent_id"],
            title="R-02: leave it open, or put it back to done?", body="Two ways.",
            answer_by=utcnow() + timedelta(hours=1), default_action="Leave it open.",
            options=options, asked_in_message_id=ids.new_id(ids.MESSAGE)))
    return ask_id


def test_clicking_an_asks_option_is_his_approval(client):
    """The click that was read as a hold: the title says "leave it", and the
    word rules took the title for his words."""
    project, _, second, _ = _project(client, slug="his-click")
    options = ["Leave it open.", "Put it back to done."]
    ask_id = _open_ask(project, options)
    message_id = _he_says(client, project, f"Re: “R-02: leave it open, or put it back to "
                          f"done?” — {options[1]}", ask_id=ask_id, option=options[1])

    with db_session() as session:
        line = session.get(Message, message_id)
        assert (line.read_as, line.read_by) == ("approval", "chairman")
    # And it is his word: the dial is free again, the directive path open.
    assert _reopen(client, project, second["key"]).status_code == 200


def test_an_option_that_is_not_the_asks_is_refused(client):
    project, *_ = _project(client, slug="his-bad-click")
    ask_id = _open_ask(project, ["Leave it open.", "Put it back to done."])
    refused = client.post(f"/admin/projects/{project['id']}/boardroom",
                          json={"body": "Re: — something else", "ask_id": ask_id,
                                "option": "Something else"}, headers=ADMIN)
    assert refused.status_code == 422, refused.text


def test_a_pick_through_the_chairmans_model_client_is_his_decision(client):
    """The options reach his client wrapped and cut, so the pick travels as a
    number and the server turns it back into the CEO's own words."""
    from tests.selftest_invariants.test_mcp_auth import mint
    from tests.selftest_invariants.test_mcp_untrusted import call, payload

    project, *_ = _project(client, slug="his-mcp")
    ask_id = _open_ask(project, ["Leave it open.", "Put it back to done."])
    steer = mint(client, scopes=("read", "steer"))

    wrong = call(client, steer["token"], "boardroom_say",
                 {"project": "his-mcp", "body": "Re: — 3", "ask_id": ask_id, "option": 3})
    assert wrong.get("isError") is True
    posted = payload(call(client, steer["token"], "boardroom_say",
                          {"project": "his-mcp", "body": "Put it back to done.",
                           "ask_id": ask_id, "option": 2}))
    with db_session() as session:
        line = session.get(Message, posted["posted"])
        assert (line.read_as, line.read_by) == ("approval", "chairman")
