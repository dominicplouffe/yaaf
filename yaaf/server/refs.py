"""Every name the platform hands an agent works wherever it names that thing.

The platform shows agents requirements as keys ("R-01"), changes as numbers
("#12"), teams and colleagues by name, and the rooms they talk in by kind. The
routes took internal ids. So an agent that used the name it had just been
handed was refused, and a CEO filing its plan with ``depends_on: ["R-01"]`` (the
key the propose answer had returned a moment earlier) lost the run to it.

Each route used to own its lookup, so each one could disagree. This module is
the one place a reference is read. It runs at the door of every ``/agent`` call
(`ResolvingRoute`), before the route sees the request, and rewrites any field
that names a thing — in the path, the query or the JSON body — from the name
to the id, by the field's own name:

  ``...requirement_id``, ``depends_on``  a requirement, by key ("R-01", "r1")
  ``...change_id``                       a change, by number ("#12", "12")
  ``...team_id``                         a team, by name
  ``...agent_id``                        a colleague, by name ("CEO" too)
  ``...channel_id``                      a room: "boardroom", "leadership",
                                         "team" (your own) or a team's name

Only an exact, unique match is rewritten. Anything else is left as it came,
so the route refuses it as before (`policy.Correctable`), and nothing is
guessed: a reference resolves to the thing it names or to nothing. A route
that wants a name added should add it here, not grow its own lookup.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from yaaf.core import ids
from yaaf.core.models import (
    Agent,
    AgentKind,
    Change,
    Channel,
    ChannelKind,
    Requirement,
    Run,
    RunStatus,
    Team,
)

log = logging.getLogger("yaaf.refs")

_KEY = re.compile(r"^\s*r\s*-?\s*(\d{1,4})\s*$", re.IGNORECASE)
_NUMBER = re.compile(r"^\s*#?\s*(\d{1,7})\s*$")


def _requirement(session: Session, project_id: str, _agent: Agent, ref: str) -> str | None:
    found = _KEY.match(ref)
    if not found:
        return None
    key = f"R-{int(found.group(1)):02d}"
    return session.execute(
        select(Requirement.id).where(Requirement.project_id == project_id,
                                     Requirement.key == key)
    ).scalar_one_or_none()


def _change(session: Session, project_id: str, _agent: Agent, ref: str) -> str | None:
    found = _NUMBER.match(ref)
    if not found:
        return None
    return _one(session.execute(
        select(Change.id).where(Change.project_id == project_id,
                                Change.number == int(found.group(1)))
    ).scalars().all())


def _team(session: Session, project_id: str, _agent: Agent, ref: str) -> str | None:
    return _one(session.execute(
        select(Team.id).where(Team.project_id == project_id,
                              func.lower(Team.name) == ref.strip().lower())
    ).scalars().all())


def _agent_named(session: Session, project_id: str, _agent: Agent, ref: str) -> str | None:
    name = ref.strip().lower()
    rows = session.execute(
        select(Agent.id).where(Agent.project_id == project_id,
                               func.lower(Agent.name) == name)
    ).scalars().all()
    if not rows and name == "ceo":
        rows = session.execute(
            select(Agent.id).where(Agent.project_id == project_id,
                                   Agent.kind == AgentKind.CEO)
        ).scalars().all()
    return _one(rows)


def _channel(session: Session, project_id: str, agent: Agent, ref: str) -> str | None:
    name = ref.strip().lower().removeprefix("#")
    name = re.sub(r"\s+(room|channel)$", "", name)
    channels = session.execute(
        select(Channel).where(Channel.project_id == project_id)
    ).scalars().all()
    if name in (ChannelKind.BOARDROOM, ChannelKind.LEADERSHIP):
        return _one([c.id for c in channels if c.kind == name])
    if name in (ChannelKind.TEAM, "my team", "team room"):
        return _one([c.id for c in channels
                     if c.kind == ChannelKind.TEAM and c.team_id == agent.team_id
                     and agent.team_id is not None])
    team = _team(session, project_id, agent, name)
    if team is None:
        return None
    return _one([c.id for c in channels if c.kind == ChannelKind.TEAM and c.team_id == team])


def _one(rows: list[str]) -> str | None:
    return rows[0] if len(rows) == 1 else None


#: (field-name suffix, the id prefix that means "already an id", resolver).
#: Longest suffix first, so `depends_on_requirement_id` is a requirement.
KINDS: list[tuple[str, str, Callable[[Session, str, Agent, str], str | None]]] = [
    ("requirement_id", ids.REQUIREMENT, _requirement),
    ("depends_on", ids.REQUIREMENT, _requirement),
    ("change_id", ids.CHANGE, _change),
    ("channel_id", ids.CHANNEL, _channel),
    ("team_id", ids.TEAM, _team),
    ("agent_id", ids.AGENT, _agent_named),
]


def _kind_of(field: str):
    for suffix, prefix, resolve in KINDS:
        if field == suffix or field.endswith("_" + suffix):
            return prefix, resolve
    return None


def resolve(session: Session, project_id: str, agent: Agent, field: str,
            value: Any) -> Any:
    """`value` with every name in it swapped for the id it names, where `field`
    says what it names. Ids, unknown names and values of any other shape come
    back unchanged."""
    kind = _kind_of(field)
    if kind is None:
        return value
    prefix, resolver = kind
    if isinstance(value, list):
        return [resolve(session, project_id, agent, field, v) for v in value]
    if not isinstance(value, str) or not value.strip() or value.startswith(prefix + "_"):
        return value
    found = resolver(session, project_id, agent, value)
    if found is None:
        return value
    log.info("resolved %s=%r to %s", field, value, found)
    return found


def _resolve_mapping(session: Session, project_id: str, agent: Agent,
                     data: dict) -> tuple[dict, bool]:
    out, changed = {}, False
    for field, value in data.items():
        new = resolve(session, project_id, agent, field, value)
        changed = changed or new != value
        out[field] = new
    return out, changed


def _caller(session: Session, request: Request) -> tuple[str, Agent] | None:
    """The project and agent behind the request's run token, or None — in
    which case nothing is rewritten and `run_auth` refuses the call as ever."""
    from yaaf.core.tokens import hash_token

    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    run = session.execute(
        select(Run).where(Run.token_hash == hash_token(token.strip()),
                          Run.status == RunStatus.RUNNING)
    ).scalar_one_or_none()
    if run is None or run.token_revoked or not run.agent_id:
        return None
    agent = session.get(Agent, run.agent_id)
    return (run.project_id, agent) if agent is not None else None


def _rewrite(request: Request, body: bytes) -> tuple[dict, list, bool, bytes] | None:
    """The resolved path params, query items, whether the query changed, and
    body — or None when there is nothing to rewrite. Blocking database work:
    call it from a worker thread, never on the event loop."""
    from yaaf.core.db import db_session

    with db_session() as session:
        caller = _caller(session, request)
        if caller is None:
            return None
        project_id, agent = caller

        path, path_changed = _resolve_mapping(session, project_id, agent,
                                              dict(request.path_params))
        query_items = [(k, resolve(session, project_id, agent, k, v))
                       for k, v in request.query_params.multi_items()]
        query_changed = query_items != list(request.query_params.multi_items())

        new_body = body
        if body and request.headers.get("content-type", "").startswith("application/json"):
            try:
                data = json.loads(body)
            except ValueError:
                data = None
            if isinstance(data, dict):
                data, body_changed = _resolve_mapping(session, project_id, agent, data)
                if body_changed:
                    new_body = json.dumps(data).encode()

    if not (path_changed or query_changed or new_body is not body):
        return None
    return path, query_items, query_changed, new_body


async def resolve_request(request: Request) -> Request:
    """The same request, with every name in its path, query and JSON body
    swapped for the id it names. The route reads the result and never knows.

    The lookups run in a worker thread. On the event loop, a wait for a pooled
    connection froze the whole API: on 30 November 2026 it stopped answering
    /healthz for 90 seconds, three times in an hour, and the watchdog
    restarted it each time."""
    from starlette.concurrency import run_in_threadpool
    from starlette.datastructures import QueryParams

    body = await request.body()
    rewritten = await run_in_threadpool(_rewrite, request, body)
    if rewritten is None:
        return request
    path, query_items, query_changed, new_body = rewritten
    # Request state lives in scope["state"]. Touch it first so the copy shares
    # the one dict: the run id `run_auth` records there is what the refusal
    # handler, which holds the ORIGINAL request, counts against.
    request.state  # noqa: B018
    scope = dict(request.scope)
    scope["path_params"] = path
    if query_changed:
        scope["query_string"] = str(QueryParams(query_items)).encode()
    if new_body is not body:
        scope["headers"] = [(k, v) for k, v in scope["headers"] if k != b"content-length"] + [
            (b"content-length", str(len(new_body)).encode())]
    resolved = Request(scope, request.receive)
    resolved._body = new_body
    return resolved


class ResolvingRoute(APIRoute):
    """The agent surface's route class: names are resolved before any route
    or dependency reads the request."""

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def resolving(request: Request) -> Response:
            return await handler(await resolve_request(request))

        return resolving
