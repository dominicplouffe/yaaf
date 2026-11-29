"""Which models a class names on this install, and which provider a project's
classes resolve on.

The rules are `yaaf.runtimes.seats`, which knows no database. This is the half
that does: the install's lineups over the shipped ones, its default provider,
its per-provider concurrency ceilings, and a project's primary provider — the
one its billing credential pays. Every door, the lease, the chat lane and the
reports build their `ModelContext` here, so "what does @balanced mean on this
project" has one answer.
"""

from __future__ import annotations

import json

from fastapi import HTTPException
from sqlalchemy.orm import Session

from yaaf.core import platform
from yaaf.core.models import Project, Secret
from yaaf.runtimes import catalog
from yaaf.runtimes.providers import DEFAULT_PROVIDER, PROVIDERS
from yaaf.runtimes.seats import ModelContext

#: Setting keys (yaaf.core.platform.get_setting).
LINEUPS = "models.lineups"
#: The lineup entries yaaf picked itself, {provider: {class: model}}
#: (yaaf.core.lineup_pick): an entry is yaaf's while the lineup still names
#: the model it picked, and an administrator's once anybody names another.
AUTO_LINEUPS = "models.lineups.auto"
DEFAULT_PROVIDER_SETTING = "models.default_provider"
CEILINGS = "models.provider_ceilings"


def _json(session: Session, key: str) -> dict:
    raw = platform.get_setting(session, key)
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        value = {}
    return value if isinstance(value, dict) else {}


def lineups(session: Session) -> dict[str, dict[str, str]]:
    """The install's own lineup entries, {provider: {class: model}} — only
    what it changed; the shipped lineups sit beneath (catalog.lineup_of)."""
    stored = _json(session, LINEUPS)
    return {p: {c: m for c, m in (row or {}).items() if c in catalog.CLASSES and m}
            for p, row in stored.items() if p in PROVIDERS and isinstance(row, dict)}


def auto_picked(session: Session) -> dict[str, dict[str, str]]:
    """The lineup entries yaaf picked and nobody has changed since."""
    own = lineups(session)
    return {p: {c: m for c, m in row.items() if own.get(p, {}).get(c) == m}
            for p, row in _json(session, AUTO_LINEUPS).items() if isinstance(row, dict)}


def source(session: Session, provider: str, cls: str, *,
           own: dict | None = None, auto: dict | None = None) -> str | None:
    """Whose a class's model is: `install` (an administrator named it), `auto`
    (yaaf picked it from the key's list), `shipped`, or None when nobody has."""
    own = lineups(session) if own is None else own
    auto = auto_picked(session) if auto is None else auto
    if cls in auto.get(provider, {}):
        return "auto"
    if cls in own.get(provider, {}):
        return "install"
    return "shipped" if (PROVIDERS[provider].lineup or {}).get(cls) else None


def lineup_table(session: Session) -> list[dict]:
    """Every provider's lineup as a screen shows it: per class, the model, and
    whether it is the shipped one, the install's, or yaaf's own pick."""
    own = lineups(session)
    auto = auto_picked(session)
    out = []
    for seller in PROVIDERS.values():
        shipped = dict(seller.lineup or {})
        mine = own.get(seller.name, {})
        out.append({"provider": seller.name, "label": seller.label, "classes": {
            cls: {"model": mine.get(cls) or shipped.get(cls),
                  "shipped": shipped.get(cls),
                  "source": source(session, seller.name, cls, own=own, auto=auto)}
            for cls in reversed(catalog.CLASSES)}})
    return out


