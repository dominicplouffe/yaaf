"""The budget as a plan, and the conversation when the plan is wrong.

A budget and a wall are different objects, and this platform used one number
for both. Because crossing the monthly cap paused the project — runs revoked,
queue purged — the cap was not a plan anybody worked to, it was a cliff
everybody stood back from. Three separate CEOs, on three separate projects,
refused money their chairman offered them. That looks like timidity and is
actually arithmetic: when going over is fatal, the winning move is always to
promise less and spend less than you might need.

The damage was not the underspend. It was that a safe number and an honest
number are indistinguishable from outside, so no figure the desk produced
could be trusted, and the chairman said so: "the confidence in the entire
harness of yaaf is lost."

So there are two numbers now. The **budget** is the educated guess, sized by
how much the project matters; crossing it obliges a report and stops nothing.
The **hard stop** — budget × `hard_stop_multiple` — is the runaway protection,
and it is the only thing that ever pauses a project.

And there is a third move that did not exist before: *spend it and account for
it*. The platform writes the facts from the ledger, the CEO writes why, the
chairman decides whether the number was wrong or the work was. Nobody
negotiates the numbers, because nobody wrote them.
"""

from __future__ import annotations

import logging
from typing import NamedTuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from yaaf.core import ids
from yaaf.core.constitution import ConstitutionDoc
from yaaf.core.models import (
    BudgetOverrun,
    LedgerEntry,
    LedgerKind,
    OverrunOutcome,
    Project,
    Requirement,
    Run,
    utcnow,
)

log = logging.getLogger("yaaf.budget")

#: How much room over the plan each stakes level treats as ordinary before the
#: warning changes tone. A high-stakes project that goes 20% over has not done
#: anything alarming; a low-stakes one has.
STAKES_HEADROOM = {"low": 0.0, "normal": 0.25, "high": 0.75}


def month_start(now=None):
    now = now or utcnow()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def budget_of(project: Project, cons: ConstitutionDoc) -> tuple[float, str]:
    """The plan, in the unit this project actually bills in."""
    if project.billing_mode == "api_key":
        return float(cons.monthly_usd_cap), "USD"
    return float(cons.monthly_token_cap), "tokens"


def hard_stop_of(project: Project, cons: ConstitutionDoc) -> float:
    """The wall. Never below the budget — a multiple under 1 would put the wall
    inside the plan, which is the state this module exists to end."""
    budget, _ = budget_of(project, cons)
    return budget * max(1.0, cons.hard_stop_multiple)


def paid_in(session: Session, project: Project, provider: str | None, *,
            agent=None) -> str | None:
    """How the credential paying `provider` on this project bills — "usd" or
    "tokens" — or None when nothing names one: no provider, no credential, or
    a provider this install does not have (a row a newer release wrote, then
    rolled back — refused at the lease, and never worth failing a booking
    over). The lease pins it on the run (`Run.paid_in`); finalize reads that."""
    from yaaf.core import project_credentials
    from yaaf.runtimes.providers import PROVIDERS

    payer = project_credentials.seat_credential(session, project, provider, agent=agent) \
        if provider else None
    if payer is None or payer[0] not in PROVIDERS:
        return None
    return PROVIDERS[payer[0]].kind(payer[1]).meter


class Counted(NamedTuple):
    """One model call as its project's meter counts it."""
    #: The dollars this call costs the project's budget — what `Run.cost_usd`
    #: and its ledger row both carry, so every reader that sums either agrees
    #: with the wall. None when no dollars are counted (a token budget's
    #: subscription calls).
    usd: float | None
    #: Said on the ledger row when the count is not a bill.
    note: str
    #: Whether the credential that paid billed dollars.
    paid_in_usd: bool


