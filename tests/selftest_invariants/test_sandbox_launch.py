"""Invariant selftests: what a sandbox is handed fits through exec, and a
sandbox that cannot start is said so, once.

1 December 2026, Abani Audit v5. The plugin's fifteen skills rode into every
container inside one environment variable, YAAF_TOOL_PERMISSIONS, body and all.
They grew to 133 KB; Linux will not start a process handed one variable over
128 KiB. Every container of the project died at exec, "argument list too
long", before a line of yaaf ran. Runs retried into it three times a wake, the
chat session restarted into it every ten minutes, and the boardroom told the
chairman 24 times that a new session would pick his message up.

The lines these tests hold:

  * permissions, skills included, travel as a staged file, in both lanes; the
    variable is not sent
  * the entry script reads the staged file
  * an environment the kernel would refuse is refused by name before Docker
    is asked, and the run is not retried; the chairman is told once
  * the boardroom says a session broke once per line of his, and says a CEO
    that cannot start cannot start
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.conftest import ADMIN, live_token, make_project
from yaaf.core.db import db_session
from yaaf.core.models import Agent, Message, Project, Run, RunQueue, RunStatus, utcnow
from yaaf.runner import chat, daemon, sandbox
from yaaf.runner.backends.agent_sdk import SandboxBackend
from yaaf.runner.types import RunJob

#: Roughly the plugin's playbook on the day: fifteen skills, 133 KB.
SKILLS = [{"name": f"ppc-{n}", "description": "x", "body": "y" * 9_000} for n in range(15)]


def _job(tmp_path: Path, permissions: dict) -> RunJob:
    job = RunJob(run_id="run_launch", project_id="p", agent_id="a", kind="agent_run",
                 trigger={}, task_id=None, attempt=1, api_base_url="http://api",
                 api_token="t")
    job.workspace_dir = str(tmp_path)
    job.tool_permissions = permissions
    return job


def test_permissions_travel_as_a_staged_file_not_a_variable(tmp_path):
    seen = {}

    def run_agent(**kwargs):
        seen.update(kwargs)
        return 1, ""

    with patch("yaaf.runner.sandbox.run_agent", run_agent):
        SandboxBackend().execute(_job(tmp_path, {"skills": SKILLS, "web": True}))

    assert "YAAF_TOOL_PERMISSIONS" not in seen["env"]
    staged = json.loads((tmp_path / ".yaaf" / "tool_permissions-run_launch.json").read_text())
    assert staged["web"] is True and len(staged["skills"]) == 15
    sandbox.check_launchable(seen["env"])  # what is sent fits


def test_the_entry_script_reads_the_staged_file(tmp_path, monkeypatch):
    pytest.importorskip("claude_agent_sdk")
    monkeypatch.setenv("YAAF_API_BASE_URL", "http://api:8080")
    monkeypatch.setenv("YAAF_API_TOKEN", "test-token")
    monkeypatch.setenv("YAAF_RUN_ID", "run_launch")
    monkeypatch.delenv("YAAF_TOOL_PERMISSIONS", raising=False)
    import yaaf.runner.sandbox_entry as entry

    entry = importlib.reload(entry)
    (tmp_path / "tool_permissions-run_launch.json").write_text(
        json.dumps({"skills": SKILLS[:2], "web": True}))
    monkeypatch.setattr(entry, "STAGING", tmp_path)

    assert entry._permissions() == {"skills": SKILLS[:2], "web": True}


def test_an_environment_the_kernel_would_refuse_is_refused_by_name(tmp_path):
    big = {"YAAF_FILE_CRED__DUMP": "z" * (130 * 1024)}
    with pytest.raises(sandbox.LaunchRefused, match="YAAF_FILE_CRED__DUMP"):
        sandbox.check_launchable(big)

    job = _job(tmp_path, {})
    job.billing_env = big
    with patch("docker.from_env") as docker_from_env:
        result = SandboxBackend().execute(job)
    assert docker_from_env.called is False  # Docker was never asked
    assert (result.ok, result.error_kind) == (False, "launch")
    assert "128 KiB" in result.summary


def _refused_run(project: dict) -> Run:
    run_id, _ = live_token(project["id"], project["ceo_agent_id"])
    with db_session() as session:
        run = session.get(Run, run_id)
        run.status, run.finished_at = RunStatus.FAILED, utcnow()
        run.error_kind = "launch"
        run.summary = "not started: the sandbox variable X is 133,166 bytes"
    return run_id


def test_a_refused_launch_is_not_retried_and_he_is_told_once(client):
    project = make_project(client, slug="launch")
    told = []
    with patch("yaaf.server.notify.chairman_notify",
               lambda *a, **k: told.append(a[2])):
        for _ in range(3):
            run_id = _refused_run(project)
            with db_session() as session:
                daemon._retry_failed_run(session, session.get(Run, run_id))

    with db_session() as session:
        assert session.query(RunQueue).filter_by(project_id=project["id"]).count() == 0
    assert told == ["Agents cannot start"]


def _boardroom(project: dict) -> list[str]:
    with db_session() as session:
        return [m.body for m in session.query(Message).filter_by(project_id=project["id"])
                .filter(Message.sender_agent_id.is_(None), Message.sender_user_id.is_(None))
                .order_by(Message.created_at)]


def test_a_broken_session_is_announced_once_per_line_of_his(client):
    project = make_project(client, slug="launch-room")
    client.post(f"/admin/projects/{project['id']}/boardroom",
                json={"body": "where is the plan?"}, headers=ADMIN)

    for _ in range(3):
        with db_session() as session:
            chat.say_session_broke(session, session.get(Project, project["id"]),
                                   "its container stopped")
    assert len([b for b in _boardroom(project) if "ended before" in b]) == 1

    with db_session() as session:
        chat.say_session_broke(session, session.get(Project, project["id"]),
                               "not started: too big", cannot_start=True)
    said = _boardroom(project)
    assert "The CEO cannot start (not started: too big)" in said[-1]
    assert "pick your message up" not in said[-1]


def test_the_chat_session_stages_permissions_and_skills(client):
    project = make_project(client, slug="launch-chat")
    with db_session() as session:
        row = session.get(Project, project["id"])
        ceo = session.get(Agent, project["ceo_agent_id"])
        with patch.object(chat, "stash_context_doc", return_value=""), \
             patch("yaaf.runner.daemon._offer_plugin_skills",
                   lambda s, p, job: job.tool_permissions.update(skills=SKILLS)):
            launch, run_id = chat._prepare_session(session, row, ceo)

    assert "YAAF_TOOL_PERMISSIONS" not in launch["env"]
    sandbox.check_launchable(launch["env"])
    workspace = Path(launch["workspace_dir"])
    staged = json.loads((workspace / ".yaaf" / f"tool_permissions-{run_id}.json").read_text())
    assert len(staged["skills"]) == 15
    assert (workspace / ".claude" / "skills" / "ppc-0" / "SKILL.md").exists()