def set_lineup(session: Session, provider: str, cls: str, model: str | None, *,
               auto: bool = False) -> None:
    """Name the model a class is on a provider — or, with None, go back to the
    shipped one. Refused for a class that does not exist, and for a model that
    is not that provider's: a lineup that names another vendor's model would
    move a seat across vendors behind a label that says it stayed. `auto`
    says yaaf picked it (yaaf.core.lineup_pick); anything else makes the
    class an administrator's, whatever yaaf picked for it before."""
    if provider not in PROVIDERS:
        raise HTTPException(status_code=422, detail=f"unknown provider '{provider}'")
    if cls not in catalog.CLASSES:
        raise HTTPException(status_code=422, detail=(
            f"unknown class '{cls}' — one of {', '.join(reversed(catalog.CLASSES))}"))
    stored = _json(session, LINEUPS)
    row = dict(stored.get(provider) or {})
    if model:
        model = model.strip()
        if catalog.is_class(model):
            raise HTTPException(status_code=422, detail="a lineup names a model, not a class")
        if catalog.provider_of(model) != provider:
            raise HTTPException(status_code=422, detail=(
                f"{model} is not {PROVIDERS[provider].label}'s — a lineup names one of its "
                f"own provider's models ({provider}/<model> for one the catalog does not "
                f"list)"))
        row[cls] = model
    else:
        row.pop(cls, None)
    stored[provider] = row
    platform.set_setting(session, LINEUPS, json.dumps(stored, sort_keys=True))
    picked = _json(session, AUTO_LINEUPS)
    mine = dict(picked.get(provider) or {})
    if auto and model:
        mine[cls] = model
    else:
        mine.pop(cls, None)
    picked[provider] = mine
    platform.set_setting(session, AUTO_LINEUPS, json.dumps(picked, sort_keys=True))


def default_provider(session: Session) -> str:
    """Where a class resolves on a project that pays nobody yet, and what the
    Founder's own class resolves on before it has a credential."""
    name = platform.get_setting(session, DEFAULT_PROVIDER_SETTING)
    return name if name in PROVIDERS else DEFAULT_PROVIDER


def app_model(session: Session) -> str:
    """The model a seat runs on when neither it nor its role names one: the
    install's setting (PLAN-09), or the shipped class — so an install that has
    never chosen behaves exactly as it always has."""
    ref = (platform.get_setting(session, platform.APP_MODEL) or "").strip()
    return ref or catalog.DEFAULT_MODEL


def app_harness(session: Session) -> str | None:
    """The harness a seat runs on when neither it nor its role names one
    (PLAN-09): the install's setting, or None — the paying credential's
    default, as every install before the choice behaves."""
    value = (platform.get_setting(session, platform.APP_HARNESS) or "").strip()
    return value or None


def set_default_provider(session: Session, name: str) -> None:
    if name not in PROVIDERS:
        raise HTTPException(status_code=422, detail=(
            f"unknown provider '{name}' — one of: {', '.join(PROVIDERS)}"))
    platform.set_setting(session, DEFAULT_PROVIDER_SETTING, name)


def ceilings(session: Session) -> dict[str, int]:
    """At most how many runs on each provider run at once, where the install
    set a number — beside `max_concurrent_runs`, which is everybody's."""
    return {p: int(n) for p, n in _json(session, CEILINGS).items()
            if p in PROVIDERS and isinstance(n, int) and n > 0}


def set_ceiling(session: Session, provider: str, limit: int | None) -> None:
    if provider not in PROVIDERS:
        raise HTTPException(status_code=422, detail=f"unknown provider '{provider}'")
    stored = _json(session, CEILINGS)
    if limit:
        stored[provider] = int(limit)
    else:
        stored.pop(provider, None)
    platform.set_setting(session, CEILINGS, json.dumps(stored, sort_keys=True))


def provider_of_secret(secret: Secret | None) -> str | None:
    return (secret.provider or DEFAULT_PROVIDER) if secret is not None else None


def primary_provider(session: Session, project: Project | None,
                     billing_secret_id: str | None = None) -> str:
    """The provider a project's bare classes resolve on: the one its billing
    credential pays, else the install's default. `billing_secret_id` reads a
    draft that is not a row yet."""
    secret_id = billing_secret_id or (project.billing_secret_id if project is not None
                                      else None)
    if secret_id:
        secret = session.get(Secret, secret_id)
        if secret is not None:
            return secret.provider or DEFAULT_PROVIDER
    return default_provider(session)