def counted(session: Session, project: Project, *, provider: str | None, model: str | None,
            billed_usd: float | None, priced_usd: float | None = None,
            paid: str | None = None, tokens_in: int = 0, tokens_out: int = 0,
            cache_creation: int = 0, cache_read: int = 0) -> Counted:
    """One model call as this project's meter counts it.

    The credential that paid the call decides whether dollars moved — not the
    project's billing mode, because a project may pay two providers two ways
    (a Claude subscription for the team, a DeepSeek key for the CEO). `paid`
    is how that credential bills, as the lease pinned it; without it (a row
    from before it was pinned) it is asked now, and without an answer the
    billing mode decides, as it always did.

    An API key's call books its real bill. A subscription's call moves no
    dollars: on a project whose budget is tokens, its tokens are the count; on
    one whose budget is dollars, it is counted at its catalog price — the run's
    own price (`priced_usd`, as the sandbox priced it from the install's row),
    never an exchange rate — or the dollar meter would not see it at all. The
    seat doors refuse a subscription seat on a dollar budget whose model has no
    price (seat_checks), so that last case always has one."""
    paid = paid or paid_in(session, project, provider)
    paid_in_usd = paid == "usd" if paid else project.billing_mode == "api_key"
    if paid_in_usd:
        return Counted(billed_usd, "", True)
    if project.billing_mode != "api_key":
        return Counted(None, " (subscription: tokens only)", False)
    at_catalog = priced_usd if priced_usd is not None else _at_catalog(
        session, model, tokens_in=tokens_in, tokens_out=tokens_out,
        cache_creation=cache_creation, cache_read=cache_read)
    if at_catalog is not None:
        return Counted(at_catalog, " (subscription, counted at its catalog price)", False)
    log.warning("a subscription call on %s's dollar budget has no price for %s; "
                "counted at the harness's own figure", project.slug, model)
    return Counted(billed_usd, " (subscription, counted at the harness's reported price)",
                   False)


def _at_catalog(session: Session, model: str | None, *, tokens_in: int, tokens_out: int,
                cache_creation: int, cache_read: int) -> float | None:
    """A call priced from the install's row for its model, for a harness that
    did not price it itself. Cache writes at the 5-minute rate: the 1-hour
    split is the sandbox's to report, and it reports `priced_usd` when it can."""
    from yaaf.core import prices

    price = prices.price(session, model) if model else None
    if price is None:
        return None
    return (tokens_in * price.input + tokens_out * price.output
            + cache_read * price.cache_read + cache_creation * price.cache_write_5m) / 1_000_000


def spend_breakdown(session: Session, project_id: str, since) -> dict:
    """Where the money went, from the ledger and the run table.

    Written by the platform and never from input: an overrun where the CEO
    supplies its own accounting of where the money went is an overrun where
    the interesting number is a claim.
    """
    total_tokens = (Run.tokens_in + Run.tokens_out
                    + Run.cache_creation_tokens + Run.cache_read_tokens)
    by_kind = [
        {"kind": kind, "runs": int(n), "tokens": int(tok or 0),
         "usd": round(float(usd or 0), 2)}
        for kind, n, tok, usd in session.execute(
            select(Run.kind, func.count(Run.id), func.sum(total_tokens),
                   func.sum(Run.cost_usd))
            .where(Run.project_id == project_id, Run.created_at >= since)
            .group_by(Run.kind).order_by(func.sum(total_tokens).desc())
        ).all()
    ]
    by_requirement = [
        {"requirement": key or "(no requirement)", "runs": int(n),
         "tokens": int(tok or 0)}
        for key, n, tok in session.execute(
            select(Requirement.key, func.count(Run.id), func.sum(total_tokens))
            .select_from(Run)
            .join(Requirement, Requirement.id == Run.requirement_id, isouter=True)
            .where(Run.project_id == project_id, Run.created_at >= since)
            .group_by(Requirement.key).order_by(func.sum(total_tokens).desc())
        ).all()
    ]
    return {
        "since": since.isoformat(),
        "by_run_kind": by_kind,
        "by_requirement": by_requirement[:12],
        "note": ("Computed from the ledger and the run table by the platform. "
                 "These are the facts of the month; your account explains them, "
                 "it does not restate them."),
    }


def open_overrun(session: Session, project_id: str) -> BudgetOverrun | None:
    """This month's overrun, if the month has one."""
    return session.execute(
        select(BudgetOverrun).where(
            BudgetOverrun.project_id == project_id,
            BudgetOverrun.period == month_start(),
        )
    ).scalars().first()


