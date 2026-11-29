# Shared by deploy/deploy_single_server.sh, deploy/update_single_server.sh and
# deploy/kill_single_server.sh. Sourced, never run on its own.
#
# shellcheck shell=bash

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
ok()   { printf '    \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '    \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '\n\033[31mFAILED:\033[0m %s\n\n' "$*" >&2; exit 1; }

# Ctrl-C has to work. It did not, and the reason was two-fold: bash defers a
# trap until the foreground command returns, and `timeout` without --foreground
# puts its child in a separate process group where the terminal's SIGINT never
# reaches it. Between them the script would sit through a docker command that
# could not hear you, and closing the window was the only way out. Every long
# docker call below now runs with --foreground; this gives the interrupt
# somewhere to land.
#
# Re-running after an interrupt is safe: every step in these scripts is
# idempotent, which is the property that makes stopping cheap.
on_interrupt() {
  printf '\n'
  warn "interrupted — stopping here. Re-running is safe; every step is idempotent."
  exit 130
}
trap on_interrupt INT TERM

# The checkout root, judged by the things these scripts actually need. Being
# in the wrong directory otherwise fails much later, halfway through a build.
require_repo_root() {
  local marker
  for marker in pyproject.toml deploy/docker-compose.yml deploy/Dockerfile \
                deploy/sandbox/Dockerfile roles migrations; do
    [ -e "$marker" ] \
      || die "no ./$marker here — this script must live in deploy/ of a yaaf checkout (looked in $PWD)"
  done
  REPO="$PWD"
}

# Bounded where the system can bound it: GNU timeout on Linux, or Homebrew
# coreutils' gtimeout on macOS, which ships neither. Without either the command
# runs unbounded, which is how these scripts behaved before the bound existed.
# --foreground so Ctrl-C reaches the docker client (see on_interrupt).
with_timeout() {
  local seconds="$1"; shift
  if command -v timeout >/dev/null 2>&1; then
    timeout --foreground "$seconds" "$@"
  elif command -v gtimeout >/dev/null 2>&1; then
    gtimeout --foreground "$seconds" "$@"
  else
    "$@"
  fi
}

# Prefer unprivileged docker, fall back to sudo rather than dying: a box where
# the usermod has not taken effect yet is the common case, not an error.
resolve_docker() {
  command -v docker >/dev/null 2>&1 || die "docker is not installed. Install it with:
    curl -fsSL https://get.docker.com | sh
    sudo usermod -aG docker \"\$USER\"   # then log out and back in"

  if docker info >/dev/null 2>&1; then
    DOCKER="docker"
  elif sudo -n docker info >/dev/null 2>&1 || sudo docker info >/dev/null 2>&1; then
    DOCKER="sudo docker"
    warn "using 'sudo docker' — add yourself to the docker group to drop the sudo:"
    warn "  sudo usermod -aG docker \"\$USER\"   (then log out and back in)"
  else
    die "the docker daemon is not reachable. Is it running? Try: sudo systemctl start docker"
  fi

  $DOCKER compose version >/dev/null 2>&1 \
    || die "the docker compose plugin is missing. On Debian/Ubuntu:
    sudo apt-get install -y docker-compose-plugin"
}

# Every compose call runs from deploy/, so the project name and the .env file
# resolve the same way no matter where the caller stood.
compose() { ( cd "$REPO/deploy" && $DOCKER compose "$@" ); }

load_env() {
  [ -f "$REPO/deploy/.env" ] || die "no deploy/.env — run deploy/deploy_single_server.sh first"
  set -a; . "$REPO/deploy/.env"; set +a
  warn_retired_token
}

# The admin token was retired: people sign in with an account.
# A line left in deploy/.env is harmless, but somebody will be reading it as
# their password, so say so rather than letting it look current.
warn_retired_token() {
  if [ -n "${YAAF_ADMIN_TOKEN:-}" ]; then
    warn "deploy/.env still sets YAAF_ADMIN_TOKEN, which nothing reads any more —"
    warn "sign in with your email and password instead. The line is safe to delete."
  fi
}

