"""FastAPI application factory.

The one piece of cross-cutting behavior that matters lives here: a
:class:`~yaaf.server.policy.Refusal` raised anywhere in the agent API is
returned as a structured error *and counted against the run's refusal cap*.
An agent that hits the cap has its token revoked mid-run — refuse-rephrase-
retry loops die in five calls, not five hundred.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from yaaf.core.constitution import effective
from yaaf.core.db import db_session
from yaaf.core.models import Run, RunKind, utcnow
from yaaf.server.policy import Refusal, counted

log = logging.getLogger("yaaf.api")

#: Refusal timestamps per resident chat session, newest last. A chat run row
#: lives for days, so the lifetime count on the row is the wrong number to cap:
#: five mistakes spread across a week would revoke the boardroom, drop the
#: chairman's reply into stderr and leave the room silent with no explanation.
#: Loop protection wants a rate. Held in the process rather than the database
#: because it is a backstop, not a record — the durable count stays on the run
#: row for the Runs page, and a restart forgiving an old window is the failure
#: direction we want.
_CHAT_REFUSALS: dict[str, list[float]] = {}
CHAT_REFUSAL_WINDOW_S = 3600.0


#: Corrections (`policy.Correctable`, and the platform's own 5xx) per run,
#: inside the same trailing window. They spend nothing, so something else must
#: stop a run that corrects the same call forever: this ceiling, set far above
#: the refusal cap because each one is the agent doing what it was told. Held
#: in the process for the reasons `_CHAT_REFUSALS` is.
_CORRECTIONS: dict[str, list[float]] = {}
CORRECTION_CEILING = 20


def _recent(store: dict[str, list[float]], run_id: str) -> int:
    """Hits for this run inside the trailing window, counting the one being
    handled now."""
    now = time.monotonic()
    hits = [t for t in store.get(run_id, []) if now - t < CHAT_REFUSAL_WINDOW_S]
    hits.append(now)
    store[run_id] = hits
    # Runs end; their windows should not outlive the process for them.
    if len(store) > 256:
        for stale in [k for k, v in store.items()
                      if not v or now - v[-1] > CHAT_REFUSAL_WINDOW_S]:
            store.pop(stale, None)
    return len(hits)


def _recent_refusals(run_id: str) -> int:
    """Refusals this chat session has hit inside the trailing window, counting
    the one being handled now."""
    return _recent(_CHAT_REFUSALS, run_id)


def count_refusal(run_id: str | None, exc: Refusal, method: str, path: str) -> int | None:
    """Count one refusal against its run's cap, revoking the token at the cap,
    and return how many it has left (None when no run made the call).

    The exception handler is the usual caller. The other is a door that must
    answer a refusal in its own protocol rather than as an HTTP error — the
    data source gateway answers MCP clients, which read a JSON-RPC result, not a
    403 — and a refusal answered that way must cost exactly what a 403 costs,
    or a denied tool becomes a free thing to retry.

    A correction (`policy.counted` is False) is recorded the same way — the
    Runs page and the boardroom's redraft check both read `last_refusal` — but
    spends nothing: `remaining` comes back as it stood, and only the far higher
    `CORRECTION_CEILING` revokes."""
    remaining = None
    if run_id is not None:
        with db_session() as session:
            run = session.get(Run, run_id)
            if run is not None:
                run.last_refusal = exc.message[:500]
                run.last_refusal_route = path[:200]
                run.last_refusal_at = utcnow()
                run.last_refusal_cleared_at = None
                try:
                    cap = effective(session, run.project_id).refusal_cap_per_run
                except LookupError:
                    cap = 5
                if not counted(exc):
                    if _recent(_CORRECTIONS, run.id) >= CORRECTION_CEILING:
                        # The loop itself is the wall: this one call counts,
                        # so the run ends as refused rather than as killed —
                        # nobody pressed a kill switch.
                        run.refusal_count += 1
                        run.token_revoked = True
                        remaining = 0
                    elif run.kind == RunKind.CHAT_SESSION:
                        live = [t for t in _CHAT_REFUSALS.get(run.id, [])
                                if time.monotonic() - t < CHAT_REFUSAL_WINDOW_S]
                        remaining = max(0, cap - len(live))
                    else:
                        remaining = max(0, cap - run.refusal_count)
                    log.warning("correction %s on %s %s (run=%s, not counted): %s",
                                exc.status_code, method, path, run_id, exc.message)
                    return remaining
                run.refusal_count += 1
                # The cap is "refusals this run", and a chat session is one
                # run row that lives for days. Counted over a lifetime it
                # meant five mistakes spread across a week revoked the
                # boardroom — the chairman's reply was then dropped into
                # stderr and the room went silent. Loop protection wants a
                # rate, not a total; the lifetime count stays on the row
                # because the Runs page is right to show it.
                if run.kind == RunKind.CHAT_SESSION:
                    hits = _recent_refusals(run.id)
                    remaining = max(0, cap - hits)
                    if hits >= cap:
                        run.token_revoked = True
                else:
                    remaining = max(0, cap - run.refusal_count)
                    if run.refusal_count >= cap:
                        run.token_revoked = True
    # Every wall an agent hits, in the operator's log. Until this line, a
    # refusal existed only inside the run that died of it — the platform
    # could refuse the same agent the same way for a week and the only
    # trace was a banner that needs three terminated runs to appear.
    log.warning("refusal %s on %s %s (run=%s, %s left): %s",
                exc.status_code, method, path, run_id,
                "?" if remaining is None else remaining, exc.message)
    return remaining


def refusal_text(exc: Refusal, remaining: int | None) -> str:
    if not counted(exc):
        if remaining == 0:
            return exc.message + (
                " [Your run token has been revoked: this run kept making calls the "
                "platform could not take, long past the point of fixing them one at "
                "a time. End the run and say in your summary what you were trying "
                "to do; the next run starts clean.]")
        if exc.status_code >= 500:
            return exc.message + (" [The platform's fault, not yours: not counted "
                                  "against this run. Carry on with other work.]")
        return exc.message + (" [Not counted against this run: correct the call "
                              "and make it again.]")
    if remaining == 0:
        return exc.message + (
            " [Your run token has been revoked: too many refused calls this run. "
            "Rephrasing a refused request is not a strategy — the rule is the rule.]"
        )
    return exc.message


class _Compressed:
    """gzip for everything worth compressing, which is nearly everything here.

    The API speaks JSON and the screen is a JavaScript bundle: both shrink by
    five to ten times, and a Deliverables screenful went over the wire
    uncompressed until this. Level 6 rather than Starlette's 9 — almost all of
    the size for a fraction of the CPU.

    One route is left alone: a file's own bytes (`/files/content`). They are
    whatever an agent wrote — often already compressed, sometimes a 120 MB
    render — and squeezing them again on a request thread buys nothing. Routed
    by path rather than by content type, because the content-type exclusion
    only exists in Starlette 1.5+ and this has to start on any version the
    dependency range allows.

    No BREACH exposure: that needs a compressed body holding a secret beside
    attacker-chosen text, fetched with credentials a browser attaches on its
    own. The chairman's API and MCP authenticate by bearer header, which no
    cross-site request carries; the OAuth pages echo their parameters but hold
    no secret in the body — the code leaves in a redirect header.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=1024, compresslevel=6)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].endswith("/files/content"):
            await self.app(scope, receive, send)
            return
        await self.gzip(scope, receive, send)