def unaccounted(session: Session, project_id: str) -> BudgetOverrun | None:
    """The oldest overrun the CEO still owes an account for."""
    return session.execute(
        select(BudgetOverrun).where(
            BudgetOverrun.project_id == project_id,
            BudgetOverrun.ceo_account.is_(None),
        ).order_by(BudgetOverrun.period)
    ).scalars().first()


def record_overrun(session: Session, project: Project, cons: ConstitutionDoc,
                   spent: float) -> BudgetOverrun | None:
    """Open this month's overrun once, with the facts attached.

    Idempotent on (project, month): a budget crossed on the 3rd and still
    crossed on the 4th is one overrun, not thirty. The running total keeps
    updating, because the interesting number is where the month ended up.
    """
    budget, unit = budget_of(project, cons)
    existing = open_overrun(session, project.id)
    if existing is not None and existing.unit != unit:
        # Opened in the other unit — #81 kept dollar budgets in tokens for a
        # day. Dollars written into a token row would be a figure in no unit;
        # the row keeps what it recorded, and the CEO still owes its account.
        log.warning("overrun %s was opened in %s; not updating it with %s",
                    existing.id, existing.unit, unit)
        return None
    if existing is not None:
        existing.final_spent = spent
        existing.breakdown = spend_breakdown(session, project.id, existing.period)
        return None
    overrun = BudgetOverrun(
        id=ids.new_id(ids.OVERRUN),
        project_id=project.id,
        period=month_start(),
        unit=unit,
        budget=budget,
        spent_at_crossing=spent,
        final_spent=spent,
        breakdown=spend_breakdown(session, project.id, month_start()),
        outcome=OverrunOutcome.PENDING,
    )
    session.add(overrun)
    log.info("budget overrun opened for %s: %.0f of %.0f %s",
             project.slug, spent, budget, unit)
    return overrun


def month_to_date(session: Session, project_id: str) -> tuple[float, int]:
    """Spend this month, both units. Revenue is money coming IN — summing it
    here once auto-paused a project for earning."""
    usd, tokens = session.execute(
        select(
            func.coalesce(func.sum(LedgerEntry.usd), 0.0),
            func.coalesce(
                func.sum(LedgerEntry.tokens_in + LedgerEntry.tokens_out
                         + LedgerEntry.cache_creation_tokens
                         + LedgerEntry.cache_read_tokens),
                0,
            ),
        ).where(LedgerEntry.project_id == project_id,
                LedgerEntry.at >= month_start(),
                LedgerEntry.kind != LedgerKind.REVENUE)
    ).one()
    return float(usd), int(tokens)


def job_to_date(session: Session, project_id: str) -> tuple[float, int]:
    """Spend since the project began, both units — the job budget's own sum.

    From creation rather than from whenever the budget was set: "the whole
    job" means the whole job, and a start date nobody can see is how a total
    stops adding up. A project switched onto a job budget mid-way is shown its
    spend so far when it is asked for the total, rather than having it hidden.
    """
    usd, tokens = session.execute(
        select(
            func.coalesce(func.sum(LedgerEntry.usd), 0.0),
            func.coalesce(
                func.sum(LedgerEntry.tokens_in + LedgerEntry.tokens_out
                         + LedgerEntry.cache_creation_tokens
                         + LedgerEntry.cache_read_tokens),
                0,
            ),
        ).where(LedgerEntry.project_id == project_id,
                LedgerEntry.kind != LedgerKind.REVENUE)
    ).one()
    return float(usd), int(tokens)


class JobBudget(NamedTuple):
    """The job budget, in the unit this project bills in, with its two lines."""

    budget: float
    unit: str
    spent: float
    #: Past this, ordinary work stops and only the CEO runs (the hand-in).
    reserve_line: float

    @property
    def left(self) -> float:
        return max(0.0, self.budget - self.spent)

    @property
    def in_reserve(self) -> bool:
        return self.spent >= self.reserve_line

    @property
    def spent_out(self) -> bool:
        return self.spent >= self.budget


