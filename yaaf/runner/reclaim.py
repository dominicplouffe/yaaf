"""Giving a stopped project's disk back, when its chairman asked for that.

The chairman answers "delete the workspace?" as he stops the project
(`admin.stop_project`). The API can only write the answer down: workspaces are
mounted read-only into it, and the runner made every tree in there. So the
deletion is the runner's, here, a few seconds later.

What goes is everything under the workspaces root that belongs to the project:
its working tree, each seat's own checkout, and the chat's scratch folder.
What stays is everything a stopped project is still read for — published
deliverables, traces, contexts and evidence are in the artifact store, and the
record is in the database.

Three refusals, each because the alternative deletes something still in use:

* Only a STOPPED project. The request is a column, and a column can be set by
  a bad migration or a hand in psql; a running project's tree is never
  reclaimed on its say-so.
* Not while a run is alive in the tree. Stopping revokes runs, it does not end
  them: each one still stashes its trace and writes its usage on the way out,
  from files in the workspace.
* A run that will never end does not hold the disk for ever. The janitor reaps
  dead runs only for a running project, so a run orphaned by a runner crash on
  a stopped one stays RUNNING; a heartbeat older than the lease is treated
  here as what it is.
"""
from __future__ import annotations

import logging
import shutil
from datetime import UTC, timedelta
from pathlib import Path

from sqlalchemy import select

from yaaf.core import ids
from yaaf.core.config import settings
from yaaf.core.db import db_session
from yaaf.core.models import AuditLog, Project, ProjectStatus, Run, RunStatus, utcnow

log = logging.getLogger(__name__)

#: How often the runner looks for a workspace to give back. "Right away" to a
#: person, and one indexed-by-nothing query on a table of a few hundred rows.
TICK_S = 5.0

#: Projects whose deletion failed in this process, so the reason is logged once
#: rather than every tick for as long as the disk refuses.
_complained: set[str] = set()


def trees(slug: str) -> list[Path]:
    """Every folder under the workspaces root that is this project's alone."""
    root = Path(settings().workspaces_root)
    return [root / slug, root / f"{slug}-chat", root / ".seats" / slug]


def _in_use(session, project_id: str) -> bool:
    lease = timedelta(seconds=settings().lease_ttl_s)
    now = utcnow()
    for run in session.execute(
        select(Run).where(Run.project_id == project_id, Run.status == RunStatus.RUNNING)
    ).scalars():
        beat = run.heartbeat_at
        if beat is None:
            return True
        if beat.tzinfo is None:
            beat = beat.replace(tzinfo=UTC)
        if now - beat <= lease:
            return True
    return False


def reclaim_once() -> list[str]:
    """Delete every workspace that is asked for and free to go. Returns the
    slugs it deleted."""
    with db_session() as session:
        due = [row for (row,) in session.execute(
            select(Project.id).where(
                Project.workspace_delete_requested_at.is_not(None),
                Project.workspace_deleted_at.is_(None),
                Project.status == ProjectStatus.STOPPED))]
    done = []
    for project_id in due:
        try:
            with db_session() as session:
                project = session.get(Project, project_id)
                if project is None or project.status != ProjectStatus.STOPPED \
                        or _in_use(session, project.id):
                    continue
                root = Path(settings().workspaces_root).resolve()
                removed = []
                for tree in trees(project.slug):
                    if tree.name == f"{project.slug}-chat" and session.execute(
                            select(Project.id).where(Project.slug == tree.name)
                    ).first() is not None:
                        # Another project's own tree, by the accident of its
                        # name: "acme-chat" is also where acme's chat works.
                        continue
                    # A slug is [a-z0-9-], so this cannot fire; it is here
                    # because the line below it is `rmtree`.
                    if root not in tree.resolve().parents:
                        raise RuntimeError(f"{tree} is not inside {root}")
                    if tree.is_symlink():
                        tree.unlink()
                        removed.append(tree.name)
                    elif tree.exists():
                        shutil.rmtree(tree)
                        removed.append(str(tree.relative_to(root)))
                project.workspace_deleted_at = utcnow()
                session.add(AuditLog(
                    id=ids.new_id(ids.AUDIT), project_id=project.id, actor="runner",
                    action="project.workspace_deleted", entity="project",
                    entity_id=project.id, detail={"removed": removed}))
                done.append(project.slug)
                _complained.discard(project_id)
                log.info("deleted the workspace of stopped project %s: %s",
                         project.slug, ", ".join(removed) or "nothing was there")
        except Exception:
            # Not marked deleted, so the next tick tries again: a half-removed
            # tree reported as gone would be disk nobody knows to look for.
            if project_id not in _complained:
                _complained.add(project_id)
                log.warning("could not delete the workspace of project %s; will keep "
                            "trying", project_id, exc_info=True)
    return done


def reclaim_loop() -> None:  # pragma: no cover - thin loop
    import time

    while True:
        try:
            reclaim_once()
        except Exception:
            log.warning("workspace reclaim tick failed", exc_info=True)
        time.sleep(TICK_S)
