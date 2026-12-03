// Thin API client. The browser holds no credential of its own: the server sets
// an HttpOnly session cookie at sign-in, and every same-origin request carries
// it without this file ever seeing it. That is the point — a script that runs
// in this page cannot read a cookie it cannot see, so it cannot carry one away.
// A 401 means the session is gone, and bounces to the sign-in screen.

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

/** FastAPI reports validation failures as a list of {loc, msg} objects, which
 *  String()s down to "[object Object]". Flatten it into something a human can
 *  act on: "body.approve: Field required". */
function errorText(data: unknown, status: number): string {
  const detail = (data as { detail?: unknown; error?: unknown })?.detail;
  if (Array.isArray(detail)) {
    const lines = detail
      .map((item) => {
        const { loc, msg } = (item ?? {}) as { loc?: unknown[]; msg?: string };
        if (!msg) return null;
        const where = Array.isArray(loc) ? loc.join(".") : "";
        return where ? `${where}: ${msg}` : msg;
      })
      .filter(Boolean);
    if (lines.length) return lines.join("; ");
  }
  if (typeof detail === "string" && detail) return detail;
  const error = (data as { error?: unknown })?.error;
  if (typeof error === "string" && error) return error;
  return `HTTP ${status}`;
}

/** A 401 from these is the server's answer about a password somebody just
    typed, not news that the session died. Bouncing to the sign-in screen
    there would throw away the form a person mistyped one field of — on the
    account page, that was everything they had filled in. */
const PASSWORD_CHECKS = ["/auth/login", "/auth/password"];

function signedOut(path: string) {
  if (PASSWORD_CHECKS.some((p) => path.startsWith(p))) return;
  // The two screens that exist for people without a session. Redirecting off
  // a setup link would strand the person the link was made for.
  if (location.hash.startsWith("#/login") || location.hash.startsWith("#/setup")) return;
  location.hash = "#/login";
}