def job_budget(session: Session, project: Project, cons: ConstitutionDoc) -> JobBudget | None:
    """This project's job budget, or None when it has none in its billing unit.

    The unit follows billing exactly as `budget_of` does: a dollar budget on a
    subscription project cannot be measured, so it is not a wall there, and
    the create and amend paths refuse that combination before it is stored
    (`job_budget_problem`).
    """
    usd_mode = project.billing_mode == "api_key"
    budget = float(cons.project_usd_budget if usd_mode else cons.project_token_budget)
    if budget <= 0:
        return None
    usd, tokens = job_to_date(session, project.id)
    spent = usd if usd_mode else float(tokens)
    return JobBudget(budget=budget, unit="USD" if usd_mode else "tokens", spent=spent,
                     reserve_line=budget * (1.0 - cons.budget_reserve_ratio))


class Wall(NamedTuple):
    """A line at which the project pauses itself, in its billing unit.

    A project has up to two: the budget for the whole job, and the month's hard
    stop (the monthly plan × `hard_stop_multiple`). Both the janitor that pauses
    and the Start button that resumes read them from here, so the two can never
    disagree. On 1 December 2026 they did: a resume over the job budget was
    accepted, then paused again within seconds, with nothing said about why.
    """

    kind: str        # "job" | "month"
    at: float
    spent: float
    unit: str
    setting: str     # the constitution rule that moves it

    @property
    def reached(self) -> bool:
        return self.spent >= self.at

    @property
    def room(self) -> float:
        return self.at - self.spent

    def name(self) -> str:
        return ("the budget for the whole job" if self.kind == "job"
                else "this month's hard stop")

    def says(self) -> str:
        """The one sentence for where this wall stands and how to move it."""
        how = (f"raise {self.setting}" if self.kind == "job"
               else f"raise {self.setting} (the wall is it × hard_stop_multiple)")
        if self.reached:
            return (f"{self.name().capitalize()} is spent: {self.spent:,.0f} of "
                    f"{self.at:,.0f} {self.unit}. To carry on, {how} above "
                    f"{self.spent:,.0f}, then start the project.")
        return (f"The project pauses at {self.at:,.0f} {self.unit}, {self.name()} "
                f"({self.spent:,.0f} spent, {self.room:,.0f} left). To give it more "
                f"room, {how}.")


def walls(session: Session, project: Project, cons: ConstitutionDoc) -> list[Wall]:
    """Every line at which this project pauses itself; the job's first."""
    usd_mode = project.billing_mode == "api_key"
    unit = "USD" if usd_mode else "tokens"
    out: list[Wall] = []
    job = job_budget(session, project, cons)
    if job is not None:
        out.append(Wall("job", job.budget, job.spent, unit,
                        "project_usd_budget" if usd_mode else "project_token_budget"))
    plan, _ = budget_of(project, cons)
    if plan > 0:
        usd, tokens = month_to_date(session, project.id)
        out.append(Wall("month", hard_stop_of(project, cons),
                        usd if usd_mode else float(tokens), unit,
                        "monthly_usd_cap" if usd_mode else "monthly_token_cap"))
    return out


def wall_reached(session: Session, project: Project, cons: ConstitutionDoc) -> Wall | None:
    """The wall this project is at or past, or None. A project here may not run."""
    return next((w for w in walls(session, project, cons) if w.reached), None)


def binding_wall(session: Session, project: Project, cons: ConstitutionDoc) -> Wall | None:
    """The wall the project reaches first: the one with the least room left."""
    found = walls(session, project, cons)
    return min(found, key=lambda w: w.room) if found else None


class DailyShare(NamedTuple):
    """Today's share of a spread job budget, and what today has spent of it."""

    share: float
    spent_today: float
    days_left: int

    @property
    def spent(self) -> bool:
        return self.spent_today >= self.share