def failover(session: Session, project: Project | None) -> Secret | None:
    """The fallback credential a project's class seats run on right now: its
    billing credential's breaker is open and the fallback's is not
    (yaaf.core.breakers). None while the billing credential is healthy."""
    from yaaf.core import breakers

    if project is None or not project.fallback_secret_id or not project.billing_secret_id:
        return None
    if not breakers.is_open(session, project.billing_secret_id):
        return None
    fallback = session.get(Secret, project.fallback_secret_id)
    if fallback is None or fallback.hidden_at is not None \
            or breakers.is_open(session, fallback.id):
        return None
    return fallback


#: What a coding seat runs when neither it nor its role names a model: the
#: best the coding provider sells. The install's default model is the price of
#: the talking; a factory that named a coding credential asked for the other
#: thing. A seat or a role that names a model keeps it.
CODING_MODEL = catalog.class_ref("frontier")


def seat_context(session: Session, project: Project | None, agent,
                 base: ModelContext | None = None, *, work=None) -> ModelContext:
    """The ModelContext one seat resolves in. Every seat's is the project's
    (`base`, when the caller already built it) — except a Code Factory's
    coding seat, whose classes resolve on the coding credential's provider, in
    its mode, on that provider's coding CLI.

    `work` is the run (queued or leased) being resolved, when there is one: a
    coding seat's run that is not coding (`project_credentials.codes_work`)
    resolves in the project's context like any talking seat. Without it this
    answers what the seat codes on, which is what the screens show."""
    from dataclasses import replace

    from yaaf.core import project_credentials

    base = base or context(session, project)
    coding = project_credentials.codes(session, project, agent)
    if coding is None:
        return base
    if work is not None and not project_credentials.codes_work(
            project, work.kind, work.trigger, work.task_id):
        return base
    name = coding.provider or DEFAULT_PROVIDER
    return replace(base, provider=name,
                   modes={**base.modes, name: project_credentials.mode_of(project, coding)},
                   app_model=CODING_MODEL,
                   app_harness=project_credentials.coding_harness(name))


def seat(session: Session, project: Project | None, agent, *, runtime: str | None = None,
         base: ModelContext | None = None, work=None):
    """What `agent` runs on here: `seats.seat_for`, in the seat's own context.
    Every reader that resolves a project's seats asks this, so a coding seat
    is the same seat on the Team page, in the spend report and at the lease."""
    from yaaf.runtimes.seats import seat_for
    from yaaf.server.contextpack import role_version_for

    return seat_for(agent, role_version_for(session, agent), runtime=runtime,
                    context=seat_context(session, project, agent, base, work=work))


def context(session: Session, project: Project | None = None, *,
            provider: str | None = None, modes: dict[str, str] | None = None,
            fallback: bool | None = None) -> ModelContext:
    """A project's ModelContext — or, with no project, the install's (a role
    door, the Founder) on `provider` when one is named."""
    from yaaf.core import web_search

    if modes is None and project is not None:
        from yaaf.core import project_credentials

        modes = {}
        for name, secret in project_credentials.held(session, project,
                                                     fallback=fallback).items():
            modes[name] = (project.billing_mode if secret.id == project.billing_secret_id
                           else secret.llm_mode or "api_key")
        # The install's own key also pays its provider here (PLAN-09):
        # a project that never assigned a key still runs, on the app's.
        payer = platform.install_key(session)
        if payer is not None and payer.provider not in modes:
            modes[payer.provider or DEFAULT_PROVIDER] = payer.llm_mode or "api_key"
    if provider is None:
        moved = failover(session, project)
        provider = (moved.provider or DEFAULT_PROVIDER) if moved is not None \
            else primary_provider(session, project)
    return ModelContext(provider=provider,
                        lineups=lineups(session), modes=modes or {},
                        platform_search=web_search.configured(session),
                        app_model=app_model(session), app_harness=app_harness(session))


def resolve(session: Session, ref: str | None, project: Project | None = None, *,
            provider: str | None = None) -> str | None:
    """The concrete model `ref` names on this project (or on `provider`)."""
    return context(session, project, provider=provider).resolve(ref)