export async function api<T = unknown>(
  method: string,
  path: string,
  body?: unknown,
): Promise<T> {
  const response = await fetch(path, {
    method,
    // Same-origin is the browser's default; said out loud because the cookie
    // riding along is now the whole of how this app authenticates.
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data: unknown = null;
  try {
    data = await response.json();
  } catch {
    /* empty body */
  }
  if (!response.ok) {
    if (response.status === 401) signedOut(path);
    throw new ApiError(response.status, errorText(data, response.status));
  }
  return data as T;
}

export const get = <T = unknown>(path: string) => api<T>("GET", path);
export const post = <T = unknown>(path: string, body?: unknown) => api<T>("POST", path, body);
export const patch = <T = unknown>(path: string, body?: unknown) => api<T>("PATCH", path, body);
export const put = <T = unknown>(path: string, body?: unknown) => api<T>("PUT", path, body);
export const del = <T = unknown>(path: string) => api<T>("DELETE", path);

/** GET an endpoint that returns plain text (run traces) — no JSON parsing. */
export async function getText(path: string): Promise<string> {
  const response = await fetch(path, { credentials: "same-origin" });
  if (!response.ok) {
    if (response.status === 401) signedOut(path);
    let detail = `HTTP ${response.status}`;
    try {
      detail = errorText(JSON.parse(await response.text()), response.status);
    } catch {
      /* not a JSON error body */
    }
    throw new ApiError(response.status, detail);
  }
  return response.text();
}

// ── people: who is signed in, and what they hold ───────────────────────────────

/** GET /auth/me. `via` says which credential made the request — always
    "session" from this app, which is why it is not shown anywhere. */
export interface Me {
  id: string;
  email: string;
  display_name: string;
  is_admin: boolean;
  via: string;
}

/** GET /auth/setup — who a setup link is for, read before it is spent. */
export interface SetupInfo {
  email: string;
  display_name: string;
  purpose: "invite" | "reset" | "bootstrap";
}

/** A personal token as listed. The value itself is never in this shape: it
    exists once, in the answer to the POST that made it. */
export interface PersonalToken {
  id: string;
  name: string;
  created_at: string | null;
  expires_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
}

export interface MintedToken extends PersonalToken {
  token: string;
}

export interface SignedInSession {
  id: string;
  user_agent: string | null;
  created_at: string;
  last_seen_at: string;
  /** The browser this list is being read in. */
  current: boolean;
}

/** One row of GET /admin/users — instance admins only. */
export interface UserRow {
  id: string;
  email: string;
  display_name: string;
  is_admin: boolean;
  active: boolean;
  /** False until the person has followed their invite link. */
  has_password: boolean;
  created_at: string | null;
  deactivated_at: string | null;
  /** Someone with no password yet: the newest link they hold and whether it
      still works. Absent on the rows a write returns. */
  invite?: { expires_at: string; expired: boolean } | null;
}

/** POST /admin/users and POST /admin/users/{id}/setup-link. The setup fields
    are absent when the invite found an account that already existed. */
export interface IssuedLink extends UserRow {
  existing?: boolean;
  setup_url?: string;
  setup_path?: string;
  setup_expires_in_hours?: number;
  purpose?: "invite" | "reset";
}

/** The link to hand on, built from the origin this page is being read on.
    The server's own `setup_url` can name a host only its containers resolve
    (`http://api:8080` inside compose); the browser always knows where it is. */
export function setupLink(issued: IssuedLink): string | null {
  return issued.setup_path ? `${location.origin}${issued.setup_path}` : null;
}

/** A person's standing on a project. Null on a project payload means the
    reader is the instance admin and not a member — they can read it because
    they run the box, and decide nothing on it. */
export type ProjectRole = "chairman" | "co_chair" | "observer";

export const ROLE_LABEL: Record<ProjectRole, string> = {
  chairman: "Chairman",
  co_chair: "Co-chair",
  observer: "Observer",
};

export interface PersonRef {
  id: string;
  email: string;
  display_name: string;
}

/** One row of GET /admin/projects/{id}/members, chairman first. */
export interface MemberRow {
  user_id: string;
  email: string;
  display_name: string;
  role: ProjectRole;
  active: boolean;
}

/** POST /admin/projects/{id}/chairman. */
export interface ChairHandover {
  chairman: PersonRef;
  members: MemberRow[];
}

// ── shared shapes (mirrors the observe/admin API) ──────────────────────────────

export interface ProjectSummary {
  id: string;
  slug: string;
  name: string;
  status: string;
  goal: string;
  my_role: ProjectRole | null;
  can_steer: boolean;
}

/** The one sentence for why this project is quiet, written server-side beside
    the ladder that decided it.

    It used to be written here instead, in three separate switch statements. The
    backend grew a `pacing` gate; none of the three learned about it, so a brake
    that stops work every hour rendered as "nothing blocking — a run should
    start shortly". Nothing in the browser decides this any more. */
export interface ActivityBrief {
  tone: "ok" | "warn" | "serious" | "critical";
  chip: string;
  /** Tile-sized, lowercase, no trailing period. */
  short: string;
  headline: string;
  detail: string;
  /** Does this deserve the box above the tabs? False when the project is
      simply working — a banner that fires when things are fine teaches the
      reader to stop reading it. */
  banner: boolean;
  /** Set only on briefs that are waiting out a clock, and only those: together
      with `clears_at` it is what makes a banner dismissible. */
  sig: string | null;
  clears_at: string | null;
}

/** How many wakes that only read messages the project may spend, and has. */
export interface InboxReading {
  used_today: number;
  cap_today: number;
  used_this_hour: number;
  cap_this_hour: number;
}

/** GET /observe/projects/:id/inbox — every agent's unread messages, newest
    first. The same rows the dispatcher counts, so this and the banner agree. */
export interface InboxView {
  unread: number;
  reading: InboxReading;
  agents: {
    id: string;
    name: string;
    kind: string;
    team_name: string | null;
    unread: number;
    messages: { id: string; channel_id: string; channel: string; from_agent: string | null;
                from_user: string | null; from_name: string | null; body: string; at: string }[];
  }[];
}

/** Why work is or isn't starting — the dispatcher's own gates, read-only.
    `blocked_by` names the first gate stopping a run, and is null only when
    there is genuinely nothing to do. Prefer `brief` for anything you render;
    `blocked_by` is for highlighting the tile the gate belongs to. */
export interface Activity {
  blocked_by:
    | "daily_runs"
    | "pacing"
    | "governance_reserve"
    | "budget_reserve"
    | "daily_money"
    | "concurrency"
    | "agents_busy"
    | "wake_ceiling"
    | "coalescing"
    | "scheduled"
    | "no_lead"
    | "paused_agents"
    | "stood_down_agents"
    | "stalled_requirement"
    | "rework_owed"
    | "awaiting_chairman"
    | "awaiting_ceo"
    | "blocked_tasks"
    | "checks_lost"
    | "checking"
    | "review_owed"
    | "delivery_ready"
    | "inbox_runs"
    | null;
  brief: ActivityBrief;
  daily_runs: { used: number; cap: number; resets_at: string };
  /** The trailing-hour brake. Clears run by run rather than resetting. */
  pacing: { used: number; cap: number; frees_at: string | null };
  /** The slice of the day only a review or a re-forecast may spend. */
  governance_reserve: { reserved: number; ordinary_cap: number; active: boolean };
  /** Today's share of a job budget spread to its deadline, when it is. */
  daily_money: { share: number; spent_today: number; days_left: number;
    unit: "USD" | "tokens"; resets_at: string } | null;
  /** The budget for the whole job, when the project has one. Past
      `reserve_line` only the CEO runs, to hand in what it has. */
  job_budget: { budget: number; spent: number; unit: "USD" | "tokens"; left: number;
    reserve_line: number; in_reserve: boolean } | null;
  /** When the hourly ceiling next lets someone through. `frees_at` is null
      when nothing is actually held behind it. */
  wake_ceiling: { cap: number; frees_at: string | null; agents_held: number };
  /** Notices and messages waiting for a third, or for the oldest to age out. */
  coalescing: { ripe_at: string | null; agents_held: number };
  concurrency: { in_flight: number; cap: number };
  /** The reading lane: wakes that only read messages, on their own ceiling. */
  inbox_runs: InboxReading;
  waiting: {
    /** claimable + gated. Kept because "how much is open" is still a question;
        never render it as "ready to run" — that was the original lie. */
    ready_tasks: number;
    claimable_tasks: number;
    /** Ready, but carrying a start time that has not arrived. */
    gated_tasks: number;
    claimed_tasks: number;
    blocked_tasks: number;
    /** Finished work the platform is still verifying. Counted so a board
        holding only checking rows reads as work in hand, not as empty. */
    checking_tasks: number;
    reviewing_tasks: number;
    notices: number;
    /** Messages agents would wake to read — the rows the agent inbox lists. */
    unread: number;
    agents_with_work: number;
  };
  /** Work that exists but the dispatcher cannot reach. */
  board: {
    claimable: number;
    gated: number;
    next_gate_at: string | null;
    blocked: number;
    /** Rows with the platform's own checker (tasks + command requirements). */
    checking: number;
    /** Finished work waiting on a read by somebody who did not write it. */
    reviewing: number;
    /** The wedged subset: checks whose run no longer exists anywhere. The
        janitor requeues these itself; named here so the quiet has a name. */
    checks_lost: string[];
    leaderless_teams: string[];
    /** Seats the chairman paused: an intervention, and the fix is to resume. */
    paused_agents: string[];
    /** Seats whose role finished. Opposite fix — move the work, do not resume
        somebody whose job is over. */
    stood_down_agents: string[];
    stalled_requirements: string[];
    rework_owed: string[];
    proposed_requirements: string[];
    /** Which of the pending decisions the authority dial hands to the CEO —
        "scope", "verdicts". Empty under the Supervised dial. */
    ceo_decides: string[];
    observable_checking: string[];
    plan_open: boolean;
    unreachable: string | null;
  };
  agents: {
    id: string;
    name: string;
    kind: string;
    busy: boolean;
    wakes_last_hour: number;
    wake_cap: number;
    wake_slot_frees_at: string | null;
    pending: number;
    /** What the total is made of. `pending` alone reads like a task count and
        is not one — it is work + notices + unread, and a non-zero value means
        this agent will be woken and will spend a run. */
    pending_detail: {
      work: number;
      notices: number;
      unread: number;
      heartbeat: number;
    };
    /** When this agent's batched wake lands, if one is being held. */
    batching_until: string | null;
  }[];
}

/** A credential's circuit breaker (yaaf.core.breakers): open while its
    provider keeps failing, half-open while a run tries it again. */
export interface BreakerState {
  status: "open" | "half_open" | "closed";
  failures: number;
  opened_at: string | null;
  open_until: string | null;
  last_error: string | null;
}

/** A Code Factory's coding key: what its repo seats code with. */
export interface CodingView {
  /** False on every project that is not a Code Factory. */
  applies: boolean;
  credential_id: string | null;
  name: string | null;
  provider: string | null;
  label: string | null;
  bills: string | null;
  /** The coding tool those seats are driven by. */
  harness: string | null;
  /** The seats that code with it. */
  seats: string[];
  /** Whether those seats' reviews go on it too. Off, only their task work
      does; their inbox, notices and reviews run on the billing credential. */
  reviews: boolean;
  /** Why the project will not start as it stands, in the server's words. */
  refusal: string | null;
}

export interface FallbackView {
  credential_id: string | null;
  name: string | null;
  provider: string | null;
  /** Class seats are on the fallback right now. */
  active: boolean;
  /** The billing credential's breaker; null while it has never failed. */
  breaker: BreakerState | null;
}

export interface Dashboard {
  id: string;
  slug: string;
  name: string;
  status: string;
  status_reason: string | null;
  /** A stopped project whose workspace the chairman asked to delete, and
      when the runner finished doing it. */
  workspace_delete_requested_at?: string | null;
  workspace_deleted_at?: string | null;
  goal: string;
  /** The rest of the brief every agent reads under the goal: the chairman's
      current orders, and the ones he took back. */
  standing_orders: string[];
  retired_orders: string[];
  brief_confirmed_at: string | null;
  billing_mode: string;
  /** explore | deliver | operate | code_factory — what the chairman chose. */
  mode: string;
  /** What the screens gate on: explore | deliver | operate. A Code Factory
      being built reads as deliver, one in upkeep as operate. */
  shape: "explore" | "deliver" | "operate";
  /** Code Factory only: build, then upkeep. */
  factory_phase: "build" | "upkeep" | null;
  /** A factory plugin's kind ("plugin:<key>") and its mode; null otherwise. */
  kind?: string | null;
  kind_mode?: string | null;
  /** The project-home section the plugin declares, its data, or why not. */
  kind_view?: KindView | null;
  month_to_date: {
    usd: number;
    tokens_in: number;
    tokens_out: number;
    cache_creation: number;
    cache_read: number;
  };
  caps: { monthly_usd_cap: number; monthly_token_cap: number };
  open_tasks: number;
  queue_ceiling: number;
  external_evidence_in_window: number;
  /** Yesterday, as a pair: what the project spent and what the outside world
      verifiably did about it. They travel together or not at all — either one
      alone is a number that flatters. */
  spend_24h: number;
  evidence_24h: number;
  drought_active: boolean;
  runs: { running: number; queued: number };
  activity: Activity;
  /** True while the resident CEO chat session is live — boardroom replies
      arrive in seconds instead of via queued runs. */
  chat_live: boolean;
  /** True when a message to the CEO would go unanswered for now: no live chat
      session, and its replies kept failing so the reply lane is held. The only
      "can't reply" — the activity banner is about work, which talk bypasses. */
  chat_held: boolean;
  pending_approvals: number;
  /** Requirements the CEO proposed and is parked on — a decision only the
      chairman can make, taken on the Plan tab. */
  requirements_proposed: number;
  /** Boardroom messages the reader has not seen yet — theirs, not the
      project's. Null for a reader with no seat on this project. */
  boardroom_unread: number | null;
  ceo_judgment: {
    tasks_created: number;
    tasks_with_verified_external: number;
    conversion: number | null;
  };
  constitution: Record<string, unknown>;
  /** Explore's bounded window, if the chairman set one. */
  deadline: string | null;
  /** Deliver, while running: what still stands between here and COMPLETED.
      Empty array = ready for the chairman's confirmation. Null elsewhere. */
  delivery_outstanding: string[] | null;
  /** Operate: the open turn of the rhythm. */
  cycle: {
    ordinal: number;
    opened_at: string;
    goal: string | null;
    due_at: string | null;
    due_source: { kind: string; url: string | null; note: string | null } | null;
    /** When this turn closes and is judged: the due-by if the world set one,
        the constitution's rhythm otherwise. */
    rolls_at: string;
    /** The platform's own arithmetic on whether the open work reaches the date.
        Four numbers and never a point estimate — see yaaf/server/capacity.py. */
    capacity: {
      available: number;
      needed: number;
      retry_reserve: number;
      slack: number;
      chain_hours: number;
      hours_left: number;
      feasible: boolean;
      why: string;
      basis: string;
    } | null;
  } | null;
  integrations: Record<string, unknown>;
  github_repo: string | null;
  /** Its work runs through email (the project's design, not its wiring). */
  needs_mail?: boolean;
  /** Why it cannot start for want of a mailbox, in the server's words — null when nothing about email holds it back. */
  mail_start_refusal?: string | null;
  billing_secret_id: string | null;
  billing_secret_name: string | null;
  /** What pays each provider, the billing credential first. Never a value. */
  credentials?: { provider: string; label: string; credential_id: string; name: string;
                  bills: string; billing: boolean }[];
  /** The install's own credential, when it pays a provider the project's rows
      do not: the app's provider, offered to seats without pretending the
      project holds the key. Never a value. */
  install_payer?: { provider: string; label: string; credential_id: string; name: string;
                    bills: string; billing: boolean; install: boolean } | null;
  /** Where class seats move while the billing credential's provider is
      failing, and whether they are there now. */
  fallback?: FallbackView;
  /** A Code Factory's coding key, and whether it may start without one. */
  coding?: CodingView;
  /** Drought-clock anchors: the UI counts toward the refusal. */
  created_at: string;
  last_countable_evidence_at: string | null;
  memory: MemoryUsage;
  /** The reader's standing here. Null: the instance admin, reading a project
      they are not a member of. */
  my_role: ProjectRole | null;
  /** May decide and configure — the chairman or a co-chair. */
  can_steer: boolean;
  /** May decide who decides — the chairman alone. */
  can_chair: boolean;
  chairman: PersonRef;
}

/** How full each curated memory scope is, counted the same way the refusal
    counts it. A full scope refuses every member's writes and only its curator
    can clear it, so the curator's name travels with the number. */
export interface MemoryScopeUsage {
  scope: "project" | "team";
  team_id: string | null;
  name: string;
  live: number;
  cap: number;
  curator?: string | null;
}

/** GET /observe/projects/{id}/vitals — the project home's charts. Every series
    is read from rows the dispatcher, ledger and plan meter already wrote; see
    yaaf/server/vitals.py for what each one counts. */
export interface VitalsView {
  as_of: string;
  today: {
    starts_at: string; resets_at: string; current_hour: number;
    /** Work runs per clock hour since the 00:00 UTC refill; queued runs land on the current hour. */
    hours: number[];
    used: number; daily_cap: number; wall: number; reserved: number; hourly_cap: number;
  };
  limits: {
    days: string[];
    rows: { key: string; label: string; means: string; hours: number[] }[];
  };
  runs: {
    /** finished + failed are the runs the daily limit counted; the other two never count. */
    days: { day: string; finished: number; failed: number; given_back: number; reads: number }[];
    failure_share: number | null;
    p50_s: number | null; p95_s: number | null; timeout_s: number; timed_out: number; at_once: number;
  };
  /** Results published per UTC day, the same fortnight as `limits`. */
  published: { days: string[]; counts: number[] };
  spend: {
    unit: "usd" | "tokens"; month: string; days: number[];
    spent: number; cap: number; warn_at: number; pauses_at: number; projected: number;
  };
  plan: {
    available: boolean; status: string | null; fetched_at: string | null;
    windows: { key: string; label?: string; utilization: number | null; resets_at: string | null; expired?: boolean }[];
    projects: { project_id: string; name: string; tokens: number; share: number; this: boolean }[];
    /** Projects on the same plan the reader cannot open: summed, never named. */
    others: { count: number; tokens: number; share: number };
    refused_7d: number;
  } | null;
  you: {
    open_asks: number; ask_cap: number; approvals_expired_30d: number; asks_lapsed_30d: number;
    reply_hours_median: number | null; overruns_unanswered: number;
  };
}

/** GET /observe/projects/{id}/runs/day — the Runs page. Every run started in
    the limit's day, each in one lane; see yaaf/server/runs_day.py. */
export interface RunDayView {
  as_of: string;
  timezone: string;
  day: { starts_at: string; ends_at: string };
  limit: { wall: number; counted: number; reached_at: string | null; queued: number; at_once: number;
    reads: number; reads_cap: number };
  started: { total: number; counted: number; given_back: number; reads: number; checks: number; chat: number };
  verdict: string;
  story: { text: string; strong: boolean }[];
  families: Record<string, { label: string; means: string }>;
  who: { agent_id: string; name: string; role: string; status: string; kind: string; counted: number;
    reasons: Record<string, number>; usual: number; days_since_run: number | null }[];
  by_reason: Record<string, number>;
  usual: { counted: number; by_reason: Record<string, number>; given_back: number };
  days: { day: string; counted: number }[];
  limit_days: number;
  problems: {
    given_back: { count: number; tokens: number; by_agent: Record<string, number>; why: Record<string, number> };
    ended_early: { count: number; causes: { label: string; count: number; agents: Record<string, number>; detail: string; retried_ok: boolean }[] };
    plan_refused: { count: number; peak_five_hour: number | null; metered: boolean };
    timeouts: { count: number; timeout_s: number; longest_s: number | null; longest_by: string | null; typical_s: number | null };
  };
  pauses: { at: string; action: string }[];
  runs: { id: string; agent_id: string | null; agent: string; lane: "counted" | "given_back" | "read" | "check" | "chat";
    reason: string | null; why: string; result: string; tone: "ok" | "bad" | "given" | "running"; cause: string | null;
    created_at: string; started_at: string | null; finished_at: string | null; seconds: number | null; tokens: number;
    has_trace: boolean; has_context: boolean }[];
}

export interface MemoryUsage {
  warn_ratio: number;
  scopes: MemoryScopeUsage[];
}

/** One rule from GET /admin/constitution/schema — enough to render an editor
    for it. Generated from the pydantic model, so a new rule is editable the
    moment it exists rather than when someone remembers to list it here. */
export interface ConstitutionField {
  key: string;
  label: string;
  help: string;
  group: string;
  /** The tab this rule sits under. Decided server-side beside the model, so the
      editor never keeps a list of its own to go stale. */
  theme: string;
  /** Tab order — declaration order would open on work discipline, not Money. */
  theme_rank: number;
  type: "integer" | "number" | "boolean" | "string";
  minimum: number | null;
  maximum: number | null;
  /** The values a string rule accepts — a menu instead of a guess. */
  choices: string[] | null;
  /** What the rule would be if nobody had touched it. */
  default: unknown;
}

/** One row of GET /observe/projects/{id}/health — a way the configuration can
    be silently wrong, with a plain-language fix. */
export interface HealthCheck {
  key: string;
  status: "ok" | "warn" | "fail";
  detail: string;
  where: string | null;
  /** A fix the row can apply itself. `repin` adopts a team's latest role
      version; `tempo` amends the pace to the card a project of this rhythm
      usually runs, and its other answer — keep the pace — is recorded for the
      whole project (POST /admin/projects/{id}/tempo/keep); `hire` adds the
      one team the row says is missing; `job_budget` moves a finishing project
      onto a budget for the whole job (an amendment), and its other answer —
      keep the monthly budget — is recorded (POST …/job-budget/keep). */
  action:
    | { kind: "repin"; team_id: string }
    | { kind: "tempo"; to: string; to_label: string; keep_label: string;
        changes: Record<string, unknown> }
    | { kind: "hire"; role_slug: string; team_name: string; employee: string;
        label: string }
    | { kind: "job_budget"; unit: "usd" | "tokens"; spent: number; suggested: number;
        rule: string; month_rule: string; sprint: Record<string, unknown> }
    | { kind: "upkeep_budget"; unit: "usd" | "tokens"; suggested: number; month_rule: string;
        to_label: string; changes: Record<string, unknown> }
    | null;
  /** This finding's identity: its kind and words with the numbers masked, so
      it survives a count ticking over and changes when the finding does. */
  sig: string;
  /** When the reader put this suggestion away, or null. Only warnings can be. */
  acked_at: string | null;
}

/** GET /observe/projects/:id/setup — the setup checklist (yaaf.server.checklist). */
export interface SetupStep {
  key: string;
  label: string;
  /** The project Settings section that does it (`?s=`). */
  section: string;
  required: boolean;
  detail: string;
  /** "failed": a promised credential that was given and does not work. */
  state: "done" | "skipped" | "todo" | "failed";
  /** Set on a promised credential's step: its own status. */
  credential?: "needed" | "saved" | "ok" | "failed" | "waived";
}

/** One field a promised credential takes. `origin` says who decided it:
    yaaf's catalog, the Founder's suggestion, or the chairman. */
export interface CredentialField {
  key: string; label: string; help: string; secret: boolean; file: boolean;
  origin: "catalog" | "suggested" | "user"; given?: boolean;
}
export interface CredentialResult {
  ok: boolean; summary: string; fix: string[]; kind: "verified" | "suggested" | "none"; at?: string;
}
/** GET /observe/projects/{id}/credential_needs — see yaaf/server/credential_needs.py. */
export interface CredentialNeedView {
  id: string; service: string; label: string; purpose: string; source: string;
  status: "needed" | "saved" | "ok" | "failed" | "waived";
  /** In yaaf's catalog: exact fields and a verified test. */
  known: boolean;
  fields: CredentialField[];
  roles: string[]; used_by: string[];
  /** The suggested call, as he is shown it before pressing Run. */
  check: { method: string; url: string; headers: Record<string, string>; reads: string } | null;
  last_check: CredentialResult | null;
  last_use: { at: string; ok: boolean; by: string; detail: string } | null;
  complete: boolean;
}
export interface SetupView {
  /** Shown at all: a step is left and nobody closed the list. */
  open: boolean;
  closed_at: string | null;
  steps: SetupStep[];
  settled: number;
  total: number;
  next: { key: string; label: string; section: string } | null;
}

/** GET /me/pins — the places this person pinned under a project. */
export interface Pin {
  /** A path inside the project, with its query: "details/deliverables". */
  to: string;
  label: string;
  /** Set for a pin that only makes sense in one project, like one file. */
  project_id: string | null;
}
export interface PinsView {
  pins: Pin[];
  /** Nobody changed them: this is the default set. */
  default: boolean;
  max: number;
}

export interface ProjectHealth {
  ok: boolean;
  all_ok: boolean;
  checks: HealthCheck[];
}

/** What the platform made in Slack for a project, room by room. Returned by
    project creation (when an app-wide Slack connection is configured and auto-create
    is on — the boardroom only) and by the "create missing channels" button, which
    makes the rest.

    `deferred` is the rooms this run deliberately left alone: on the creation path
    that is leadership and every team room, so the screen can say they are a click
    away rather than leaving a chairman to wonder where they went. */
export interface SlackProvision {
  ok: boolean;
  visibility?: string;
  detail: string;
  channels: {
    key: string;
    label: string;
    name: string;
    channel_id: string | null;
    created: boolean;
    already_mapped: boolean;
    invited: boolean;
    error?: string;
  }[];
  deferred?: { key: string; label: string; name: string }[];
}

/** A project data source (MCP server) as stored in dash.integrations["mcp_servers"]. */
export interface McpServerEntry {
  name: string;
  url_secret: string;
  bearer_secret?: string;
  roles: string[];
  url_host: string;
  url_port: number;
  /** inline = mounted as mcp__<name>__* tools (results enter the model's
      context); bulk = reachable only via data_fetch, which writes results to a
      workspace file. Absent on sources saved before the field existed. */
  access?: "inline" | "bulk";
  /** Absent on sources saved before OAuth existed: a stored token then means
      bearer, nothing means an open server. */
  auth?: "none" | "bearer" | "oauth";
  /** OAuth connection state, present when auth === "oauth". The tokens
      themselves live in encrypted secrets; this is only what the page shows. */
  oauth?: {
    status: "needs_auth" | "pending" | "connected" | "needs_reauth";
    expires_at?: string | null;
    client_id?: string;
    scope?: string | null;
    error?: string;
  };
  last_check?: {
    ok: boolean;
    detail: string;
    at: string;
    /** Which way it failed (or "ok"), so the row can name the fix. Absent on
        checks recorded before states existed. */
    state?: SourceState;
    tools?: number;
  };
}

export type SourceState =
  | "ok" | "unauthorized" | "not_found" | "not_mcp" | "no_tools" | "blocked" | "timeout"
  | "unreachable" | "needs_signin" | "needs_reauth";

/** One row of GET /admin/secrets. Values never ride it — except, for someone
    who could reveal them anyway, a plain value whole and a secret's last four. */
export interface SecretRow {
  id: string;
  name: string;
  project_id: string | null;
  role_scopes: string[];
  kind: "service" | "billing";
  /** Set => the credential IS a file; its variable holds the path, not the value. */
  filename: string | null;
  visibility: "secret" | "plain";
  created_at: string | null;
  updated_at: string | null;
  value?: string;
  hint?: string;
  size_bytes?: number;
}

export interface SecretHistoryRow {
  at: string;
  action: string;
  by: string;
  what: string;
  reason?: string | null;
}

export interface TaskRow {
  id: string;
  title: string;
  status: string;
  team_id: string;
  team_name: string | null;
  parent_task_id: string | null;
  assignee: string | null;
  claimed_by: string | null;
  /** Agent name of whoever holds the task (claimed or assigned). */
  holder_name: string | null;
  external: boolean;
  /** Who the result is written for; it shapes the write-up, never who is told. */
  result_for?: "team" | "chairman" | "outside";
  success_test: { type: string; command?: string; target?: string };
  evidence: string | null;
  check_output: string | null;
  blocked_reason: string | null;
  /** A start time the CEO set. Until it passes the task is READY but nobody
      may claim it and nobody is woken for it — so it must never render as
      plain "ready". */
  not_before: string | null;
  /** The bet this work serves; tasks inherit meaning — and mortality — from it. */
  hypothesis_id: string | null;
  /** Chairman spot-audit verdict on the completion; null = never audited. */
  audit_status: string | null;
  /** The requirement this work is for — the middle link of goal → requirement → task. */
  requirement_id?: string | null;
  updated_at?: string | null;
}

export interface MessageRow {
  id: string;
  from_agent: string | null;
  from_user: string | null;
  from_name?: string | null;
  thread_id: string | null;
  frozen?: boolean;
  body: string;
  at: string;
  /** What the chairman's line was read as (yaaf/server/intent.py). Only an
      order or an approval the reader was sure of lets the CEO act on it. */
  read_as?: ReadAs | null;
}

export type ReadAsLabel = "order" | "approval" | "hold" | "question" | "venting" | "info";
export interface ReadAs { label: ReadAsLabel; confidence: number; by: string; acts: boolean }

/** GET /observe/projects/:id/conversations — the Messages page: each room,
    and each conversation in it with how it ended (yaaf/server/conversations.py). */
export type ConversationOutcome = "handoff" | "answered" | "waiting" | "stuck" | "frozen" | "note";
export interface ConversationPerson { id: string; name: string; role: string }
export interface Conversation {
  id: string;
  room: string;
  title: string;
  outcome: ConversationOutcome;
  started_by: string | null;
  people: string[];
  replies: number;
  started_at: string;
  last_at: string;
  frozen: boolean;
  to: string | null;
  unread: string[];
  unread_ids: string[];
  read: string[];
  /** Of `unread`, the ones with no run since the last word. */
  asleep: string[];
  refs: { kind: "task" | "goal" | "file"; id: string; label: string }[];
  messages: { id: string; from: string | null; body: string; at: string }[];
}
export interface ConversationsView {
  days: number;
  rooms: { id: string; kind: string; name: string; members: string[]; last_at: string | null; open: number }[];
  people: Record<string, ConversationPerson>;
  conversations: Conversation[];
  /** Agents with unread mail, and why each has not read it (the dispatcher's gates). */
  agents: (ConversationPerson & { unread: number; oldest_at: string; why: string; fault: boolean; busy: boolean })[];
}

export interface ChannelRow {
  id: string;
  kind: string;
  team_id: string | null;
  team_name: string | null;
}

/** One remembered fact — project scope is curated by the CEO, team scope by
    the team's lead. */
export interface MemoryRow {
  id: string;
  scope: "project" | "team";
  team_id: string | null;
  kind: string;
  subject: string;
  body: string;
  at: string;
}

export interface RunRow {
  id: string;
  agent_id: string | null;
  agent_name: string | null;
  team_name: string | null;
  kind: string;
  status: string;
  trigger: Record<string, unknown>;
  attempt: number;
  tokens_in: number;
  tokens_out: number;
  cache_creation: number;
  cache_read: number;
  model: string | null;
  effort: string | null;
  cost_usd: number | null;
  refusals: number;
  /** The last wall this run hit — set whenever the platform refused a call. */
  last_refusal: string | null;
  /** The call that was refused, e.g. "/agent/tasks". */
  last_refusal_route?: string | null;
  last_refusal_at: string | null;
  /** When the same call that was refused later went through in this run. A
      retry that worked is not a reason to doubt what the agent then said. */
  last_refusal_cleared_at: string | null;
  summary: string | null;
  has_trace: boolean;
  has_context: boolean;
  /** Last lease heartbeat. The only thing that separates a live resident chat
      session from a hung run, since both read as "running" for hours. */
  heartbeat_at: string | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface SpendBucket {
  key: string;
  label: string;
  runs: number;
  tokens_in: number;
  tokens_out: number;
  cache_creation: number;
  cache_read: number;
  usd: number;
}

export interface SpendReport {
  group_by: string;
  days: number;
  window: "days" | "month";
  since: string;
  rows: SpendBucket[];
}

/** Every measure the install-wide rollup carries. `usd` is only ever what a
    provider billed; `plan_tokens` is the part of `tokens` that ran on a
    subscription, whose bill is the plan's flat fee (yaaf.server.spend_rollup). */
export interface SpendMeasures {
  tokens_in: number;
  tokens_out: number;
  cache_creation: number;
  cache_read: number;
  tokens: number;
  plan_tokens: number;
  usd: number;
}

export type SpendEvery = "day" | "week" | "month";
export type SpendGroupBy = "provider" | "model" | "project";

export interface InstallSpend {
  every: SpendEvery;
  group_by: SpendGroupBy;
  kind: "model_usage" | "all" | "external_spend" | "infra";
  paid_in: "usd" | "tokens" | null;
  tz: string;
  /** Effective window, on the reader's calendar: `since` snapped to its bucket. */
  since: string;
  until: string;
  filters: { project: string[]; provider: string[]; model: string[] };
  totals: SpendMeasures & { runs: number };
  groups: (SpendMeasures & { key: string; label: string; runs: number; slug?: string })[];
  rows: (SpendMeasures & {
    project_id: string; project: string; slug: string;
    provider: string; provider_label: string; model: string; runs: number;
  })[];
  series: (SpendMeasures & {
    start: string; end: string;
    by: Record<string, { usd: number; tokens: number; plan_tokens: number }>;
  })[];
  options: {
    projects: { id: string; slug: string; name: string; spent: boolean }[];
    providers: { key: string; label: string }[];
    models: string[];
  };
  notes: { dollars: string; tokens: string };
}

export interface AmendmentRow {
  id: string;
  reason: string;
  changes: Record<string, unknown>;
  status: "pending" | "applied" | "cancelled";
  proposed_at: string;
  effective_at: string;
  disclosed: boolean;
}

/** One decision the CEO made on its own authority. Never pending, never
    expiring — the disclosure half of the autonomy dial, as a record you read
    and can reverse rather than a request that blocks you. */
export interface CeoDecisionRow {
  id: string;
  at: string;
  action: string;
  /** "the plan" | "the date" | "a credential" — what it touched. */
  about: string;
  by: string;
  what: string;
  reason: string | null;
  detail: Record<string, unknown>;
}

export interface ApprovalRow {
  id: string;
  kind: string;
  title: string;
  body: string;
  /** The filer's own recommendation, in a sentence; null on older rows. */
  recommendation?: string | null;
  undo?: string | null;
  amount_usd: number | null;
  status: string;
  requested_by: string;
  expires_at: string;
  decided_at: string | null;
  /** The chairman's note — the agent reads it, so history shows it. */
  decision_note: string | null;
  /** A brief only: the direction the CEO wrote back for you to confirm.
      Confirming it replaces the goal and the standing orders. */
  brief?: BriefDraft | null;
  capacity?: CapacityAsk | null;
  /** A tool permission request: the one move approving it makes. */
  tool_permission?: ToolPermissionAsk | null;
  /** An assist asking your yes on a change: approving it approves that change
      on that commit. */
  change?: ChangeAsk | null;
  /** An assist asking you to answer a flag (a merge freeze): yes answers it. */
  flag?: { flag_id: string; kind: string } | null;
  /** Your note, and the CEO's answer to it once given. */
  held_note?: HeldNote | null;
}

/** The platform files "what happens without it" as the last line of every
    request it composes (approval_request, capacity_request). Split off, it
    goes under "if you say no" in the CEO's own words, instead of sitting at
    the foot of the case beside a generic sentence that guessed at it. */
const WITHOUT = "What happens without it: ";

export function splitWithout(body: string): [string, string | null] {
  const at = body.lastIndexOf(WITHOUT);
  if (at < 0) return [body, null];
  return [body.slice(0, at).trimEnd(), body.slice(at + WITHOUT.length).trim()];
}

export interface ChangeAsk {
  change_id: string;
  number: number;
  sha: string;
  /** The gates only your yes passes: "ci_config", "protected". */
  waits_on: string[];
}

export interface BriefDraft {
  goal: string;
  standing_orders: string[];
  retired: string[];
  what_changed?: string;
}

// ── the Desk: cross-project attention, one request ─────────────────────────────

export interface DeskApproval {
  id: string;
  title: string;
  kind: string;
  amount_usd: number | null;
  expires_at: string;
  capacity?: CapacityAsk | null;
  tool_permission?: ToolPermissionAsk | null;
  /** Whether a yes can be undone, where the kind alone says (yaaf.server.rows). */
  undo?: string | null;
  /** What silence decides on this project. */
  if_silent?: "approved" | "declined";
  /** The filer's own recommendation, in a sentence — null on kinds filed
      without one (assist, brief) and on rows older than the field. */
  recommendation?: string | null;
}

/** The CEO asking for one data source tool to move. Approving it is what
    moves it; the CEO cannot, and nothing said in conversation does. */
export interface ToolPermissionAsk {
  source: string;
  tool: string;
  from: ToolPermission;
  to: ToolPermission;
  kind?: ToolKind;
}

export type ToolPermission = "allow" | "deny";
export type ToolKind = "read" | "write" | "unknown";

/** One tool a data source offers, as the platform recorded it. Every agent
    call is checked against `permission` before it is forwarded. */
export interface DataSourceTool {
  source: string;
  name: string;
  title: string | null;
  description: string | null;
  input_schema: { properties?: Record<string, { type?: string; description?: string }>;
    required?: string[] } | null;
  annotations: Record<string, unknown> | null;
  kind: ToolKind;
  kind_reason: string;
  permission: ToolPermission;
  /** default: the kind decided it · allowlist: the source's saved list ·
      chairman: a tick on this page · approval: a yes to the CEO's request. */
  decided_by: "default" | "allowlist" | "chairman" | "approval";
  decided_at: string | null;
  first_seen_at: string | null;
  last_seen_at: string | null;
  /** The server stopped listing it; its row and permission are kept. */
  gone: boolean;
}

/** A capacity request's dial. Approving it is what raises the dial. */
export interface CapacityAsk {
  rule: string;
  from: number;
  to: number;
  shared: boolean;
}

/** A note you wrote on a decision, held until the CEO answers it. */
export interface HeldNote {
  id: string;
  about: string;
  note: string;
  created_at: string;
  reply: string | null;
  /** True: the CEO said it applies from now on, and put it in the brief. */
  standing: boolean | null;
  answered_at: string | null;
}

/** Something you asked to be told: you note it, there is nothing to decide. */
export interface HeadsUpRow {
  id: string;
  project_id: string;
  title: string;
  body: string;
  /** The standing order in your brief that asked for it. */
  standing_order: string;
  created_at: string;
  acknowledged_at: string | null;
  note: HeldNote | null;
}

/** One of the CEO's questions to you, live or settled. Shaped like an
    approval because from your side it is the same kind of thing: clocked,
    addressed to you, and it resolves whether or not you answer. The
    difference is only what happens at the clock — an approval decides itself
    per the constitution, an ask hands back to the CEO's own stated default. */
export interface AskRow {
  id: string;
  title: string;
  body: string;
  status: "open" | "answered" | "lapsed" | "closed";
  asked_by: string;
  answer_by: string;
  default_action: string;
  /** The choices, when the question has them, and the CEO's pick. */
  options: string[];
  recommendation: string | null;
  asked_in_message_id: string;
  answered_at: string | null;
  lapsed_at: string | null;
  closed_at: string | null;
}

/** A question the CEO is waiting on you for. It never blocks the project:
    `default_action` is what happens at `answer_by` if you say nothing. */
export interface DeskAsk {
  id: string;
  title: string;
  body: string;
  answer_by: string;
  default_action: string;
  /** The choices, when the question has them; answering is one click. */
  options?: string[];
  recommendation?: string | null;
}

export interface DeskBet {
  id: string;
  statement: string;
  kill_date: string;
  blocked_tasks?: number;
}

export interface DeskProject {
  id: string;
  slug: string;
  name: string;
  status: string;
  status_reason: string | null;
  /** Nothing pays for it, so nothing it starts can run. */
  unpaid?: boolean;
  /** One verdict and one sentence, decided on the server so every surface
      says the same thing (yaaf.server.status_line). */
  status_line?: { verdict: string; headline: string; sentence: string };
  goal: string;
  billing_mode: string;
  budget: {
    unit: "usd" | "tokens"; spent: number; cap: number; warn_ratio: number;
    hard_stop_multiple: number;
  };
  open_tasks: number;
  queue_ceiling: number;
  /** Populated only for switches the chairman holds — empty on an autonomous
      project because the CEO decides these rather than parking them. */
  awaiting_you: {
    plan: number;
    /** `name` is what the owner calls it — the CEO's title for him when it
        wrote one, the statement otherwise. */
    verdicts: { key: string; statement: string; name: string }[];
    commitment: { id: string; deliver_by: string; scope_count: number } | null;
  };
  /** Code Factory changes waiting only on the chairman's approval of the
      commit (a path he marked, or the CI setup). His at every dial setting, so
      beside the approvals and asks rather than in `awaiting_you`. `why` is the
      gate's own words. */
  pending_changes?: { id: string; number: number | null; title: string; why: string }[];
  /** The reader's unread boardroom messages on this project. */
  boardroom_unread: number | null;
  evidence_7d: number;
  /** Yesterday, paired — the "burned money, proved nothing" signal. */
  spend_24h: number;
  evidence_24h: number;
  ceo_judgment: {
    tasks_created: number;
    tasks_with_verified_external: number;
    conversion: number | null;
  };
  pending_approvals: DeskApproval[];
  /** Questions the CEO put to you, each naming when it stops waiting and what
      it does then. Beside the approvals rather than in `awaiting_you`: both
      are clocked things you answer, and neither is gated on the dial. */
  pending_asks: DeskAsk[];
  /** Everything in scope is true and only your Complete is left. A decision
      like any other: Complete, reopen, or let it close itself at `closes_at`. */
  pending_signoff: { met: number; closes_at: string | null } | null;
  /** Every decision on this row, counted once by the server. Read `total`;
      never re-add the members, which is how the counts used to disagree. */
  needs_you: {
    approvals: number; asks: number; plan: number; verdicts: number;
    commitment: number; signoff: number; bets: number; frozen: number; total: number;
  };
  /** One entry per outcome — requirements in scope in stage order, or an
      Explore project's bets — so progress is drawn as outcomes, not tasks. */
  path: { key: string; status: string; stage?: number; name?: string; kind: "requirement" | "bet" }[];
  /** Proposed requirements, so the scope decision is taken where it is drawn. */
  scope_items: { id: string; key: string; name: string; statement: string; checked_by: string | null }[];
  /** A date the platform holds — never one invented for the row. */
  next_milestone:
    | { kind: "promise"; at: string; status: string; projected: string | null }
    | { kind: "bet"; at: string; id: string }
    | { kind: "window"; at: string }
    | null;
  expired_bets: DeskBet[];
  kill_dates_soon: DeskBet[];
  audit: { completed: number; audited: number; unaudited: number };
  drought: {
    active: boolean;
    window_hours: number;
    applies: boolean;
    last_countable_at: string | null;
  };
  frozen_threads: number;
  /** Conversations the pair breaker stopped, each named — the chairman's to reopen. */
  frozen_chats?: { id: string; room_id: string; room: string; people: string[]; title: string;
                   messages: number; frozen_at: string }[];
  /** Its work runs through email and no mailbox is on. */
  mail_missing?: boolean;
  /** Email threads the loop breaker stopped — each one the chairman's to reopen. */
  frozen_mail?: { id: string; counterpart: string; subject: string; frozen_at: string | null }[];
  runs_running: number;
  last_run_at: string | null;
}

export interface DeskView {
  as_of: string;
  /** Terminal projects (stopped, completed). Always counted, even when
      `?live=true` has kept them out of `projects`. */
  finished: number;
  projects: DeskProject[];
  /** The reader's own snoozes still running (yaaf/server/api/me.py). */
  snoozed?: { item_key: string; project_id: string; until: string }[];
}

// ── the fire drill: the project, run for nothing ───────────────────────────────

export interface RehearsalStep {
  key: string;
  label: string;
  ok: boolean;
  /** True for steps this project's SHAPE makes inapplicable — an Explore
      project has no plan gate and no commitment by design, and drawing those
      as misses would report an absent feature as a broken one. */
  na?: boolean;
  /** Why the rung does not apply: an Explore shape, or a rule left off. */
  na_reason?: string | null;
  detail: string | null;
  tick: number | null;
}

export interface RehearsalReport {
  ok: boolean;
  verdict: string;
  spec: { slug: string | null; name: string | null; mode: string; goal: string; teams: number };
  ticks: number;
  walk: RehearsalStep[];
  /** Grouped: a crew that hits one wall nine times has one problem. */
  refusals: { path: string; error: string; count: number; agents: string[] }[];
  /** Every point the project stopped and waited for a human. The autonomy
      dial in numbers, which nothing else could produce before the money. */
  interventions: { kind: string; count: number; first_tick: number; examples: string[] }[];
  /** Facts about the project's shape that no refusal reports — a CEO with
      nobody to give work to never files a task, so there is no wall to see. */
  findings?: string[];
  plan?: { requirements: number; estimated_runs: number; adjusted_runs: number;
           multiplier: number };
  capacity?: { feasible: boolean; why: string; available: number; needed: number;
               slack: number; chain_hours: number };
  money?: { unit: "usd" | "tokens"; cap: number | null; runs: number;
            usd_per_run: number | null; source: string | null; total: number | null;
            break_even_usd_per_run: number | null; fits: boolean | null; why?: string };
  health?: HealthCheck[];
  relaxed: { rule: string; why: string }[];
  not_exercised: string[];
  /** What the install already has wired that the drill cannot exercise — read
      from a live session by the route that ran the drill, because the drill's
      own database is a throwaway one. Null when nobody could look (the CLI on
      a checkout). */
  install?: {
    slack: { bot_token: boolean; signing_secret: boolean; app_token: boolean;
             chairman_user: boolean; auto_create_channels: boolean };
    notifications: { email: boolean; webhook: boolean };
  } | null;
  caveat: string;
}

// ── the agenda: the future tense ───────────────────────────────────────────────

export interface AgendaEvent {
  at: string;
  /** The local day it lands on, so the strip and the list agree. */
  day: string;
  kind: string;
  label: string;
  detail: string | null;
  /** `consequence` resolves without you, `deadline` is a promise coming due,
      `meeting` wants you in the room, `projection` is arithmetic not a promise. */
  tone: "consequence" | "deadline" | "meeting" | "projection" | "flat";
  where: string | null;
}

export interface AgendaRhythm {
  kind: string;
  label: string;
  detail: string | null;
  every: string;
  next: string | null;
  days: string[];
}

export interface AgendaView {
  as_of: string;
  days: number;
  horizon: string;
  timezone: string;
  first_day: string;
  day_list: string[];
  live: boolean;
  rhythms: AgendaRhythm[];
  events: AgendaEvent[];
  /** Why something a chairman expects to see is not on the calendar. */
  notes: string[];
}

export interface EvidenceRow {
  id: string;
  kind: string;
  provenance: string;
  verification: string;
  description: string;
  source_url: string | null;
  verifier_notes: string | null;
  /** The task this proves — the link that lets a bet report its own proof. */
  task_id: string | null;
  /** What that task had to prove, so a claim can be read without the board. */
  task_title: string | null;
  /** Whether the verifier stored a copy of what it fetched. */
  has_snapshot: boolean;
  at: string;
}

export interface HypothesisRow {
  id: string;
  statement: string;
  kill_condition: string;
  kill_date: string;
  status: string;
  extended_once: boolean;
}

/** Who or what looked at a result before it reached the chairman. */
export interface ResultCheck {
  kind: "platform" | "reviewer" | "judged" | "pending";
  label: string;
  who?: string;
  note?: string | null;
}

/** One published deliverable, its newest version, for the Results page. */
export interface ResultRow {
  name: string;
  key: string;
  version: number;
  versions: number;
  size: number;
  published_at: string;
  made_by: { id: string; name: string } | null;
  checks: ResultCheck[];
  checked: "platform" | "reviewer" | "judged" | "unchecked";
  serves: { key: string; statement: string }[];
  task: { id: string; title: string } | null;
  run_id: string | null;
  cost: { usd: number; runs: number; failed: number };
  /** Its own first lines, lifted at publish: what it found. */
  opening?: string | null;
  /** How often a person opened it in the app. */
  opens?: number;
  /** Who it was written for; null on files from before this was recorded. */
  result_for?: "team" | "chairman" | "outside" | null;
}

export interface ResultsView {
  goal: string;
  results: ResultRow[];
  counts: { platform: number; reviewer: number; judged: number; unchecked: number };
  total: number;
  listed: number;
}

/** What one run did, from the platform's own rows. */
export interface RunDid {
  run_id: string;
  agent_id: string | null;
  status: string;
  started_at: string | null;
  finished_at: string | null;
  cost_usd: number | null;
  model: string | null;
  summary: string | null;
  steps: { at: string; kind: string; text: string }[];
  more_steps: number;
  tools: { tool: string; times: number }[];
  has_trace: boolean;
}

/** What a person runs on and has cost this month (`month_share` is their part
    of the project's own month, 0..1). */
/** Model, effort and harness, as a seat or its role names them. */
export interface SeatChoice { model: string | null; effort: string | null; harness: string | null }

export interface SeatWork {
  model: string;
  model_id: string;
  provider: string;
  /** What it runs at and on, resolved: its own choice, else its role's. */
  effort: string;
  harness: string;
  /** What the seat names for itself; each null follows the role. */
  overrides: SeatChoice;
  /** What the role names — what clearing an override returns the seat to. */
  role_seat: SeatChoice;
  month_usd: number;
  month_share: number;
}

export interface OrgView {
  ceo: ({
    id: string; name: string; status: string;
    role_slug: string | null; role_name: string | null;
  } & Dormancy & Partial<SeatWork>) | null;
  teams: {
    id: string;
    name: string;
    role_slug: string | null;
    /** The role as the library names it, and the version this team is pinned
        to — a team runs the version it was hired under until the chairman
        adopts a newer one, so both halves are needed to know what it runs. */
    role_name: string | null;
    role_version: number | null;
    role_latest_version: number | null;
    lead_agent_id: string | null;
    /** Derived, never stored: a team is stood down by standing its people
        down, so "is this team working" is a question about its members. */
    running: boolean;
    stood_down_at: string | null;
    /** When this role's job ends, declared while planning and fired by the
        platform. `{kind: "requirement_met", keys: [...]}` or
        `{kind: "stage_cleared", stage: n}`. */
    stand_down_when: { kind: string; keys?: string[]; stage?: number } | null;
    /** The last roster change on this team — a hire, stand-down or recall —
        with who made it and why. `recent` while it is under a week old, which
        is how long the chart draws the team as new. */
    last_change: {
      action: "hire" | "stand_down" | "recall";
      at: string;
      by: string;
      by_agent: boolean;
      reason: string | null;
      recent: boolean;
    } | null;
    agents: ({
      id: string; name: string; status: string; stood_down_reason: string | null;
    } & Dormancy & Partial<SeatWork>)[];
  }[];
}

/** Who works when: each person's runs over the last half day and the wakes
    scheduled for the next. */
export interface ScheduleView {
  now: string;
  from: string;
  to: string;
  timezone: string;
  live: boolean;
  rows: {
    agent_id: string;
    name: string;
    team: string;
    paused: boolean;
    ran: { at: string; until: string; run_id: string; status: string }[];
    next: { at: string; label: string }[];
    wakes: string;
  }[];
}

/** One line of the project's record, with the permission it ran on. */
export interface RecordLine {
  at: string;
  kind: "message" | "run" | "yours" | "ceo" | "rule" | "proof";
  who_id: string | null;
  who: string;
  text: string;
  authority: string | null;
  run_id: string | null;
}

export interface RecordView {
  since: string;
  kinds: RecordLine["kind"][];
  people: { id: string; name: string }[];
  lines: RecordLine[];
  more: number;
}

/** An active seat with no run in a week — the same definition the health
    card's "dormant-seats" finding reads. `dormant_days` is null for a seat
    that never ran at all. */
export interface Dormancy {
  dormant: boolean;
  dormant_days: number | null;
}

/** What each seat actually did in a window — the work half of the roster.

    The money half already existed as `SpendReport`, and it is what the
    chairman's Runs tab draws. This is the half a CEO was missing entirely:
    asked who had spent the day's runs it estimated, and was wrong by half. */
export interface ActivityView {
  window: string;
  since: string;
  until: string;
  seats: ActivitySeat[];
  totals: Omit<ActivitySeat, keyof SeatIdentity | "last_run_at">;
}

interface SeatIdentity {
  agent_id: string | null;
  name: string;
  kind: string;
  status: string | null;
  team_id: string | null;
  team: string | null;
  role_slug: string | null;
}

export interface ActivitySeat extends SeatIdentity {
  runs: number;
  /** The subset that spent the daily ration — what the run cap counts. Differs
      from `runs` by the platform's own checks and the chat lane. */
  runs_metered: number;
  runs_by_kind: Record<string, number>;
  runs_by_outcome: Record<string, number>;
  /** Why the platform spent each run, in the trigger's own words. A run woken
      by three notices and a commitment counts under both. */
  woke_for: Record<string, number>;
  tokens_in: number;
  tokens_out: number;
  cache_creation: number;
  cache_read: number;
  usd: number;
  refusals: number;
  tasks_claimed: number;
  tasks_completed: number;
  tasks_killed: number;
  holding: number;
  last_run_at: string | null;
}

/** One team pinned to (any version of) a role — the edit's blast radius. */
export interface RoleUsage {
  project_name: string;
  team_name: string;
  pinned_version: number;
  /** Whether adopting the newest version would change what the team runs. */
  behind?: boolean;
}

export interface RoleSummary {
  id: string;
  slug: string;
  name: string;
  is_ceo_role: boolean;
  /** One of six disciplines, or null for a role written before the taxonomy —
      which the pickers file under "Uncategorised" rather than hiding. */
  category: string | null;
  /** Which worlds it knows. A filter in the hiring desk, never a folder. */
  domains: string[];
  latest_version: number;
  model: string | null;
  effort: string | null;
  description: string;
  tools: string[];
  secret_scopes: string[];
  usage: RoleUsage[];
}

/** One team inside a crew — the same shape TeamSpec takes at creation, so
    applying a crew is a copy rather than a translation. */
export interface CrewTeam {
  name: string;
  role_slug: string;
  /** Resolved against this install's library; null when the role is missing. */
  role_name: string | null;
  employees: string[];
  lead?: string | null;
  schedules?: Record<string, string>;
}

/** A named job with a team already on it. Read once, at hiring time, and
    copied into the project's own teams — nothing points back at it after. */
export interface CrewSummary {
  slug: string;
  name: string;
  outcome: string;
  ceo_role_slug: string;
  domains: string[];
  source: string | null;
  teams: CrewTeam[];
  /** Roles this crew hires that the library does not have. Kept visible by
      name rather than dropping the crew, the same courtesy a setup file gets. */
  missing_role_slugs: string[];
}

/** A role definition as it travels inside a setup file — the POST /admin/roles body. */
export interface BundleRole {
  slug: string;
  name: string;
  is_ceo_role: boolean;
  category?: string | null;
  domains?: string[];
  description: string;
  system_prompt: string;
  model: string;
  effort: string;
  /** What drives the model; absent is the provider's default. */
  harness?: string | null;
  tool_permissions: Record<string, unknown>;
  secret_scopes: string[];
}

/** A project setup file (GET /admin/projects/{id}/export). The `project`
    section is a ready create-project body minus slug collisions. By default
    only credential *names* travel; exported with `include_values=true` — the
    Settings download — every secret's `value` rides along and the file is a
    complete backup. */
export interface ProjectBundle {
  yaaf_bundle: number;
  kind: string;
  source_slug: string;
  exported_at: string;
  /** True when credential values are inside (a full backup). */
  values_included?: boolean;
  project: {
    slug: string;
    name: string;
    goal: string;
    billing_mode: string;
    /** Absent from setup files exported before project shapes existed. */
    mode?: string;
    /** A factory plugin's kind, its mode and its New Project answers. */
    kind?: string | null;
    kind_mode?: string | null;
    kind_fields?: Record<string, unknown>;
    controlled_domains: string[];
    /** The repo evidence webhooks attest against. */
    github_repo?: string | null;
    /** Its work runs through email: created now, started once its mailbox is on. */
    needs_mail?: boolean;
    /** Access the chairman promised while founding (yaaf/server/credential_needs.py). */
    credentials_promised?: { service: string; label?: string; purpose: string; roles?: string[];
      fields?: Record<string, unknown>[]; check?: Record<string, unknown> | null }[];
    /** Explore's window, ISO-dated; may already be in the past. */
    deadline?: string | null;
    constitution: Record<string, unknown>;
    integrations: Record<string, unknown>;
    /** The managed LLM credential the project pays with, by id (a Founder draft
        carries one) and by name (an export carries the name as a hint; the value
        never travels). The form resolves either to a real credential on arrival. */
    billing_secret_id?: string | null;
    billing_secret_name?: string | null;
    /** What pays each other provider, by credential name: {deepseek: "DeepSeek key"}. */
    credential_names?: Record<string, string>;
    /** Where class seats moved while the billing provider failed, by name. */
    fallback_credential_name?: string | null;
    /** A Code Factory's coding key, by name. */
    coding_credential_name?: string | null;
    ceo_role_slug: string;
    ceo_name: string;
    ceo_daily_at?: string | null;
    ceo_model_override?: string | null;
    ceo_effort_override?: string | null;
    ceo_harness_override?: string | null;
    teams: {
      role_slug: string;
      name: string;
      /** Optional on the wire: TeamSpec defaults it to [], so a Founder draft
          or a hand-written file may leave it out. Read it with `?? []`. */
      employees?: string[];
      lead: string | null;
      /** "HH:MM" daily wakes, keyed by employee name. */
      schedules?: Record<string, string>;
      /** Per-agent model overrides, keyed by employee name. */
      model_overrides?: Record<string, string>;
      /** Per-agent reasoning-effort overrides, keyed by employee name. */
      effort_overrides?: Record<string, string>;
      /** Per-agent harness overrides, keyed by employee name. */
      harness_overrides?: Record<string, string>;
    }[];
    solo: boolean;
  };
  roles: BundleRole[];
  secrets: {
    name: string;
    role_scopes: string[];
    kind: string;
    /** True => the credential is a FILE, so the import form must offer a
        picker rather than a box to type in. The file's own name does not
        travel — a key file is usually named after the account it opens. */
    file?: boolean;
    /** Present only in full backups (include_values=true), with the value —
        without it a file credential would restore as a string of base64. */
    filename?: string | null;
    visibility?: "secret" | "plain";
    /** Present only in full backups (include_values=true). */
    value?: string;
  }[];
}

/** POST /admin/projects/{id}/clone — a running twin on this install. Unlike a
    setup file it carries credential values, so `copied` reports what came
    across and how the twin's own data sources answered. */
export interface CloneResult {
  id: string;
  slug: string;
  name: string;
  status: string;
  /** The twin's shape. Frozen at creation like any project's, so it is worth
      reading back rather than assuming. */
  mode: string;
  copied: {
    secrets: number;
    data_sources: { name: string; check: { ok: boolean; detail: string } }[];
    slack_rooms_dropped: boolean;
    /** The source's Explore window had already passed, so the twin starts
        without one rather than being closed at birth. */
    deadline_dropped: boolean;
    /** The source paid with a credential that has since been hidden, so the
        twin starts unassigned — the name is here to say which one it was. */
    billing_credential_hidden: string | null;
  };
}

// ── the plan: scope, sequence and the promise ───────────────────────────

export interface PlanTask {
  id: string;
  title: string;
  status: string;
  holder: string | null;
  failed_checks: number;
}

/** The owner's copy of a requirement, written by the CEO "for the person who
    hired you". The statement is the checker's sentence; this is his. */
export interface RequirementMeta {
  title?: string;
  description?: string;
  cadence?: string | null;
  due?: string | null;
  lands?: string;
}

/** What the owner calls a requirement: the title the CEO wrote for him, when
    it wrote one. The statement is the checker's sentence — it stays on screen
    as what has to be true, it just stopped being the only name the work had. */
export function requirementName(r: { statement: string; meta?: RequirementMeta | null }): string {
  return r.meta?.title?.trim() || r.statement;
}

export interface PlanRequirement {
  id: string;
  key: string;
  statement: string;
  meta: RequirementMeta | null;
  status: string;
  stage: number;
  test_kind: string | null;
  acceptance_test: {
    type?: string; command?: string; target?: string;
    direction?: string; target_value?: number;
  };
  /** Present only for a `metric` requirement: what the platform has actually
      read, and which way it is going. Null for every other kind. */
  measurement: {
    value: number | null; target: number; direction: string | null;
    trend: number[]; verdict: string; measured_at: string | null;
    error: string | null;
  } | null;
  est_runs: number | null;
  spent: { runs: number; usd: number };
  failure_load: number;
  depends_on: string[];
  tasks: PlanTask[];
  met_at: string | null;
  cut_reason: string | null;
  check_output: string | null;
  chairman_verdict: string | null;
}

export interface PlanCommitment {
  id: string;
  status: string;
  deliver_by: string;
  projected_done_at: string | null;
  projection_basis: string | null;
  accepted_at: string | null;
  constitution_version: number | null;
  scope_snapshot: string[];
  status_reason: string | null;
  note: string | null;
  met_at: string | null;
}

export interface PlanBurnup {
  scope_total: number;
  /** How many of `scope_total` are true right now. Counted server-side from
      the same set the line is drawn from, because deriving it here as
      `scope_total - velocity.remaining` subtracted two sets that exclude
      different things. */
  settled: number;
  met_points: { at: string; count: number }[];
}

export interface PlanView {
  /** Narrowed from `string` so a mis-typed mode in a gate is a build error
      rather than a chart that silently never draws. */
  mode: "explore" | "deliver" | "operate" | "code_factory";
  /** What the plan gates on; see Dashboard.shape. Absent when planless. */
  shape?: "explore" | "deliver" | "operate";
  planless: boolean;
  commitment?: PlanCommitment | null;
  burnup?: PlanBurnup | null;
  plan?: {
    status: string | null;
    holds: boolean;
    outstanding: string[];
    arithmetic: {
      requirements: number;
      estimated_runs: number;
      multiplier: number;
      adjusted_runs: number;
      days_at_the_daily_cap: number | null;
      affordable: boolean;
      budget: { known: boolean; runs?: number; usd_remaining?: number;
        usd_per_run?: number; why?: string };
    };
    planning_spend: { runs: number; usd: number } | null;
  };
  open_stage?: number;
  critical_path?: { keys: string[]; adjusted_runs: number; multiplier?: number };
  velocity?: {
    met_3w: number;
    per_week_3w: number;
    met_12w: number;
    per_week_12w: number;
    remaining: number;
    weeks_left_at_pace: number | null;
    /** False when too little has settled, or too recently, for `per_week_3w`
        to be a measurement. A screen that prints the rate anyway says "0 a
        week" about a project two days old. */
    pace_known: boolean;
    measured_over_days: number;
    runs_3w: { total: number; dead: number; failure_share: number;
      attributed_share: number; usd: number;
      work: number; inbox: number; noop: number;
      inbox_share: number; noop_share: number };
    worst_failure: { key: string; failure_load: number; statement: string } | null;
  };
  /** What an Operate project has instead of a burndown: a burndown of work
      that recurs is a flat line, and the shape that carries the information is
      which obligation slipped, and in which turn. */
  standing?: {
    key: string;
    statement: string;
    met: number;
    judged: number;
    status_now: string;
  }[];
  requirements?: PlanRequirement[];
}

// ── the standing review ──────────────────────────────────────────

export interface ReviewNumbers {
  as_of: string;
  goal: string;
  velocity: {
    per_week_3w: number; per_week_12w: number; remaining: number;
    weeks_left_at_pace: number | null;
    /** Optional: review numbers are a JSON snapshot written at review time, so
        meetings held before this field existed do not carry it. Absent means
        "this snapshot cannot say", not "there was no pace". */
    pace_known?: boolean;
    runs_3w: { total: number; dead: number; failure_share: number };
    worst_failure: { key: string; failure_load: number } | null;
  };
  commitment: {
    status: string; deliver_by: string;
    projected_done_at: string | null; basis: string | null;
  } | null;
  /** `tokens_mtd` is absent on snapshots frozen before it was recorded. */
  budget: { unit: string; spent_mtd: number; cap: number; tokens_mtd?: number };
  scope: { open: number; proposed: number; met: number; cut: number;
    met_since_last_review: number };
  hypotheses: { statement: string; kill_date: string; status: string }[];
  audit_coverage: { considered: number; sampled: number; failed: number;
    expired_unreviewed: number };
  prior?: {
    number: number;
    decisions: Decision[];
    bought: { met_since: number; pace_then: number | null; pace_now: number };
    /** What the CEO said it would do last meeting, each item marked from the
        record at open. Absent on snapshots older than the report. */
    plan?: PlanMark[];
  };
}

export interface PlanMark {
  item: number; what: string; serves: string; by: string | null;
  kind: "requirement" | "cycle" | "bet" | "unknown";
  mark: string; says: string;
}

export interface Decision {
  kind: string; reason: string; detail: string; at: string;
  /** What the pull changed on the record — the projected finish, open scope,
      the cap — read before and after. Absent on decisions older than this. */
  effect?: string | null;
}

/** "Say something back" on a meeting: one boardroom thread per meeting. */
export interface ReviewThread {
  id: string;
  ceo_replies: number;
  unanswered: boolean;
  messages: { id: string; from: "you" | "ceo"; body: string; at: string }[];
}



/** One standing obligation on a closed cycle's scorecard. A daily one is
    judged at each deadline and carries the days. */
export interface CycleObligation {
  key: string;
  name: string;
  title: string | null;
  verdict: "honoured" | "missed" | "unchecked" | "not_due";
  due_daily_at?: string;
  days_due?: number;
  days_met?: number;
  days_missed?: number;
  days_unchecked?: number;
  missed_days?: string[];
}

/** What was done in the meeting's window, from the record — composed by the
    janitor at open and frozen beside the numbers. Null on meetings opened
    before it existed. */
export interface ReviewRecord {
  since: string;
  until: string;
  requirements_met: { key: string; statement: string; title?: string;
    how: "verified" | "judged" }[];
  standing_honoured: { key: string; statement: string; title?: string }[];
  requirements_cut: { key: string; statement: string; title?: string;
    reason: string | null }[];
  deliverables: { name: string; version: number; requirements: string[] }[];
  spot_checks: { considered: number; drawn: number; passed: number; failed: number;
    expired: number };
  tasks_closed: number;
  runs: { total: number; dead: number; usd: number };
  /** Tokens booked in the window. Absent on meetings opened before it was kept. */
  tokens?: number;
  cycle: { ordinal: number; status: string; goal: string | null; accepted?: number;
    met?: number; carried?: number; met_keys?: string[]; carried_keys?: string[];
    missed_keys?: string[]; cut_keys?: string[];
    /** Absent on cycles closed before the scorecard named its rows. */
    standing?: CycleObligation[] } | null;
  bets: Record<"alive" | "added" | "killed" | "expired",
    { id: string; statement: string; kill_date: string; status: string }[]>;
  evidence: { verified: number; failed: number; pending: number };
  /** How the team wrote in the window, by who each file was for. Absent on
      meetings opened before it was recorded. */
  writing?: {
    for_team: { files: number; median_words: number };
    for_people: { files: number; median_words: number; opened: number; not_opened: string[] };
    long_writers: { agent: string; files: number; median_words: number;
      team_median_words: number; opened_by_a_person: number }[];
    note: string;
  };
}

/** The CEO's status report, structured. Null on a meeting filed the old way
    (free-text narrative), which the screen renders the old way. */
export interface ReviewReport {
  done: string;
  /** One line per item of last meeting's plan, by index into `prior.plan`. */
  last_plan?: { item: number; outcome: "done" | "partly" | "not_done" | "dropped";
    note: string | null }[];
  variance: { what: string; largest_cause: string };
  next: { what: string; serves: string; by: string | null }[];
  goal_effect: string;
  ask: { kind: "proceed" | "change"; levers: { kind: string; detail: string }[];
    why: string | null };
}

export type BoardTone = "ok" | "warn" | "bad" | "neutral";

/** The board report's platform half (`review_record.board`): a status, plan
    against actual, and what did not go to plan — composed at zero tokens
    from the same frozen facts as the headline. */
export interface ReviewBoard {
  status: { tone: "ok" | "warn" | "bad"; label: string; why: string[] };
  scorecard: { what: string; plan: string; actual: string; tone: BoardTone;
    note: string | null; detail?: string | null; keys?: string[] }[];
  misses: { what: string; why: string | null; keys: string[] }[];
  highlights: { published: number;
    top: { name: string; file: string; version: number | null }[] };
}

export interface ReviewRow {
  id: string;
  number: number;
  status: string;
  scheduled_for: string;
  opened_at: string;
  numbers: ReviewNumbers;
  record: ReviewRecord | null;
  report: ReviewReport | null;
  thread: ReviewThread | null;
  /** One sentence in words from the frozen facts; composed server-side so the
      screen, the reader tool and the opening mail say the same thing. */
  headline: string;
  board: ReviewBoard;
  narrative: string | null;
  recommended: string | null;
  narrative_filed_at: string | null;
  decisions: Decision[];
  closed_at: string | null;
}

export interface ReviewsView { open: ReviewRow | null; history: ReviewRow[] }

/** The install's own web search (Settings → Web search): the backend a seat
    searches with when neither its harness nor its provider can. */
export interface SearchBackend { name: string; label: string; base_url: string | null;
  suggested_usd: number; key: boolean; console_url: string | null }
export interface SearchSettings {
  configured: { backend: string; label: string; base_url: string; price_usd: number; has_key: boolean } | null;
  /** Its last test, forgotten whenever it is changed. */
  last_test?: { ok: boolean; at: string; detail: string } | null;
  backends: SearchBackend[];
}


// ── factory plugins (docs/plans/factory-plugins.md) ──────────────────────────

export interface KindFieldSpec {
  key: string;
  type: "string" | "text" | "integer" | "number" | "boolean" | "enum";
  label: string;
  help: string;
  required: boolean;
  choices: string[];
  default: unknown;
}

/** One entry of GET /admin/kinds: a built-in mode, or an offered plugin kind. */
export interface ProjectKind {
  kind: string;
  label: string;
  built_in: boolean;
  plugin?: string;
  version?: string;
  status?: string;
  description?: string;
  lead?: string | null;
  crews?: string[];
  modes?: { key: string; shape: "ships_once" | "runs_on_cycles"; open: boolean; label: string }[];
  fields?: KindFieldSpec[];
}

export interface KindViewSection { id: string; component: string; title: string; help?: string }

export interface KindView {
  kind: string;
  mode: string | null;
  label: string;
  plugin: string;
  version: string;
  status: string;
  doc: { version: number; sections: KindViewSection[] } | null;
  data: Record<string, any> | null;
  error: string | null;
}

export interface PluginResult { id: string; status: "pass" | "fail" | "pending" | "n/a"; text: string; why: string[] }

export interface PluginVersionRow {
  id: string;
  plugin: string;
  version: string;
  source: "github" | "local";
  status: "installing" | "pending" | "ready" | "failed" | "disabled";
  selectable: boolean;
  api_version: string;
  installed_at: string;
  kind: string | null;
  name: string | null;
  counts: Partial<Record<PluginResult["status"], number>>;
  report?: { results: PluginResult[]; interrupted?: string };
  /** The branch or tag it was installed from, and the version its manifest
      declares: what a person recognises. `version` is the commit, the id. */
  ref?: string | null;
  release?: string | null;
  /** Only in the plugin list: whether new projects get this version, and how
      many projects run on it. */
  for_new_projects?: boolean;
  projects?: number;
}

/** GET /admin/projects/{id}/plugin: the version a project runs on, and the
    versions it could move to. */
export interface ProjectPlugin {
  current: PluginVersionRow;
  available: PluginVersionRow[];
}

export interface PluginRow {
  id: string;
  name: string;
  kind_key: string;
  enabled: boolean;
  repo_url: string | null;
  versions: PluginVersionRow[];
}