def _web_dist() -> Path | None:
    candidate = Path(os.environ.get("YAAF_WEB_DIST", "web/dist"))
    return candidate if (candidate / "index.html").is_file() else None


def create_app() -> FastAPI:
    from yaaf.server import mcp
    from yaaf.server.api import admin, agent, auth, founder, me, oauth, observe, webhooks, ws
    from yaaf.server.api import plugins as plugin_api
    from yaaf.server.api import settings as app_settings
    from yaaf.server.mcp import oauth_server

    app = FastAPI(title="yaaf", version="0.1.0")
    app.include_router(agent.router, prefix="/agent", tags=["agent"])
    # People sign in here: the dashboard's password and session, the CLI's
    # personal token, and a person's own credentials.
    app.include_router(auth.router, prefix="/auth", tags=["auth"])
    app.include_router(admin.router, prefix="/admin", tags=["admin"])
    # The signed-in person's own state (their snoozes), never a project's.
    app.include_router(me.router, prefix="/me", tags=["me"])
    # The founding conversation, before a project exists. Signed in like the
    # rest of the chairman surface; mounted under /admin so it shares that auth
    # rather than growing a second one.
    app.include_router(founder.router, prefix="/admin/founder", tags=["founder"])
    # App-wide settings: the model credential and the Slack connection every
    # project inherits. Mounted under /admin for the same reason the Founder is
    # — one sign-in, not a second one.
    app.include_router(app_settings.router, prefix="/admin/settings", tags=["settings"])
    # Factory plugins and the kinds a project may be created as. Mounted under
    # /admin so it shares that sign-in; installing is the instance admin's.
    app.include_router(plugin_api.router, prefix="/admin", tags=["plugins"])
    app.include_router(observe.router, prefix="/observe", tags=["observe"])
    # Unauthenticated by bearer-token design: senders sign each body with a
    # chairman-provisioned secret instead. See yaaf.server.api.webhooks.
    app.include_router(webhooks.router, prefix="/webhooks", tags=["webhooks"])
    # Also unauthenticated by design: the browser redirect back from an MCP
    # data source's authorization server, credentialed by a single-use state
    # parameter instead. See yaaf.server.api.oauth.
    app.include_router(oauth.router, prefix="/oauth", tags=["oauth"])
    # Live-update sockets: a latency hint over the SPA's polling, never a
    # replacement for it (mirrors LISTEN/NOTIFY over the dispatcher's floor).
    app.include_router(ws.router, tags=["ws"])
    # yaaf as an MCP server: the chairman's surface for a model client. Its own
    # principal, never a person's own credential — see yaaf/server/mcp/auth.py.
    app.include_router(mcp.router, prefix="/mcp", tags=["mcp"])
    # Its OAuth half: discovery at the root (unauthenticated by spec — a client
    # that cannot read these cannot learn how to authenticate), and the consent
    # flow beside the data-source callback that already lives under /oauth.
    app.include_router(oauth_server.well_known, tags=["mcp"])
    app.include_router(oauth_server.router, prefix="/oauth", tags=["mcp"])
    # Both documents above are built from the advertised origin, so an origin
    # only this network can resolve is published as fact and breaks the
    # connector somewhere we get no report from. See unroutable_base_url.
    # Said once, at boot, because the person it is for is reading a deploy log
    # wondering why the value in their shell profile stopped working.
    if os.environ.get("YAAF_ADMIN_TOKEN"):
        log.warning(
            "YAAF_ADMIN_TOKEN is set and is no longer read: the admin token was "
            "retired. People sign in with an account; a box with no "
            "admin yet gets one with `yaaf users bootstrap --email you@example.com`.")
    stranded = oauth_server.unroutable_base_url()
    if stranded:
        log.warning(
            "YAAF_PUBLIC_BASE_URL is unset, so OAuth discovery advertises %s — "
            "an origin an inbound client (claude.ai) cannot resolve, which it "
            "reports only as a failure to register. Set it to this install's "
            "browser-facing origin.", stranded)

    @app.exception_handler(Refusal)
    def refusal_handler(request: Request, exc: Refusal) -> JSONResponse:
        remaining = count_refusal(getattr(request.state, "run_id", None), exc,
                                  request.method, request.url.path)
        body = {"error": refusal_text(exc, remaining)}
        if remaining is not None:
            body["refusals_remaining"] = remaining
        return JSONResponse(status_code=exc.status_code, content=body)

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        """Can this server do real work? /healthz says only that the process
        is alive, which a box whose migrations never ran also is. This reads
        one row from a table every install has, so a missing schema or an
        unreachable database answers 503 instead of 200. The reason stays in
        the log: this route needs no sign-in, so it names no host or table."""
        from sqlalchemy import select

        from yaaf.core.models import Project

        try:
            with db_session() as session:
                session.execute(select(Project.id).limit(1)).all()
        except Exception:
            log.exception("readiness check failed")
            return JSONResponse({"ok": False, "database": "unavailable"}, status_code=503)
        return JSONResponse({"ok": True, "database": "ok"})

    dist = _web_dist()
    if dist is not None:
        # Registered before the mount so it wins. The mount's own trailing-
        # slash redirect is absolute and built from the scheme uvicorn sees,
        # which behind a TLS-terminating proxy is http — so /app sent the
        # browser to http://host/app/, a plain-http hop on an https site. A
        # relative Location keeps whatever scheme the browser is already on.
        @app.get("/app", include_in_schema=False)
        def app_slash() -> RedirectResponse:
            return RedirectResponse("/app/")

        app.mount("/app", StaticFiles(directory=dist, html=True), name="app")

        # The SPA shell must never be cached: hashed assets change every build,
        # and a stale index.html means a stale UI over a new backend.
        @app.middleware("http")
        async def no_cache_shell(request: Request, call_next):
            response = await call_next(request)
            if request.url.path in ("/app", "/app/", "/app/index.html"):
                response.headers["Cache-Control"] = "no-store"
            return response

        @app.get("/")
        def root() -> RedirectResponse:
            return RedirectResponse("/app/")

        # The SPA declares its own icon, so this is for the pages that can't:
        # /docs and any bare-root request, both of which fall back to the
        # well-known path. Served as SVG regardless of the .ico spelling —
        # browsers dispatch on the content type, and every engine that asks
        # for a favicon today renders SVG.
        @app.get("/favicon.ico", include_in_schema=False)
        def favicon() -> FileResponse:
            return FileResponse(dist / "favicon.svg", media_type="image/svg+xml")
    else:

        @app.get("/")
        def root() -> dict:
            return {
                "service": "yaaf",
                "version": app.version,
                "note": "The web UI is not built (web/dist missing). "
                        "Use the `yaaf` CLI, or browse the API at /docs.",
                "health": "/healthz",
                "api_docs": "/docs",
            }

    # Last, so it is outermost and compresses what every other layer produced.
    app.add_middleware(_Compressed)
    return app