# A box with no admin gets one: the account with this email is promoted (or
# created) and a one-time setup link is printed. Sets BOOTSTRAP_OUT so the
# closing "how to sign in" can repeat the link where it will be read.
BOOTSTRAP_OUT=""
ensure_admin() {
  local email="$1" base_url="$2"
  if compose exec -T api yaaf users has-admin >/dev/null 2>&1; then
    ok "the box has an admin"
    return 0
  fi
  if [ -z "$email" ]; then
    warn "this box has no admin yet, so nobody can sign in. Make one with:"
    warn "  $0 --admin-email you@example.com"
    return 1
  fi
  BOOTSTRAP_OUT=$(compose exec -T api yaaf users bootstrap --email "$email" \
                    --base-url "$base_url") \
    || die "could not make $email this box's admin: $BOOTSTRAP_OUT"
  ok "$email is this box's admin"
}

# A personal token for the library sync, living ten minutes, minted from inside
# the container — where a shell already is root on the box — rather than kept
# anywhere. It replaces the static admin token this script used to read.
YAAF_DEPLOY_TOKEN=""
deploy_token() {
  YAAF_DEPLOY_TOKEN=$(compose exec -T api yaaf users token --first-admin \
                        --name deploy --minutes 10 | tr -d '\r\n') || return 1
  [ -n "$YAAF_DEPLOY_TOKEN" ]
}

# Sandboxes are sibling containers the runner launches directly, not compose
# services — `compose down` does not touch them. Agent runs get Docker-random
# names, so the entrypoint command is the only reliable handle; chat containers
# also carry yaaf.chat.project but are matched the same way for consistency.
# Old ones reference untagged image IDs after a rebuild, which is why matching
# on the image tag misses almost all of them.
#
# The sweep is BOX-WIDE, so it needs a stack boundary or a teardown here kills
# the containers of any other stack on the box — the live one, mid-run. A
# container is ours when its yaaf.stack label matches; unlabelled containers
# predate the label and belong to the default stack, which is the only one that
# existed when they were started.
yaaf_sandbox_ids() {
  load_stack_env
  $DOCKER ps -a --no-trunc --format '{{.ID}}	{{.Command}}	{{.Label "yaaf.stack"}}' \
    | grep -E 'sandbox_entry\.py|chat_entry\.py' \
    | awk -F'\t' -v stack="$YAAF_STACK" \
        '$3 == stack || ($3 == "" && stack == "deploy") { print $1 }' || true
}

load_stack_env() {
  if [ -f "$REPO/deploy/.env" ]; then set -a; . "$REPO/deploy/.env"; set +a; fi
  YAAF_STACK="${YAAF_STACK:-deploy}"
  YAAF_STATE_ROOT="${YAAF_STATE_ROOT:-/var/lib/yaaf}"
  export YAAF_STACK YAAF_STATE_ROOT
}


# The Charter opened the sandbox network: the per-role
# egress proxy is gone. A box that deployed before that has a network created
# with internal:true — with the proxy removed, containers on it would have NO
# route out at all, and compose refuses to alter a network's internal flag in
# place. Recreate it once, before compose up. Sandbox containers are ephemeral
# by design, so disconnecting stragglers loses nothing a retry won't redo.
migrate_sandbox_network() {
  load_stack_env
  local net="${YAAF_SANDBOX_NETWORK:-yaaf_sandbox}"
  local internal
  internal="$($DOCKER network inspect "$net" --format '{{.Internal}}' 2>/dev/null || true)"
  [ "$internal" = "true" ] || return 0
  say "Sandbox network '$net' is internal-only from a pre-Charter deploy; recreating it open"
  for cid in $($DOCKER network inspect "$net" --format '{{range $id, $_ := .Containers}}{{$id}} {{end}}' 2>/dev/null); do
    $DOCKER network disconnect -f "$net" "$cid" 2>/dev/null || true
  done
  $DOCKER network rm "$net" >/dev/null 2>&1 \
    || die "could not remove the old internal network '$net' — remove it by hand and re-run"
  ok "old internal network removed; compose recreates it open"
}

wait_for_api() {
  local port="$1" deadline=$((SECONDS + 180))
  until curl -fsS "http://127.0.0.1:${port}/healthz" >/dev/null 2>&1; do
    [ $SECONDS -lt $deadline ] || die "the API never became healthy. Look at:
    cd deploy && $DOCKER compose logs api --tail=50"
    sleep 2
  done
}

