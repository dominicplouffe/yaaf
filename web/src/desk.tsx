import { createContext, ReactNode, useContext, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { del, DeskApproval, DeskProject, DeskView, get, post } from "./api";
import { usePoll } from "./hooks";
import { useHeldKeys } from "./undo";
import { clip, DecideButtons, fmtSoon, fmtUnit, fmtWhenShort, hoursSince, paceDate } from "./ui";

/** What needs the chairman, decided once for every screen that says so.

    **Only rows the chairman holds a lever on are counted as needing him.**
    That is the whole rule, and the Desk spent three revisions learning it.

    A row is `yours` when the chairman holds the only lever — an approval that
    auto-denies, a bet only he extends, a thread only he unfreezes, scope only
    he accepts, a date only he signs, a verdict nobody on the project may pass.
    Everything else — a drought, a kill date, a budget on pace — is the CEO's
    to resolve. Those rows are still built: the Inbox shows them under
    *Watching*, which has no badge and asks for nothing, so they exist without
    pretending to want a click.

    They were once drawn beside the decisions under a calm heading, on the
    argument that nothing should happen silently. The argument is right and
    that remedy was wrong: a notice shaped exactly like an approval *is* a
    request, whatever the heading over it says. It cost this exchange, twice in
    one morning, over an evidence-drought counter at 8h of 12:

      CHAIRMAN: have I been asked to approve or acknowledge something?
                I'm wondering what?
      CEO:      No — everything I've filed has already been approved.
      CHAIRMAN: why do I see this then?

    So `yours` decides which list a row is in, it is required on every row,
    and the compiler is what enforces that a new row type answers the question
    at all. Tier orders rows by time to consequence (approvals auto-deny, bets
    auto-block their tasks, budgets auto-pause):

      1  stopped      it has stopped, and only the chairman restarts it
      2  on a clock   it resolves at a time we can name
      3  drifting     nothing breaks; the claim just gets weaker

    One poll feeds every reader. The sidebar badge, Home, the Inbox and each
    project's Overview used to count on their own clocks from their own
    sources — the audit found three definitions of "needs you" across fourteen
    places — and a badge that disagrees with the list under it is worse than no
    badge. They all read `useDesk()` now, so the number is one number.

    Only a project that is *running* counts. The server drops the terminal ones
    (`?live=true`); draft and paused ones are dropped here, because neither is
    working and neither can break while the tab is closed. A paused project's
    own Overview still shows what is parked on it — see `itemsFor`.

    The autonomy dial decides what is even eligible for a row: where the
    constitution says `ceo`, the server leaves `awaiting_you` empty. What the
    dial never moves: spend, legal, tool_request and assist approvals are
    undelegable at every setting. Authority is configuration; integrity is
    structure, and this list draws the line where the server does. */

type Tier = 1 | 2 | 3;

/** Which verb a row asks for — what the Inbox's icon, filter and detail pane
    key on. Separate from `kind`, which is the human label. */
export type ItemType =
  | "approval" | "ask" | "scope" | "commitment" | "verdict" | "bet" | "frozen" | "signoff"
  | "kill" | "drought" | "budget" | "noproof" | "change";

export interface Item {
  key: string;
  type: ItemType;
  tier: Tier;
  /** Epoch ms of the consequence — the sort key inside a tier. Tier 1 has
      already happened (0); tier 3 never does (+∞). */
  at: number;
  /** Whether `at` is a real future deadline, as opposed to a sort position.
      Only a clocked row may be quoted as "the soonest decides itself in X" —
      the headline names a deadline, so it has to come from something that has
      one. */
  clocked?: boolean;
  /** Whether the chairman holds the only lever on this row. Required, not
      optional: a new row type must answer this before it compiles, because
      the one failure mode here is a notice slipping into *Needs you* wearing
      an ask's clothes. */
  yours: boolean;
  project: DeskProject;
  kind: string;
  /** One line, plain text — the row in a list. */
  title: string;
  what: ReactNode;
  consequence: ReactNode;
  /** Where the lever lives when it is not on the row itself. */
  to: string;
  toLabel: string;
  /** Present on the two kinds a row can settle in place. */
  approvalId?: string;
  approval?: DeskApproval;
  ask?: { id: string; body: string; defaultAction: string; options: string[];
    recommendation: string | null };
  amountUsd?: number | null;
  actions?: ReactNode;
}

/** Inline one-time extension: date + reason, recorded and disclosed.
    The chairman's single lever over a dead bet — never a window.prompt().
    Here rather than on the bets list alone, because the Inbox card that says
    "you hold the one extension" has to be able to hand it to him. */
export function ExtendOnce({ hypothesisId, onDone }: { hypothesisId: string; onDone: () => void }) {
  const [open, setOpen] = useState(false);
  const [date, setDate] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (!open) {
    return (
      <button className="small" onClick={() => setOpen(true)}>
        Extend once…
      </button>
    );
  }
  async function go() {
    setBusy(true);
    setError(null);
    try {
      await post(`/admin/hypotheses/${hypothesisId}/extend`, {
        new_kill_date: new Date(date + "T23:59:59Z").toISOString(),
        reason: reason.trim(),
      });
      setOpen(false);
      onDone();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <span className="note-action">
      <input type="date" style={{ width: 140 }} value={date} onChange={(e) => setDate(e.target.value)} />
      <input
        value={reason}
        placeholder="Why? — recorded, disclosed to the CEO"
        onChange={(e) => setReason(e.target.value)}
      />
      <button className="small primary" disabled={busy || !date || reason.trim().length < 3} onClick={go}>
        Extend
      </button>
      <button className="small" onClick={() => setOpen(false)}>cancel</button>
      {error && <span className="help" style={{ color: "var(--critical)" }}>{error}</span>}
    </span>
  );
}

const NEVER = Number.MAX_SAFE_INTEGER;

/** Reopen a frozen email thread where the row is drawn. Not a typed
    confirmation: the limit counts afresh from the moment it reopens, so the
    worst a mistaken press buys is one more round before it stops again. */
export function ReopenThread({ projectId, threadId, onDone, primary = false }: {
  projectId: string; threadId: string; onDone: () => void; primary?: boolean;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  return (
    <>
      <button className={`small${primary ? " primary" : ""}`} disabled={busy}
              onClick={async () => {
                setBusy(true); setError(null);
                try {
                  await post(`/admin/projects/${projectId}/mail/threads/${threadId}/reopen`);
                  onDone();
                } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
              }}>
        {busy ? "Reopening…" : "Reopen the thread"}
      </button>
      {error && <span className="error" role="alert">{error}</span>}
    </>
  );
}

/** Reopen a conversation the pair breaker froze, where the row is drawn —
    the same words and weight as the email thread's button beside it. */
export function UnfreezeThread({ threadId, onDone }: { threadId: string; onDone: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  return (
    <>
      <button className="small" disabled={busy}
              onClick={async () => {
                setBusy(true); setError(null);
                try { await post(`/admin/threads/${threadId}/unfreeze`); onDone(); }
                catch (e) { setError((e as Error).message); } finally { setBusy(false); }
              }}>
        {busy ? "Reopening…" : "Reopen the thread"}
      </button>
      {error && <span className="error" role="alert">{error}</span>}
    </>
  );
}

/** Accept proposed scope where the decision is drawn. Compact, on a row, it
    accepts every proposed requirement in two presses; in the Inbox's detail
    pane it is a checklist, so one can be left out. Rewording and cutting stay
    on the Roadmap, where the requirement's whole record is. Accepting is
    reversible — a requirement can be cut later — so it is not a typed
    confirmation. */
/** The chairman's own yes on a change that waits only on him — the same
    endpoint the Changes tab's button calls, on the commit he is shown. */
export function ApproveChange({ id, onDone }: { id: string; onDone: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  return (
    <>
      <button className="small primary" disabled={busy} onClick={async () => {
        setBusy(true);
        setError(null);
        try { await post(`/admin/changes/${id}/approve`, {}); onDone(); }
        catch (e) { setError((e as Error).message); }
        finally { setBusy(false); }
      }}>Approve</button>
      {error && <span className="help serious">{error}</span>}
    </>
  );
}

export function ScopeAccept({ project, onDone, compact = false }: {
  project: DeskProject; onDone: () => void; compact?: boolean;
}) {
  const items = project.scope_items ?? [];
  // What was left OUT, not what is in: a requirement proposed while this is
  // on screen arrives checked, like the ones before it.
  const [skipped, setSkipped] = useState<Set<string>>(() => new Set());
  const [armed, setArmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!items.length) return null;
  const chosen = items.filter((i) => !skipped.has(i.id));
  const accept = async () => {
    setBusy(true);
    setError(null);
    try {
      for (const it of chosen) await post(`/admin/requirements/${it.id}/accept`, {});
      onDone();
    } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  };
  const n = chosen.length;
  const label = `Accept ${n === items.length && n > 1 ? "all " : ""}${n} outcome${n === 1 ? "" : "s"}`;
  if (compact) {
    return (
      <>
        {armed ? (
          <>
            <button className="small primary" disabled={busy} onClick={accept}>Yes, {label.toLowerCase()}</button>
            <button className="small" onClick={() => setArmed(false)}>Not yet</button>
          </>
        ) : <button className="small primary" onClick={() => setArmed(true)}>{label}…</button>}
        {error && <span className="error">{error}</span>}
      </>
    );
  }
  return (
    <div className="scope-accept">
      <ul>
        {items.map((it) => (
          <li key={it.id}>
            <label>
              <input type="checkbox" checked={!skipped.has(it.id)} onChange={() => setSkipped((cur) => {
                const next = new Set(cur);
                if (next.has(it.id)) next.delete(it.id); else next.add(it.id);
                return next;
              })} />
              <span className="mono help">{it.key}</span>
              <span className="grow">{it.name}</span>
              <span className={`help${it.checked_by === "observable" ? " warn" : ""}`}>
                {it.checked_by === "observable" ? "you judge it" : "the platform checks it"}
              </span>
            </label>
          </li>
        ))}
      </ul>
      <button className="primary" disabled={busy || n === 0} onClick={accept}>{label}</button>
      {error && <span className="error">{error}</span>}
    </div>
  );
}

/** Complete a finished delivery from wherever its sign-off row is drawn. Two
    presses, because completing closes the project down; reopening stays
    possible for 14 days, which is why it is not a typed confirmation. */
function CompleteButtons({ projectId, onDone }: { projectId: string; onDone: () => void }) {
  const [armed, setArmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  return (
    <>
      {armed ? (
        <>
          <button className="small primary" disabled={busy} onClick={async () => {
            setBusy(true);
            try {
              await post(`/admin/projects/${projectId}/complete`);
              onDone();
            } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
          }}>Yes, complete it</button>
          <button className="small" onClick={() => setArmed(false)}>Not yet</button>
        </>
      ) : (
        <button className="small primary" onClick={() => setArmed(true)}>Complete &amp; write receipt…</button>
      )}
      {error && <span className="error">{error}</span>}
    </>
  );
}
// A floor under the "spent, proved nothing" row, so it can't fire on a few
// cents of overnight cache traffic. Arbitrary, and deliberately so: there is
// no principled number here, only a threshold below which the row is noise.
const SPEND_FLOOR_USD = 1;

/** What counts toward the badge: a project doing work right now. */
export const isLive = (p: DeskProject) => p.status === "running";

/** The one definition of "a decision is waiting on the chairman". */
export const needsYou = (i: Item) => i.yours === true;

/** How many decisions one project is holding the chairman up on — the same
    rows the Inbox draws for it, counted rather than rendered. Cached on the
    project object: the counts are pure functions of the row, the list is
    rebuilt on every poll, and sorts call this O(n log n) times per render. */
const NEEDS = new WeakMap<DeskProject, number>();
/** Status-line verdicts that are a problem, in the warning tone wherever the
    sentence appears (yaaf.server.status_line decides the verdict). */
export const WARN_VERDICTS = ["blocked", "failing", "late", "at_risk", "spinning", "capped",
  "stalled", "needs_you"];

export function needsYouCount(p: DeskProject): number {
  const hit = NEEDS.get(p);
  if (hit !== undefined) return hit;
  const n = buildItems([p], () => {}).filter(needsYou).length;
  NEEDS.set(p, n);
  return n;
}

/** Every row for the projects that count — the running ones. */
export function buildItems(projects: DeskProject[], reload: () => void): Item[] {
  return projects.filter(isLive).flatMap((p) => itemsFor(p, reload))
    .sort((x, y) => x.tier - y.tier || x.at - y.at);
}

/** Every row for one project, whatever its state. A paused project is never
    counted (see `isLive`): pausing is a state, not a request, and a badge
    pinned at four by four parked projects is a badge nobody reads — which
    costs the chairman the approval that auto-denies tomorrow. But a paused
    project's own Overview still lists what is parked on it, because that is
    the one screen where the reader came to look at exactly that project. */
export function itemsFor(p: DeskProject, reload: () => void): Item[] {
  const items: Item[] = [];
  const now = Date.now();
  const to = `/projects/${p.id}`;

  // ── tier 1: stopped, and only the chairman restarts it ──────────────────
  for (const bet of p.expired_bets) {
    items.push({
      key: bet.id, type: "bet", tier: 1, at: 0, yours: true, project: p, kind: "Bet expired",
      title: `A bet hit its kill date: “${clip(bet.statement, 80)}”`,
      what: (
        <>
          “{clip(bet.statement, 160)}” hit its kill date {fmtWhenShort(bet.kill_date)}
          {(bet.blocked_tasks ?? 0) > 0 && (
            <>, and <b>{bet.blocked_tasks} task(s) are blocked</b> behind it</>
          )}.
        </>
      ),
      consequence: "The CEO pivots. You hold the one extension.",
      // The decision itself, on the card: the page this used to send him to
      // opened on the board, where bets are not drawn, so there was nothing
      // there to decide with.
      actions: <ExtendOnce hypothesisId={bet.id} onDone={reload} />,
      to: `${to}/details/tasks?view=list&bet=${encodeURIComponent(bet.id)}`, toLabel: "See the bet",
    });
  }
  // One row per conversation, named, with its button — the email threads'
  // shape. It was one count ("froze 1 thread(s)") that named nobody and sent
  // him to the Messages page to find the thread and the button himself.
  for (const t of p.frozen_chats ?? []) {
    const who = t.people.length > 1
      ? `${t.people.slice(0, -1).join(", ")} and ${t.people[t.people.length - 1]}`
      : t.people[0] ?? "Two agents";
    items.push({
      key: `${p.id}-frozen-${t.id}`, type: "frozen", tier: 1, at: 0, yours: true, project: p,
      kind: "Conversation frozen",
      title: `${who} ${t.people.length === 1 ? "was" : "were"} stopped after ${t.messages} messages in ${t.room}`,
      what: (
        <>
          <b>{who}</b> went back and forth on “{clip(t.title, 120)}” and yaaf stopped the
          thread as a possible loop. If they were getting somewhere, reopen it.
        </>
      ),
      consequence: "Neither can post in it until you reopen it. They keep working everywhere else.",
      to: `${to}/details/activity/messages?room=${encodeURIComponent(t.room_id)}&c=${encodeURIComponent(t.id)}`,
      toLabel: "Read the thread",
      actions: <UnfreezeThread threadId={t.id} onDone={reload} />,
    });
  }
  // One row per email thread, not one per project: each is a different
  // correspondent, outside the project, waiting on a different answer.
  for (const t of p.frozen_mail ?? []) {
    items.push({
      key: `${p.id}-mail-${t.id}`, type: "frozen", tier: 1, at: 0, yours: true, project: p,
      kind: "Email thread frozen",
      title: `The email thread with ${t.counterpart} reached its limit`,
      what: (
        <>
          The CEO and <b>{t.counterpart}</b> wrote back and forth on “{clip(t.subject, 120)}”
          until the loop breaker stopped the thread. Anything they send now is held, unread by
          the CEO.
        </>
      ),
      consequence: "Nothing more is sent or read on it until you reopen it.",
      to: `${to}/details/activity/mail?open=${encodeURIComponent(t.id)}`,
      toLabel: "Read the thread",
      actions: <ReopenThread projectId={p.id} threadId={t.id} onDone={reload} />,
    });
  }

  // A Code Factory change waiting only on his approval of the commit. His at
  // every dial setting (a path he marked, or the CI setup), so not one of the
  // dial's three below.
  for (const c of p.pending_changes ?? []) {
    items.push({
      key: `${p.id}-change-${c.id}`, type: "change", tier: 1, at: 0, yours: true, project: p,
      kind: "Approve a change",
      title: `Approve change #${c.number ?? "?"}: “${clip(c.title, 80)}”`,
      what: (
        <>
          <b>{clip(c.title, 120)}</b> has passed every other check and is signed by a reviewer.
          It waits only on you{c.why ? <>: {c.why}</> : "."} Your approval covers this exact
          commit; a new push asks again.
        </>
      ),
      consequence: "It does not merge, and the work that builds on it waits.",
      to: `${to}/details/changes`, toLabel: "See the change",
      actions: <ApproveChange id={c.id} onDone={reload} />,
    });
  }
  // The dial's own three. Each list is server-side empty where the CEO holds
  // that switch, so an autonomous project reaches none of this.
  const w = p.awaiting_you;
  for (const v of w.verdicts) {
    items.push({
      key: `${p.id}-verdict-${v.key}`, type: "verdict", tier: 1, at: 0, yours: true, project: p,
      kind: "Your verdict",
      title: `Is this done? “${clip(v.name, 80)}”`,
      what: (
        <>
          <b>{clip(v.name, 80)}</b> has no work left open, and whether it is done is something
          no script can check{v.name !== v.statement
            ? <>. What has to be true: “{clip(v.statement, 200)}”</>
            : "."}
        </>
      ),
      consequence: "It stays open. Nobody on the project can mark it met.",
      to: `${to}/details/roadmap`, toLabel: "Judge it on the Roadmap",
    });
  }
  if (w.plan > 0) {
    items.push({
      key: `${p.id}-plan`, type: "scope", tier: 1, at: 0, yours: true, project: p,
      kind: "Proposed scope",
      title: `The CEO proposed ${w.plan} requirement${w.plan === 1 ? "" : "s"} for you to accept`,
      what: (
        <>
          The CEO proposed <b>{w.plan} requirement{w.plan === 1 ? "" : "s"}</b> — what “done”
          should mean — and is waiting on you.
        </>
      ),
      consequence: "Proposed scope is not scope: no work can be built against it.",
      to: `${to}/details/roadmap`, toLabel: "Reword or cut on the Roadmap",
      actions: <ScopeAccept project={p} onDone={reload} compact />,
    });
  }
  if (w.commitment) {
    items.push({
      key: `${p.id}-commitment`, type: "commitment", tier: 2, at: NEVER - 1, yours: true,
      project: p, kind: "Sign the date",
      title: `Sign a delivery date: ${w.commitment.scope_count} requirement${w.commitment.scope_count === 1 ? "" : "s"} by ${fmtWhenShort(w.commitment.deliver_by)}`,
      what: (
        <>
          The CEO proposes delivering <b>{w.commitment.scope_count} requirement
          {w.commitment.scope_count === 1 ? "" : "s"}</b> by{" "}
          <b>{fmtWhenShort(w.commitment.deliver_by)}</b>.
        </>
      ),
      consequence: "The project keeps working, but it is promising nothing until you sign.",
      to: `${to}/details/roadmap`, toLabel: "Sign or move it on the Roadmap",
    });
  }

  // ── tier 2: it resolves without you, at a time we can name ────────────
  // A finished delivery is a decision with a default, like an approval: it was
  // announced by email and in the boardroom and was in no "needs you" list, so
  // every screen said nothing was waiting while it counted down to closing.
  const so = p.pending_signoff;
  if (so) {
    const closes = so.closes_at ? new Date(so.closes_at).getTime() : null;
    items.push({
      key: `${p.id}-signoff`, type: "signoff", tier: 2, at: closes ?? NEVER - 2,
      clocked: closes !== null, yours: true, project: p, kind: "Sign off",
      title: `Finished: ${so.met} requirement${so.met === 1 ? "" : "s"} true — sign it off`,
      what: (
        <>
          Everything in scope is true (<b>{so.met}</b>). Completing writes the receipt and
          closes the project.
        </>
      ),
      consequence: closes !== null
        ? `It completes itself ${fmtSoon(so.closes_at!)} unless its scope moves. You can reopen it for 14 days.`
        : "It waits, spending nothing, until you complete or reopen it.",
      to: `${to}/results`, toLabel: "See what was delivered",
      actions: <CompleteButtons projectId={p.id} onDone={reload} />,
    });
  }
  for (const a of p.pending_approvals) {
    items.push({
      key: a.id, type: "approval", tier: 2, at: new Date(a.expires_at).getTime(), clocked: true,
      yours: true, project: p,
      kind: a.kind === "assist" ? "For you to do" : `Decision · ${a.kind.replaceAll("_", " ")}`,
      title: a.title, approvalId: a.id, amountUsd: a.amount_usd, approval: a,
      // The amount once: titles usually carry it already, and the card's chips
      // state it again where the decision is made.
      what: <>{a.title}</>,
      consequence: `It is ${a.if_silent ?? "declined"} ${fmtSoon(a.expires_at)}. Silence is a decision here.`,
      to: `${to}/details/activity/decisions`, toLabel: "Read the full request",
      actions: <DecideButtons approval={a} onDone={reload} />,
    });
  }
  for (const ask of p.pending_asks) {
    items.push({
      key: ask.id, type: "ask", tier: 2, at: new Date(ask.answer_by).getTime(), clocked: true,
      yours: true, project: p, kind: "Question",
      title: ask.title,
      ask: { id: ask.id, body: ask.body, defaultAction: ask.default_action,
        options: ask.options ?? [], recommendation: ask.recommendation ?? null },
      what: <>{ask.title}</>,
      consequence: `It stops waiting ${fmtSoon(ask.answer_by)}, then: ${clip(ask.default_action, 160)}`,
      // With options it is answered with one click, in the Inbox.
      to: ask.options?.length ? `/inbox?item=${encodeURIComponent(ask.id)}` : `${to}/chat`,
      toLabel: ask.options?.length ? "Answer" : "Answer in the chat",
    });
  }
  for (const bet of p.kill_dates_soon) {
    items.push({
      key: bet.id, type: "kill", tier: 2, at: new Date(bet.kill_date).getTime(), clocked: true,
      yours: false, project: p, kind: "Bet deadline",
      title: `A bet expires ${fmtSoon(bet.kill_date)}: “${clip(bet.statement, 70)}”`,
      what: <>“{clip(bet.statement, 160)}”</>,
      consequence: "Then its tasks block and the CEO re-plans.",
      to: `${to}/details/tasks?view=list&bet=${encodeURIComponent(bet.id)}`, toLabel: "See the bet",
    });
  }

  // A drought is the platform refusing new internal work until proof lands.
  // Active is happening now, so it sorts to the head of the clock tier;
  // approaching is dated from the last countable evidence.
  const d = p.drought;
  const droughtShown = d.active || (d.applies && d.last_countable_at !== null
    && hoursSince(d.last_countable_at) >= d.window_hours * 0.5);
  if (d.active) {
    items.push({
      key: `${p.id}-drought`, type: "drought", tier: 2, at: now, yours: false, project: p,
      kind: "No outside proof",
      title: `Nothing outside the project has verified anything in ${d.window_hours}h`,
      what: <>No verified external evidence in <b>{d.window_hours}h</b>.</>,
      consequence: "Happening now: new internal-only work is refused until proof lands.",
      to: `${to}/details/activity/evidence`, toLabel: "See the proof",
    });
  } else if (droughtShown && d.last_countable_at) {
    const startsAt = new Date(d.last_countable_at).getTime() + d.window_hours * 3_600_000;
    items.push({
      key: `${p.id}-drought`, type: "drought", tier: 2, at: startsAt, clocked: true, yours: false,
      project: p, kind: "No outside proof",
      title: `No outside proof for ${Math.floor(hoursSince(d.last_countable_at))}h of ${d.window_hours}h`,
      what: (
        <>
          <b>{Math.floor(hoursSince(d.last_countable_at))}h</b> without verified external
          evidence, of {d.window_hours}h.
        </>
      ),
      consequence: `The platform starts refusing internal work ${fmtSoon(new Date(startsAt).toISOString())}.`,
      to: `${to}/details/activity/evidence`, toLabel: "See the proof",
    });
  }

  // Budget. A cap already reached pauses the project; a projected landing is a
  // real clock; a high-but-static fraction is worth knowing and has no clock.
  // paceDate is arithmetic, not currency, so token-billed projects get the
  // dated warning too.
  const b = p.budget;
  const frac = b.cap > 0 ? b.spent / b.cap : 0;
  const pace = paceDate(b.spent, b.cap);
  if (frac < 1 && pace) {
    items.push({
      key: `${p.id}-budget`, type: "budget", tier: 2, at: pace.getTime(), clocked: true,
      yours: false, project: p, kind: "Budget pace",
      title: `Budget on pace to run out ${fmtWhenShort(pace.toISOString())}`,
      what: (
        <>
          {fmtUnit(b.spent, b.unit)} of {fmtUnit(b.cap, b.unit)} spent — at this pace the cap
          lands <b>{fmtWhenShort(pace.toISOString())}</b>.
        </>
      ),
      consequence: `Over the budget the CEO must account for it; the platform pauses the `
        + `project at ${fmtUnit(b.cap * b.hard_stop_multiple, b.unit)}, the hard stop.`,
      to: `${to}/details/spend`, toLabel: "See the spend",
    });
  } else if (frac < 1 && frac >= b.warn_ratio) {
    items.push({
      key: `${p.id}-budget`, type: "budget", tier: 3, at: NEVER, yours: false, project: p,
      kind: "Budget",
      title: `${Math.round(frac * 100)}% of the monthly budget used`,
      what: (
        <>
          {Math.round(frac * 100)}% of the monthly cap used — {fmtUnit(b.spent, b.unit)} of{" "}
          {fmtUnit(b.cap, b.unit)}.
        </>
      ),
      consequence: "Nothing yet: at this rate the cap holds to the end of the month.",
      to: `${to}/details/spend`, toLabel: "See the spend",
    });
  }

  // ── tier 3: nothing breaks; the claim gets weaker ─────────────────────
  // Money moved and nothing outside the project confirmed anything. Distinct
  // from the drought, which counts hours rather than dollars, so it is
  // suppressed while a drought row already speaks for this project. USD only:
  // a zero in token billing means "not priced in dollars", not "spent nothing".
  if (b.unit === "usd" && !droughtShown && p.spend_24h >= SPEND_FLOOR_USD
      && p.evidence_24h === 0 && p.status === "running") {
    items.push({
      key: `${p.id}-spend-noproof`, type: "noproof", tier: 3, at: NEVER, yours: false, project: p,
      kind: "No proof",
      title: `$${p.spend_24h.toLocaleString(undefined, { maximumFractionDigits: 2 })} spent in 24h with nothing verified`,
      what: (
        <>
          <b>${p.spend_24h.toLocaleString(undefined, { maximumFractionDigits: 2 })}</b> spent in
          the last 24h, and nothing verified by anyone outside the project.
        </>
      ),
      consequence: "Nothing breaks. The work may be real, but only the agents say so.",
      to: `${to}/details/tasks`, toLabel: "See what it bought",
    });
  }

  return items.sort((x, y) => x.tier - y.tier || x.at - y.at);
}

/** The soonest real deadline among `items` — the "decides itself in X" clause. */
export function soonestClock(items: Item[]): Item | undefined {
  return items.filter((i) => i.tier === 2 && i.clocked).sort((a, b) => a.at - b.at)[0];
}

interface DeskState {
  data: DeskView | null;
  error: string | null;
  at: Date | null;
  reload: () => void;
  /** Every row, running projects only, ranked by time to consequence. */
  items: Item[];
  /** The subset the badge counts: yours, not snoozed, not just decided. */
  mine: Item[];
  /** Yours, snoozed by you, with when each comes back. */
  snoozed: { item: Item; until: string }[];
  /** Keys every list leaves out: snoozed, or decided and still in its undo window. */
  hidden: Set<string>;
}

const DeskContext = createContext<DeskState | null>(null);

/** One request, every fifteen seconds, for every screen that asks "what needs
    me?". Each screen used to poll for itself — the sidebar every 30s, the Desk
    every 10s — which is two answers to one question on two clocks. */
export function DeskProvider({ children }: { children: ReactNode }) {
  const { data, error, at, reload } = usePoll(
    () => get<DeskView>("/observe/desk?live=true"), 15000);
  const items = useMemo(
    () => (data ? buildItems(data.projects, reload) : []),
    [data, reload],
  );
  const held = useHeldKeys();
  const value = useMemo(() => {
    // A snooze that has ended stops hiding at once, not on the next poll.
    const now = Date.now();
    const until = new Map((data?.snoozed ?? [])
      .filter((s) => new Date(s.until).getTime() > now)
      .map((s) => [s.item_key, s.until] as const));
    const hidden = new Set<string>([...until.keys(), ...held]);
    return {
      data, error, at, reload, items, hidden,
      mine: items.filter((i) => needsYou(i) && !hidden.has(i.key)),
      snoozed: items.filter((i) => needsYou(i) && until.has(i.key) && !held.has(i.key))
        .map((item) => ({ item, until: until.get(item.key)! })),
    };
  }, [data, error, at, reload, items, held]);
  return <DeskContext.Provider value={value}>{children}</DeskContext.Provider>;
}

export function useDesk(): DeskState {
  const state = useContext(DeskContext);
  if (!state) throw new Error("useDesk() outside <DeskProvider>");
  return state;
}

/** How close to its own deadline a snooze may run (yaaf/server/api/me.py). */
const SNOOZE_MARGIN_MS = 2 * 3_600_000;

function tomorrowMorning(): Date {
  const d = new Date();
  d.setDate(d.getDate() + 1);
  d.setHours(8, 0, 0, 0);
  return d;
}

/** "Not now" on one row of your own Inbox — never past the moment it decides
    itself: a row with a clock comes back at least two hours before it. */
export function SnoozeMenu({ item, onDone }: { item: Item; onDone: () => void }) {
  const [open, setOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!item.yours) return null;
  const now = Date.now();
  const latest = item.clocked ? item.at - SNOOZE_MARGIN_MS : now + 7 * 86_400_000 - 60_000;
  if (latest <= now + 5 * 60_000) {
    return <span className="help">Too close to its deadline to snooze</span>;
  }
  const options: { label: string; at: number }[] = [
    { label: "For 1 hour", at: now + 3_600_000 },
    { label: "Until tomorrow morning", at: tomorrowMorning().getTime() },
    ...(item.clocked
      ? [{ label: "Until 2 hours before it decides", at: latest - 60_000 }]
      : [{ label: "For a week", at: latest }]),
  ].filter((o) => o.at <= latest);
  const snooze = async (at: number) => {
    setError(null);
    try {
      await post("/me/snoozes", { project_id: item.project.id, item_key: item.key,
        until: new Date(at).toISOString() });
      setOpen(false);
      onDone();
    } catch (e) {
      setError((e as Error).message);
    }
  };
  return (
    <span className="snooze">
      <button className="small" aria-expanded={open} onClick={() => setOpen(!open)}>Snooze ▾</button>
      {open && (
        <span className="snooze-menu" role="menu">
          {options.map((o) => (
            <button key={o.label} role="menuitem" onClick={() => snooze(o.at)}>
              {o.label}<span className="help"> · back {fmtSoon(new Date(o.at).toISOString())}</span>
            </button>
          ))}
        </span>
      )}
      {error && <span className="help" style={{ color: "var(--critical)" }}>{error}</span>}
    </span>
  );
}

/** Bring a snoozed row back now. */
export async function wake(itemKey: string) {
  await del(`/me/snoozes/${encodeURIComponent(itemKey)}`);
}

/** The row's own verb, or the way to it. Shared by the Inbox, Home and the
    Overview so an approval reads the same wherever it appears. */
export function ItemActions({ item }: { item: Item }) {
  if (item.actions) return <>{item.actions}</>;
  return (
    <Link className="btnlink small" to={item.to}>
      {item.toLabel}
    </Link>
  );
}