def daily_share(session: Session, project: Project, cons: ConstitutionDoc,
                now=None) -> DailyShare | None:
    """Today's share of the job budget when it is spread to the deadline, or
    None when it is not (no job budget, spreading off, no date).

    Recomputed every day from what is actually left, so a slow day leaves
    more for the days after it and a fast one less — a share, not a quota
    that was fixed at creation and is wrong by the first Tuesday. Measured on
    the UTC day the run allowance already uses. Against the reserve line,
    not the total: the hand-in's money is never anybody's share. On the last
    day, or past the date, the share is everything left.
    """
    if not cons.spread_job_budget or project.deadline is None:
        return None
    job = job_budget(session, project, cons)
    if job is None:
        return None
    now = now or utcnow()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    usd_mode = project.billing_mode == "api_key"
    usd, tokens = session.execute(
        select(
            func.coalesce(func.sum(LedgerEntry.usd), 0.0),
            func.coalesce(
                func.sum(LedgerEntry.tokens_in + LedgerEntry.tokens_out
                         + LedgerEntry.cache_creation_tokens
                         + LedgerEntry.cache_read_tokens),
                0,
            ),
        ).where(LedgerEntry.project_id == project.id,
                LedgerEntry.at >= today,
                LedgerEntry.kind != LedgerKind.REVENUE)
    ).one()
    spent_today = float(usd) if usd_mode else float(tokens)
    deadline = project.deadline
    days_left = max(1, -(-(deadline - today).total_seconds() // 86400))
    before_today = job.spent - spent_today
    spendable = max(0.0, job.reserve_line - before_today)
    return DailyShare(share=spendable / days_left, spent_today=spent_today,
                      days_left=int(days_left))


def proposed_budget(session: Session, project: Project,
                    cons: ConstitutionDoc) -> dict | None:
    """What the last three months say the budget should be.

    "Over time we learn what the actual cost is and we adjust the budgets
    accordingly" — the learning half, and the reason none of this needs a
    special measurement mode. A guess that corrects itself from history is just
    budgeting.

    Sized by stakes, because the point of a budget is not to predict the mean:
    a high-stakes project wants room to be wrong in the expensive direction,
    and a low-stakes one does not.
    """
    # Bucketed in Python rather than in SQL: the two dialects spell month
    # truncation differently, and a per-project ledger is small enough that
    # portability is worth more here than a GROUP BY.
    rows = session.execute(
        select(LedgerEntry.at, LedgerEntry.usd,
               LedgerEntry.tokens_in + LedgerEntry.tokens_out
               + LedgerEntry.cache_creation_tokens + LedgerEntry.cache_read_tokens)
        .where(LedgerEntry.project_id == project.id,
               LedgerEntry.kind != LedgerKind.REVENUE)
    ).all()
    if not rows:
        return None
    usd_mode = project.billing_mode == "api_key"
    buckets: dict[str, float] = {}
    for at, usd, tokens in rows:
        key = at.strftime("%Y-%m")
        buckets[key] = buckets.get(key, 0.0) + (float(usd or 0) if usd_mode
                                                else float(tokens or 0))
    # The running month is not evidence about a full one, and including it
    # would drag every suggestion down for twenty-nine days out of thirty.
    this_month = utcnow().strftime("%Y-%m")
    settled = sorted((m, v) for m, v in buckets.items() if m != this_month)
    if not settled:
        return None
    recent = settled[-3:]
    # The worst settled month, not the average of them: a budget exists to
    # cover the month you would not want to be caught short in, and averaging
    # is how you get caught short half the time.
    typical = max(v for _, v in recent)
    headroom = 1.0 + STAKES_HEADROOM.get(cons.stakes, 0.25)
    budget, unit = budget_of(project, cons)
    suggestion = round(typical * headroom, 2)
    return {
        "months_measured": len(recent),
        "worst_settled_month": round(typical, 2),
        "stakes": cons.stakes,
        "headroom_applied": headroom,
        "current_budget": budget,
        "suggested_budget": suggestion,
        "unit": unit,
        "note": (
            f"The worst of the last {len(recent)} settled month(s) came to "
            f"{typical:,.0f} {unit}. At {cons.stakes} stakes that suggests a budget "
            f"around {suggestion:,.0f}, against the {budget:,.0f} set now. A budget "
            "is sized to the month you would not want to be caught short in, not to "
            "the average one."
        ),
    }