# /healthz only proves the process is alive and auth never touches the
# database, so a box with no schema looks healthy right up until the first real
# request dies on `relation "projects" does not exist`. Ask explicitly.
#
# Still wrapped in a timeout: migrations now serialize on an advisory lock
# (migrations/env.py) rather than racing, but a concurrent migrator still holds
# alembic_version while it works, so "no answer yet" remains a legitimate
# answer on a first boot. Treat it as "not at head" and let the caller retry.
#
# timeout runs the docker client directly rather than through `sh -c`: with an
# intervening shell, SIGTERM kills the shell and leaves the docker child
# running with the pipe still open, which is a hang dressed up as a timeout.
schema_at_head() {
  local out
  out="$(cd "$REPO/deploy" && COMPOSE_IGNORE_ORPHANS=1 \
         with_timeout "${1:-60}" $DOCKER compose exec -T api \
         alembic current 2>/dev/null)" || return 1
  printf '%s' "$out" | grep -q '(head)'
}

# The fallback for when the entrypoint's own upgrade did not get there. It used
# to run unbounded and with its output swallowed, so a migration that blocked
# left the deploy sitting on its last green line with nothing to read and
# nothing to interrupt. This is the one step whose failure you most need to
# see, so it is bounded and it prints.
apply_migrations() {
  ( cd "$REPO/deploy" && COMPOSE_IGNORE_ORPHANS=1 \
    with_timeout "${1:-300}" $DOCKER compose exec -T api \
    alembic upgrade head )
}

# Poll rather than ask once: on a first boot the answer is legitimately "wait",
# and the useful distinction is between "still migrating" and "never will".
wait_for_schema() {
  local deadline=$((SECONDS + ${1:-300}))
  while [ $SECONDS -lt $deadline ]; do
    schema_at_head 30 && return 0
    warn "schema not readable yet (migrations may still be running) — retrying"
  done
  return 1
}

# The role library, brought level with the checkout.
#
# Loading a role that already exists is not free: every POST to /admin/roles
# stamps a NEW VERSION of it, so re-seeding the whole directory churns versions
# and drags a role a chairman edited in the dashboard back to the file's
# wording. The old guard against that was "seed only when the library is
# empty", which is safe and also wrong the moment the repository grows a role:
# an install deployed before the markets roles landed never got them, and the
# only symptom was an example whose teams arrived at New Project with no role
# selected. So: compare by slug and load only what this install has never seen.
#
# Reads the library over HTTP rather than `compose exec api yaaf seed-roles`,
# because roles/ is deliberately not baked into the image — inside the
# container that glob matches nothing and exits 0.
sync_role_library() {
  local port="$1" library slug refile class said seeded=0 present=0 refiled=0 adopted=0 kept=0 added=""
  library=$(curl -fsS -H "Authorization: Bearer ${YAAF_DEPLOY_TOKEN}" \
    "http://127.0.0.1:${port}/admin/roles") \
    || return 1
  compgen -G "$REPO/roles/*.json" >/dev/null || { warn "no roles/*.json in the checkout"; return 0; }
  for f in "$REPO"/roles/*.json; do
    # The slug is the file's own first field; a prompt further down may well
    # contain the word, so stop at the first match.
    slug=$(sed -n 's/.*"slug"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$f" | head -1)
    [ -n "$slug" ] || die "${f##*/} has no \"slug\" — it is not a role definition"
    if printf '%s' "$library" | grep -q "\"slug\":[[:space:]]*\"${slug}\"" ; then
      present=$((present + 1))
      # Present means its prompt is left alone. But category and domains live
      # on the role, not the version, so an install seeded before the taxonomy
      # landed carries all thirty roles filed under nothing — and the hiring
      # desk would show every one of them as Uncategorised forever. Refile it
      # in place: no new version, so no team goes behind its role.
      refile=$(sed -n 's/.*"category"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$f" | head -1)
      if [ -n "$refile" ]; then
        curl -fsS -X PATCH "http://127.0.0.1:${port}/admin/roles/${slug}" \
          -H "Authorization: Bearer ${YAAF_DEPLOY_TOKEN}" \
          -H "Content-Type: application/json" \
          --data "$(python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
print(json.dumps({"name": d["name"], "category": d.get("category"),
                  "domains": d.get("domains", [])}))' "$f")" >/dev/null \
          && refiled=$((refiled + 1)) || true
      fi
      # The library moved from Claude models to model classes. A role this
      # install already has follows, as a new version, only where it still
      # names the model its class means on Anthropic — one somebody moved by
      # hand is theirs (409). Teams stay pinned; on Anthropic nothing changes.
      class=$(sed -n 's/.*"model"[[:space:]]*:[[:space:]]*"\(@[a-z]*\)".*/\1/p' "$f" | head -1)
      if [ -n "$class" ]; then
        said=$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
          "http://127.0.0.1:${port}/admin/roles/${slug}/adopt-class" \
          -H "Authorization: Bearer ${YAAF_DEPLOY_TOKEN}" \
          -H "Content-Type: application/json" \
          --data "{\"model\": \"${class}\"}") || said=000
        case "$said" in
          200) adopted=$((adopted + 1)) ;;
          409) kept=$((kept + 1)) ;;
          *) warn "could not move role ${slug} onto ${class} (HTTP ${said})" ;;
        esac
      fi
      continue
    fi
    curl -fsS -X POST "http://127.0.0.1:${port}/admin/roles" \
      -H "Authorization: Bearer ${YAAF_DEPLOY_TOKEN}" \
      -H "Content-Type: application/json" \
      --data-binary @"$f" >/dev/null || die "failed to seed ${f##*/}"
    seeded=$((seeded + 1))
    added="${added:+$added, }$slug"
  done
  if [ "$refiled" -gt 0 ]; then
    ok "$refiled role(s) refiled into the hiring categories (no new versions)"
  fi
  if [ "$adopted" -gt 0 ] || [ "$kept" -gt 0 ]; then
    ok "roles on model classes: $adopted checked or moved; $kept left on a model set by hand"
  fi
  if [ "$seeded" -eq 0 ]; then
    ok "$present role(s) already loaded, none missing — nothing re-seeded"
  elif [ "$present" -eq 0 ]; then
    ok "seeded $seeded role(s) — the whole library"
  else
    # Naming them matters here: this is the line that tells a chairman which
    # roles their install was missing, and why an example would not fill in.
    ok "$present already loaded; seeded $seeded new role(s): $added"
  fi
}

# Crews, on the same contract as roles: load what this install has never seen,
# leave anything already there alone. A crew is reference data — one is read at
# hiring time and copied into the project's own teams — so re-seeding can never
# reach a project that already started, and an edited crew stays edited.
sync_crew_library() {
  local port="$1" library slug seeded=0 present=0
  library=$(curl -fsS -H "Authorization: Bearer ${YAAF_DEPLOY_TOKEN}" \
    "http://127.0.0.1:${port}/admin/crews") \
    || return 1
  compgen -G "$REPO/crews/*.json" >/dev/null || { warn "no crews/*.json in the checkout"; return 0; }
  for f in "$REPO"/crews/*.json; do
    slug=$(sed -n 's/.*"slug"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$f" | head -1)
    [ -n "$slug" ] || die "${f##*/} has no \"slug\" — it is not a crew definition"
    if printf '%s' "$library" | grep -q "\"slug\":[[:space:]]*\"${slug}\"" ; then
      present=$((present + 1))
      continue
    fi
    curl -fsS -X POST "http://127.0.0.1:${port}/admin/crews" \
      -H "Authorization: Bearer ${YAAF_DEPLOY_TOKEN}" \
      -H "Content-Type: application/json" \
      --data-binary @"$f" >/dev/null || die "failed to seed ${f##*/}"
    seeded=$((seeded + 1))
  done
  if [ "$seeded" -eq 0 ]; then
    ok "$present crew(s) already loaded, none missing"
  else
    ok "seeded $seeded crew(s) — the starting points on the hiring desk"
  fi
}

# The address(es) the dashboard is published on, one per line, read back from
# the generated override so a bare re-run of deploy keeps the binding you last
# asked for instead of quietly reverting to loopback.
current_binds() {
  if [ -f "$REPO/deploy/docker-compose.override.yml" ]; then
    sed -n 's/.*"\([0-9.]*\):[0-9]\{1,\}:8080".*/\1/p' "$REPO/deploy/docker-compose.override.yml"
  fi
}

# The port the dashboard is published on, read back from the generated
# override so update/kill agree with whatever deploy chose.
current_port() {
  if [ -f "$REPO/deploy/docker-compose.override.yml" ]; then
    sed -n 's/.*"[0-9.]*:\([0-9]\+\):8080".*/\1/p' "$REPO/deploy/docker-compose.override.yml" | head -1
  fi
}

# A gzipped pg_dump of the stack's database into $1. A dump that failed halfway
# still leaves a valid-looking .gz, so it is judged by size as well as by exit
# status. Returns non-zero, with the half-written file removed, on failure.
dump_database() {
  local out="$1" size
  mkdir -p "$(dirname "$out")"
  if compose exec -T db pg_dump -U yaaf yaaf 2>/dev/null | gzip > "$out"; then
    size=$(wc -c < "$out")
    if [ "$size" -gt 1000 ]; then
      ok "$out ($(( size / 1024 )) KB)"
      return 0
    fi
    warn "the dump is only ${size} bytes. Check: compose logs db"
  fi
  rm -f "$out"
  return 1
}

# ── runs in flight ────────────────────────────────────────────────────────────
# A restart reaps every agent run that is mid-flight, and its work is done
# again from the start. Resident chat sessions are not counted: they are
# adopted across a restart, not cut.
runs_in_flight() {
  compose exec -T db psql -U yaaf -d yaaf -At -c \
    "select count(*) from runs where status='running' and kind<>'chat_session'" \
    2>/dev/null | tr -d '[:space:]'
}

# Wait until no agent run is in flight. Called after the images are ready, so
# the restart follows the last check by seconds rather than by a build.
# $1: seconds to wait at most (0 = no limit). Returns 1 if runs are still in
# flight when that runs out; 0 once idle, or when there is no database to ask.
wait_for_idle() {
  local max="${1:-1800}" deadline n last=""
  deadline=$((SECONDS + max))
  while :; do
    n="$(runs_in_flight)"
    case "$n" in
      ""|*[!0-9]*) warn "could not count runs in flight (is the db up?) — not waiting"; return 0 ;;
      0) return 0 ;;
    esac
    if [ "$max" -gt 0 ] && [ $SECONDS -ge $deadline ]; then return 1; fi
    [ "$n" != "$last" ] && warn "$n agent run(s) in flight — waiting for them to finish"
    last="$n"
    sleep 5
  done
}

# ── images ────────────────────────────────────────────────────────────────────
# Two images: the app (api and runner) and the sandbox each agent run executes
# inside. CI publishes both for every commit on main, tagged sha-<commit>
# (.github/workflows/images.yml). This pulls the pair built from EXACTLY the
# commit checked out here, so the code that runs is the code you have; when
# there is no such pair (local edits, a branch, a commit CI has not finished,
# or --build) it builds both from source, as it always did.
YAAF_IMAGE_REGISTRY="${YAAF_IMAGE_REGISTRY:-ghcr.io/dominicplouffe}"

# The checkout's commit, if the tracked files are exactly that commit.
checkout_commit() {
  [ -d "$REPO/.git" ] || return 1
  [ -z "$(git -C "$REPO" status --porcelain --untracked-files=no)" ] || return 1
  git -C "$REPO" rev-parse HEAD
}

# Leaves the app image tagged yaaf-<stack>:local and the sandbox image tagged
# $YAAF_SANDBOX_IMAGE, ready for `compose up --no-build`. $1 = "build" forces a
# build from source.
prepare_images() {
  load_stack_env
  local app="yaaf-${YAAF_STACK}:local"
  local sandbox="${YAAF_SANDBOX_IMAGE:-yaaf-sandbox:latest}"
  local commit published_app published_sandbox
  if [ "${1:-}" != "build" ] && commit="$(checkout_commit)"; then
    published_app="${YAAF_IMAGE_REGISTRY}/yaaf:sha-${commit}"
    published_sandbox="${YAAF_IMAGE_REGISTRY}/yaaf-sandbox:sha-${commit}"
    if $DOCKER pull -q "$published_app" >/dev/null 2>&1 \
       && $DOCKER pull -q "$published_sandbox" >/dev/null 2>&1; then
      $DOCKER tag "$published_app" "$app"
      $DOCKER tag "$published_sandbox" "$sandbox"
      ok "pulled the published images for ${commit:0:12}"
      return 0
    fi
    warn "no published images for ${commit:0:12} yet — building from source (slower)"
  elif [ "${1:-}" = "build" ]; then
    ok "building from source (--build)"
  else
    warn "the checkout has local changes — building from source so they are included"
  fi
  $DOCKER build -f deploy/sandbox/Dockerfile -t "$sandbox" . >/dev/null \
    || die "sandbox image build failed"
  ok "$sandbox built"
  compose build api runner >/dev/null || die "app image build failed"
  ok "$app built"
}
