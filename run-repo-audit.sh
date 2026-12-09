#!/usr/bin/env bash
# run-repo-audit.sh
# SSOT entrypoint for controlled repository audit and remediation.
# Version: 2.1.0
#
# Safety invariants:
# - Refuses dirty tracked/untracked worktrees (only an untracked copy of this
#   exact wrapper may be ignored; tracked modifications are NEVER ignored).
# - Runs only from a feature branch; never from main/master/production/release.
# - Preserves source-branch commits; never resets, rebases, cleans, or stashes.
# - Creates a dedicated audit branch from a safe, verified source/base commit.
# - Agent may commit/push its feature branch and open/update a PR; never merge.
# - GPG signing is preflighted and newly created commits are verified.
# - Branch protection/API uncertainty is reported UNKNOWN, never treated as safe.
# - Logs live outside the repository by default and are created with mode 0600.

set -Eeuo pipefail
IFS=$'\n\t'
umask 077

readonly SCRIPT_VERSION="2.1.0"

# ----------------------------- Configuration -----------------------------
CLI_TOOL="${CLI_TOOL:-agy}"                         # agy | gemini
MODEL="${MODEL:-gemini-4-hydrogen-low}"
AGY_MODE="${AGY_MODE:-accept-edits}"
# Dangerous permission bypass is OFF by default and requires two explicit
# opt-ins. Prefer the CLI's normal approval/sandbox model.
AGY_DANGEROUS_SKIP_PERMISSIONS="${AGY_DANGEROUS_SKIP_PERMISSIONS:-false}"
CONFIRM_DANGEROUS_SKIP_PERMISSIONS="${CONFIRM_DANGEROUS_SKIP_PERMISSIONS:-}"
GEMINI_YOLO="${GEMINI_YOLO:-false}"

BASE_BRANCH="${BASE_BRANCH:-main}"
BRANCH_PREFIX="${BRANCH_PREFIX:-audit/remediation}"
BRANCH_NAME="${BRANCH_NAME:-}"
MAX_AGENT_MINUTES="${MAX_AGENT_MINUTES:-240}"
MAX_CI_MINUTES="${MAX_CI_MINUTES:-20}"
POLL_SECONDS="${POLL_SECONDS:-15}"
GH_REQUIRED="${GH_REQUIRED:-false}"
REQUIRE_GPG="${REQUIRE_GPG:-true}"
REQUIRE_GH_AUTH="${REQUIRE_GH_AUTH:-false}"
PUSH_EXPECTED="${PUSH_EXPECTED:-true}"

# ------------------------------- Utilities -------------------------------
RED=$'\033[0;31m'; GREEN=$'\033[0;32m'; YELLOW=$'\033[1;33m'
BLUE=$'\033[0;34m'; NC=$'\033[0m'

log()  { printf '%s[INFO]%s %s\n' "$BLUE" "$NC" "$*"; }
ok()   { printf '%s[ OK ]%s %s\n' "$GREEN" "$NC" "$*"; }
warn() { printf '%s[WARN]%s %s\n' "$YELLOW" "$NC" "$*" >&2; }
die()  { printf '%s[FAIL]%s %s\n' "$RED" "$NC" "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

on_error() {
  local rc=$?
  printf '\n[ERROR] line=%s exit=%s\n' "${BASH_LINENO[0]:-?}" "$rc" >&2
  [[ -n "${RUN_LOG:-}" ]] && printf '[ERROR] Run log: %s\n' "$RUN_LOG" >&2
  exit "$rc"
}
trap on_error ERR

is_inside_root() {
  local candidate="$1"
  [[ "$candidate" == "$ROOT" || "$candidate" == "$ROOT/"* ]]
}

# ----------------------------- Basic preflight ----------------------------
[[ "${BASH_VERSINFO[0]}" -ge 4 ]] || die "Bash 4+ is required."
for bin in git timeout date mktemp sed awk sha256sum tr; do
  have "$bin" || die "Required command missing: $bin"
done
case "$CLI_TOOL" in
  agy) have agy || die "agy CLI not found." ;;
  gemini) have gemini || die "gemini CLI not found." ;;
  *) die "Unsupported CLI_TOOL='$CLI_TOOL' (use agy or gemini)." ;;
esac
[[ "$MAX_AGENT_MINUTES" =~ ^[1-9][0-9]*$ ]] || die "MAX_AGENT_MINUTES must be a positive integer."
[[ "$MAX_CI_MINUTES" =~ ^[1-9][0-9]*$ ]] || die "MAX_CI_MINUTES must be a positive integer."
[[ "$POLL_SECONDS" =~ ^[1-9][0-9]*$ ]] || die "POLL_SECONDS must be a positive integer."
[[ "$AGY_DANGEROUS_SKIP_PERMISSIONS" == true || "$AGY_DANGEROUS_SKIP_PERMISSIONS" == false ]] || die "AGY_DANGEROUS_SKIP_PERMISSIONS must be true or false."
[[ "$GEMINI_YOLO" == true || "$GEMINI_YOLO" == false ]] || die "GEMINI_YOLO must be true or false."
[[ "$REQUIRE_GPG" == true || "$REQUIRE_GPG" == false ]] || die "REQUIRE_GPG must be true or false."
[[ "$GH_REQUIRED" == true || "$GH_REQUIRED" == false ]] || die "GH_REQUIRED must be true or false."
[[ "$REQUIRE_GH_AUTH" == true || "$REQUIRE_GH_AUTH" == false ]] || die "REQUIRE_GH_AUTH must be true or false."
[[ "$PUSH_EXPECTED" == true || "$PUSH_EXPECTED" == false ]] || die "PUSH_EXPECTED must be true or false."
if [[ "$AGY_DANGEROUS_SKIP_PERMISSIONS" == true ]]; then
  [[ "$CONFIRM_DANGEROUS_SKIP_PERMISSIONS" == "I_UNDERSTAND_THIS_BYPASSES_AGENT_PERMISSION_PROMPTS" ]] || \
    die "Dangerous AGY bypass requires CONFIRM_DANGEROUS_SKIP_PERMISSIONS=I_UNDERSTAND_THIS_BYPASSES_AGENT_PERMISSION_PROMPTS."
  warn "AGY permission prompts are explicitly bypassed for this run."
fi

# ------------------------------ Repository --------------------------------
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "Run inside a Git worktree."
ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"
CURRENT_BRANCH="$(git symbolic-ref --quiet --short HEAD || true)"
[[ -n "$CURRENT_BRANCH" ]] || die "Detached HEAD: checkout a feature branch first."
case "$CURRENT_BRANCH" in
  main|master|production|release|release/*|hotfix|hotfix/*)
    die "Refusing to run on protected/release-like branch '$CURRENT_BRANCH'." ;;
esac

# Resolve this script's repository-relative path. If it is untracked, permit
# only that exact file during dirty checking. If tracked, ALL modifications
# (including to this wrapper) remain dirty and cause a refusal.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SCRIPT_ABS="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"
case "$SCRIPT_ABS" in
  "$ROOT"/*) SCRIPT_REL="${SCRIPT_ABS#"$ROOT"/}" ;;
  *) die "The wrapper must reside inside the repository so its status can be checked." ;;
esac
if git ls-files --error-unmatch -- "$SCRIPT_REL" >/dev/null 2>&1; then
  SCRIPT_IS_TRACKED=true
else
  SCRIPT_IS_TRACKED=false
fi

# Keep audit artifacts out of the worktree so one run cannot dirty the next.
ROOT_NAME="$(basename "$ROOT" | tr -cs 'A-Za-z0-9._-' '-')"
ROOT_HASH="$(printf '%s' "$ROOT" | sha256sum | awk '{print substr($1,1,12)}')"
STATE_HOME="${XDG_STATE_HOME:-${HOME:?HOME is not set}/.local/state}"
LOG_DIR="${LOG_DIR:-$STATE_HOME/repo-audit/${ROOT_NAME}-${ROOT_HASH}}"
[[ "$LOG_DIR" == /* ]] || die "LOG_DIR must be an absolute path (default is outside the repository)."
mkdir -p "$LOG_DIR"
chmod 700 "$LOG_DIR"
ABS_LOG_DIR="$(cd "$LOG_DIR" && pwd -P)"
is_inside_root "$ABS_LOG_DIR" && die "LOG_DIR must be outside the Git worktree: $ABS_LOG_DIR"
RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)"
RUN_LOG="$ABS_LOG_DIR/repo-audit-$RUN_ID.log"
REPORT="$ABS_LOG_DIR/repo-audit-$RUN_ID-summary.txt"
touch "$RUN_LOG" "$REPORT"
chmod 600 "$RUN_LOG" "$REPORT"
exec > >(tee -a "$RUN_LOG") 2>&1

log "SSOT wrapper v$SCRIPT_VERSION"
log "Repository: $ROOT"
log "Current branch: $CURRENT_BRANCH"
log "Wrapper tracked: $SCRIPT_IS_TRACKED"
log "Logs: $ABS_LOG_DIR"

if [[ "$SCRIPT_IS_TRACKED" == true ]]; then
  DIRTY_STATUS="$(git status --porcelain=v1 --untracked-files=all)"
else
  DIRTY_STATUS="$(git status --porcelain=v1 --untracked-files=all -- . ":(exclude)$SCRIPT_REL")"
fi
if [[ -n "$DIRTY_STATUS" ]]; then
  printf '%s\n' "$DIRTY_STATUS" >&2
  die "Working tree is dirty. No stash/reset/clean is performed. Preserve or commit changes yourself, then rerun."
fi
ok "Clean worktree (no tracked modifications or unrelated untracked files)."

REMOTE_URL="$(git remote get-url origin 2>/dev/null || true)"
[[ -n "$REMOTE_URL" ]] || die "Remote 'origin' is not configured."
log "Origin remote is configured (URL intentionally not printed)."
git check-ref-format --branch "$BASE_BRANCH" >/dev/null || die "Invalid BASE_BRANCH: $BASE_BRANCH"
git fetch --prune origin "$BASE_BRANCH" || die "Unable to fetch origin/$BASE_BRANCH."
git show-ref --verify --quiet "refs/remotes/origin/$BASE_BRANCH" || die "origin/$BASE_BRANCH not found."
BASE_SHA="$(git rev-parse "origin/$BASE_BRANCH")"
CURRENT_SHA="$(git rev-parse HEAD)"

# Preserve source work. If current branch is already integrated, start from
# fresh base. If it contains work not in base, branch from its exact HEAD.
# Divergence is retained as-is (no merge/rebase); GitHub PR will target base.
if git merge-base --is-ancestor "$CURRENT_SHA" "$BASE_SHA"; then
  WORK_BASE_SHA="$BASE_SHA"
  WORK_BASE_REASON="current branch is already an ancestor of origin/$BASE_BRANCH; starting from fresh base"
elif git merge-base "$CURRENT_SHA" "$BASE_SHA" >/dev/null 2>&1; then
  WORK_BASE_SHA="$CURRENT_SHA"
  WORK_BASE_REASON="preserving source branch HEAD and its commits; no reset/rebase/merge"
else
  die "Current branch and origin/$BASE_BRANCH have no common ancestor; refusing unrelated histories."
fi

if [[ -z "$BRANCH_NAME" ]]; then
  BRANCH_NAME="${BRANCH_PREFIX}-$(date -u +%Y%m%dT%H%M%SZ)"
fi
git check-ref-format --branch "$BRANCH_NAME" >/dev/null || die "Invalid branch name: $BRANCH_NAME"
git show-ref --verify --quiet "refs/heads/$BRANCH_NAME" && die "Local branch already exists: $BRANCH_NAME"
if git ls-remote --exit-code --heads origin "$BRANCH_NAME" >/dev/null 2>&1; then
  die "Remote branch already exists: $BRANCH_NAME"
fi

# --------------------------- GitHub preflight -----------------------------
REPO_SLUG=""
GH_AVAILABLE=false
if have gh; then
  GH_AVAILABLE=true
  REPO_SLUG="$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null || true)"
  if [[ "$REQUIRE_GH_AUTH" == true ]]; then
    gh auth status >/dev/null 2>&1 || die "GitHub CLI is not authenticated."
  fi
  if [[ -n "$REPO_SLUG" ]]; then
    log "GitHub repository: $REPO_SLUG"
    if gh api "repos/$REPO_SLUG/branches/$BASE_BRANCH/protection" >/dev/null 2>&1; then
      ok "Branch-protection endpoint is readable for '$BASE_BRANCH'. This alone does not prove all rulesets/required checks."
    else
      warn "Branch protection/ruleset status is UNKNOWN (unprotected, insufficient scope, rulesets, or API restriction may be indistinguishable). Never bypass governance."
    fi
  else
    warn "gh is installed but repository context could not be resolved."
  fi
else
  [[ "$GH_REQUIRED" == false ]] || die "gh CLI is required but not installed."
  warn "gh CLI unavailable; PR/CI monitoring will be limited."
fi

# ------------------------ Existing source signatures ----------------------
# Do not rewrite published history. Report unsigned source commits explicitly;
# only commits created by this run are enforced in postflight.
BASELINE_SIGNATURE_STATUS="NOT_CHECKED"
if [[ "$REQUIRE_GPG" == true ]]; then
  BASELINE_SIGNATURE_STATUS="PASS"
  while IFS= read -r commit; do
    [[ -n "$commit" ]] || continue
    if ! git verify-commit "$commit" >/dev/null 2>&1; then
      BASELINE_SIGNATURE_STATUS="UNSIGNED_OR_UNVERIFIABLE"
      warn "Pre-existing commit is unsigned or unverifiable (history will not be rewritten): $commit"
    fi
  done < <(git rev-list --reverse "$BASE_SHA..$WORK_BASE_SHA")
  [[ "$BASELINE_SIGNATURE_STATUS" == PASS ]] || warn "Source history contains commits that do not pass GPG verification; this is a governance finding for the PR range."
fi

# ------------------------------- GPG check --------------------------------
GPG_STATUS="NOT_REQUIRED"
SIGNING_KEY=""
if [[ "$REQUIRE_GPG" == true ]]; then
  have gpg || die "GPG is required but gpg is missing."
  SIGNING_ENABLED="$(git config --bool --get commit.gpgsign 2>/dev/null || printf 'false')"
  [[ "$SIGNING_ENABLED" == true ]] || die "Set 'git config commit.gpgsign true' before running."
  SIGNING_KEY="$(git config --get user.signingkey 2>/dev/null || true)"
  [[ -n "$SIGNING_KEY" ]] || die "Git user.signingkey is not configured."
  GPG_FORMAT="$(git config --get gpg.format 2>/dev/null || printf 'openpgp')"
  [[ "$GPG_FORMAT" == openpgp ]] || die "This wrapper requires gpg.format=openpgp."
  gpg --list-secret-keys "$SIGNING_KEY" >/dev/null 2>&1 || die "Configured secret signing key is unavailable."
  TEST_COMMIT="$(git -c commit.gpgsign=true -c "user.signingkey=$SIGNING_KEY" commit-tree -S"$SIGNING_KEY" "$WORK_BASE_SHA^{tree}" -m "chore: verify GPG signing preflight")" || \
    die "Git could not create a signed test commit object."
  git verify-commit "$TEST_COMMIT" >/dev/null 2>&1 || die "Signed test commit failed verification."
  GPG_STATUS="VERIFIED"
  ok "GPG preflight verified using configured signing key (test object: $TEST_COMMIT)."
fi

# ---------------------------- Isolated branch -----------------------------
log "Base: origin/$BASE_BRANCH ($BASE_SHA)"
log "Work base: $WORK_BASE_SHA ($WORK_BASE_REASON)"
log "New audit branch: $BRANCH_NAME"
log "Agent: $CLI_TOOL / $MODEL"
log "GPG preflight: $GPG_STATUS"
git switch --create "$BRANCH_NAME" "$WORK_BASE_SHA"
[[ "$(git branch --show-current)" == "$BRANCH_NAME" ]] || die "Failed to switch to the new audit branch."
[[ "$(git rev-parse HEAD)" == "$WORK_BASE_SHA" ]] || die "New audit branch HEAD does not match the preserved work base."
ok "Created isolated branch '$BRANCH_NAME' at $WORK_BASE_SHA."

# ------------------------------- Agent prompt -----------------------------
read -r -d '' AUDIT_PROMPT <<'PROMPT' || true
You are the autonomous implementation agent for this repository. Perform a
complete, evidence-based audit and remediation on the CURRENT AUDIT BRANCH.
The wrapper created this branch from the preserved source/base commit. Do not
switch branches or modify the base/source branches.

SOURCE OF TRUTH / SSOT:
- Repository instructions (AGENTS.md, CONTRIBUTING, security policies,
  architecture docs, CI workflows) govern project conventions.
- Actual source, tests, schemas, workflows and runtime behavior are evidence.
- Inspect the current repository state; do not rely on stale summaries.
- Preserve existing behavior and backward compatibility unless a verified
  defect requires a documented change.

EXECUTION:
1. Print repository, branch, HEAD SHA, status and phased checklist.
2. Inventory tracked files. Inspect relevant source/config/test/docs/workflow
   files individually or in coherent groups. Skip binary, generated, vendored,
   dependency caches and lockfiles for line-by-line review; inspect lockfiles
   for consistency when dependencies change.
3. Find and investigate TODO, FIXME, HACK, XXX, BUG, stubs, placeholders,
   unimplemented, deprecated, disabled, skipped, pending and incomplete
   markers. Establish intent; a marker is not automatically a defect.
4. Identify root causes, severity, impact, exploitability, reproducibility and
   distinguish verified defects from hypotheses and pre-existing failures.
5. Implement smallest safe changes. No speculative features, broad rewrites,
   scope creep, or removing markers without implementing/justifying behavior.
6. Review authentication/authorization, RBAC, tenant isolation, validation,
   injection, SSRF, path traversal, secrets, cryptography, TLS, rate limits,
   dependency/supply-chain risk, PII/logging, concurrency and resource handling.
7. Add focused regression tests. Run prescribed format/lint/type/unit/
   integration/API/E2E/build/security checks where available. Record exact
   commands and exit codes. Never claim a check passed if not executed.
8. Inspect complete diff, whitespace, accidental files, secrets, generated
   artifacts, migrations and compatibility. Re-run relevant tests after fixes.
9. Create atomic, GPG-signed commits on this branch. Do not amend published
   commits. Never use --no-verify, --force, --force-with-lease, reset, rebase,
   clean, stash, branch-protection bypasses, or destructive cleanup. If signing
   fails, stop delivery and report; do not create unsigned commits.
10. Push ONLY this feature branch if permitted. Open/update a PR against the
    configured base if gh is available. NEVER merge or self-approve. Independent
    review by policedbc and merge authorization by cvsz remain mandatory.
11. Report progress after each phase. Stop and report promptly on permission,
    authentication, external-service or destructive-action blockers.

SPECIAL MIGRATION / DATABASE REQUIREMENTS:
- Inspect all database initialization, migrations, version tracking and rollback
  paths, including existing database compatibility and data preservation.
- For Python sqlite3, do not assume Connection.executescript() participates in
  an outer `with connection` transaction. Verify exact Python transaction mode.
- Make schema changes and schema-version recording atomic. Use explicit,
  correctly handled transaction boundaries; rollback on every failure.
- Validate migration chain continuity, duplicate/gap/unknown/future versions,
  ordering and SCHEMA_VERSION enforcement. Avoid lexicographic version bugs.
- Add failure-injection tests proving that a failure after an intermediate SQL
  statement leaves schema, data and version unchanged.
- Test fresh DB, existing DB upgrade, idempotency, rollback, missing rollback,
  unknown future version, disconnected chain, restart and integrity checks.
- Never run migrations or destructive tests against production databases.
- Do not claim migration atomicity without test evidence.

SCOPE / QUALITY:
- Review dependency changes for compatibility, license, security and lockfile
  consistency. Upgrade only when justified and tested.
- Consider validation, error paths, timeouts, retries, idempotency, concurrency,
  observability, backup/restore and failure modes where relevant.
- Do not print secret values, access tokens, private keys or credentials.
- Do not deploy, alter production infrastructure, rotate credentials, delete
  user data, or change billing/access controls.

CI / GOVERNANCE:
- Identify checks for the exact PR head SHA and monitor within the configured
  window. Diagnose failures when logs/permissions allow.
- Do not report green while checks are pending, unexpectedly skipped, missing
  or inaccessible. Required checks depend on repository policy.
- Never merge. Green CI is not a substitute for independent review.
- Do not impersonate policedbc or cvsz, switch accounts, self-approve, or bypass
  required reviews/checks. Report governance state as UNKNOWN when not verifiable.

FINAL REPORT:
Use COMPLETED / VERIFIED only for work actually implemented and evidenced.
Otherwise use PARTIALLY COMPLETED or BLOCKED. This workflow does not authorize
merge or production verification.
Include baseline/final SHA; files inspected/changed; findings by severity;
root causes/fixes; tests/build/security commands and exact results; GPG status;
push/PR URL; exact CI states; independent-review/merge-gate status; remaining
TODOs with rationale; blockers; and rollback steps.
PROMPT

# --------------------------------- Launch ---------------------------------
AGENT_LOG="$ABS_LOG_DIR/agent-$RUN_ID.log"
chmod 600 "$AGENT_LOG" 2>/dev/null || true
set +e
case "$CLI_TOOL" in
  agy)
    AGY_ARGS=(--mode "$AGY_MODE" --model "$MODEL")
    if [[ "$AGY_DANGEROUS_SKIP_PERMISSIONS" == true ]]; then
      AGY_ARGS+=(--dangerously-skip-permissions)
    fi
    timeout --signal=INT --kill-after=30s "${MAX_AGENT_MINUTES}m" \
      agy "${AGY_ARGS[@]}" -p "$AUDIT_PROMPT" 2>&1 | tee "$AGENT_LOG"
    AGENT_RC=${PIPESTATUS[0]}
    ;;
  gemini)
    GEMINI_ARGS=(-m "$MODEL" -p "$AUDIT_PROMPT")
    [[ "$GEMINI_YOLO" == true ]] && GEMINI_ARGS=(--yolo "${GEMINI_ARGS[@]}")
    timeout --signal=INT --kill-after=30s "${MAX_AGENT_MINUTES}m" \
      gemini "${GEMINI_ARGS[@]}" 2>&1 | tee "$AGENT_LOG"
    AGENT_RC=${PIPESTATUS[0]}
    ;;
esac
set -e
chmod 600 "$AGENT_LOG" 2>/dev/null || true

# ------------------------------ Postflight --------------------------------
POSTFLIGHT_STATUS="PASS"
FINAL_BRANCH="$(git branch --show-current)"
FINAL_HEAD="$(git rev-parse HEAD)"
if [[ "$FINAL_BRANCH" != "$BRANCH_NAME" ]]; then
  POSTFLIGHT_STATUS="FAIL"
  warn "Agent changed branches unexpectedly: expected=$BRANCH_NAME actual=$FINAL_BRANCH"
fi
if ! git merge-base --is-ancestor "$WORK_BASE_SHA" "$FINAL_HEAD"; then
  POSTFLIGHT_STATUS="FAIL"
  warn "Final HEAD no longer descends from the preserved work base; history rewrite/replacement detected."
fi
if [[ "$SCRIPT_IS_TRACKED" == true ]]; then
  FINAL_DIRTY_STATUS="$(git status --porcelain=v1 --untracked-files=all)"
else
  FINAL_DIRTY_STATUS="$(git status --porcelain=v1 --untracked-files=all -- . ":(exclude)$SCRIPT_REL")"
fi
if [[ -n "$FINAL_DIRTY_STATUS" ]]; then
  POSTFLIGHT_STATUS="FAIL"
  warn "Agent left a dirty worktree. Changes are preserved; inspect before proceeding."
  printf '%s\n' "$FINAL_DIRTY_STATUS"
fi
if ! git diff --check "$WORK_BASE_SHA" "$FINAL_HEAD"; then
  POSTFLIGHT_STATUS="FAIL"
  warn "Diff whitespace validation failed."
fi

NEW_COMMIT_SIGNATURES="NOT_REQUIRED"
if [[ "$REQUIRE_GPG" == true ]]; then
  NEW_COMMIT_SIGNATURES="PASS"
  while IFS= read -r commit; do
    [[ -n "$commit" ]] || continue
    if ! git verify-commit "$commit" >/dev/null 2>&1; then
      NEW_COMMIT_SIGNATURES="FAIL"
      POSTFLIGHT_STATUS="FAIL"
      warn "New commit signature verification failed: $commit"
    else
      log "Verified signed commit: $commit"
    fi
  done < <(git rev-list --reverse "$WORK_BASE_SHA..$FINAL_HEAD")
fi

{
  echo "SSOT Repository Audit Summary"
  echo "Version: $SCRIPT_VERSION"
  echo "Run ID: $RUN_ID"
  echo "Repository: $ROOT"
  echo "Base: origin/$BASE_BRANCH ($BASE_SHA)"
  echo "Work base: $WORK_BASE_SHA ($WORK_BASE_REASON)"
  echo "Audit branch: $BRANCH_NAME"
  echo "Final branch: $FINAL_BRANCH"
  echo "Final HEAD: $FINAL_HEAD"
  echo "Agent: $CLI_TOOL / $MODEL"
  echo "Agent exit code: $AGENT_RC"
  echo "GPG preflight: $GPG_STATUS"
  echo "Pre-existing source commit signatures: $BASELINE_SIGNATURE_STATUS"
  echo "New commit signatures: $NEW_COMMIT_SIGNATURES"
  echo "Postflight: $POSTFLIGHT_STATUS"
  echo "Agent log: $AGENT_LOG"
  echo
  echo "Final git status:"
  git status --short --branch
  echo
  echo "Diff summary against work base:"
  git diff --stat "$WORK_BASE_SHA" "$FINAL_HEAD" || true
  echo
  echo "Commits created by this run:"
  git log --format='%H %G? %GS %s' "$WORK_BASE_SHA..$FINAL_HEAD" 2>&1 || true
} | tee "$REPORT"
chmod 600 "$REPORT"

if [[ "$AGENT_RC" -eq 124 || "$AGENT_RC" -eq 137 ]]; then
  warn "Agent exceeded ${MAX_AGENT_MINUTES} minutes or was terminated."
elif [[ "$AGENT_RC" -ne 0 ]]; then
  warn "Agent exited with code $AGENT_RC."
else
  ok "Agent process exited successfully; this does NOT prove repository completion."
fi

# ----------------------------- PR / CI polling ----------------------------
PR_NUMBER=""
PR_URL=""
CI_STATUS="UNKNOWN"
if [[ "$GH_AVAILABLE" == true && -n "$REPO_SLUG" ]]; then
  PR_NUMBER="$(gh pr list --head "$BRANCH_NAME" --base "$BASE_BRANCH" --state open --json number --jq '.[0].number // empty' 2>/dev/null || true)"
  if [[ -n "$PR_NUMBER" ]]; then
    PR_URL="$(gh pr view "$PR_NUMBER" --json url --jq '.url' 2>/dev/null || true)"
    PR_HEAD_SHA="$(gh pr view "$PR_NUMBER" --json headRefOid --jq '.headRefOid' 2>/dev/null || true)"
    PR_HEAD_BRANCH="$(gh pr view "$PR_NUMBER" --json headRefName --jq '.headRefName' 2>/dev/null || true)"
    PR_BASE_BRANCH="$(gh pr view "$PR_NUMBER" --json baseRefName --jq '.baseRefName' 2>/dev/null || true)"
    if [[ "$PR_HEAD_BRANCH" != "$BRANCH_NAME" || "$PR_BASE_BRANCH" != "$BASE_BRANCH" || "$PR_HEAD_SHA" != "$FINAL_HEAD" ]]; then
      warn "PR refs/SHA do not match this run. CI will not be attributed to this checkout."
    elif [[ "$POSTFLIGHT_STATUS" != PASS || "$AGENT_RC" -ne 0 ]]; then
      warn "PR exists, but local postflight/agent status is not clean. CI is not sufficient to mark this run complete."
    else
      log "PR: $PR_URL"
      log "Verified PR head SHA: $PR_HEAD_SHA"
      have jq || warn "jq unavailable; cannot safely interpret PR checks."
      if have jq; then
        deadline=$((SECONDS + MAX_CI_MINUTES * 60))
        while (( SECONDS < deadline )); do
          set +e
          CHECK_JSON="$(gh pr checks "$PR_NUMBER" --json name,state,link,bucket 2>/dev/null)"
          CHECK_RC=$?
          set -e
          if [[ -z "$CHECK_JSON" ]]; then
            warn "Unable to retrieve PR checks (command exit=$CHECK_RC); CI remains UNKNOWN."
            break
          fi
          if [[ "$CHECK_JSON" == "[]" ]]; then
            warn "No check runs reported; required-check status is UNKNOWN."
            break
          fi
          printf '%s\n' "$CHECK_JSON" | jq -r '.[] | [.state, .name, (.link // "")] | @tsv'
          if printf '%s' "$CHECK_JSON" | jq -e 'any(.[]; .state == "FAILURE" or .state == "ERROR" or .state == "CANCELLED" or .state == "ACTION_REQUIRED" or .state == "TIMED_OUT" or .state == "STARTUP_FAILURE")' >/dev/null; then
            CI_STATUS="FAILURE"
            warn "One or more PR checks failed. Do not merge."
            break
          fi
          if printf '%s' "$CHECK_JSON" | jq -e 'all(.[]; .state == "SUCCESS" or .state == "SKIPPED" or .state == "NEUTRAL")' >/dev/null; then
            CI_STATUS="REPORTED_CHECKS_TERMINAL_SUCCESS"
            ok "All reported checks are terminal-success/skipped/neutral. Required-check completeness and governance still need independent verification."
            break
          fi
          CI_STATUS="PENDING"
          sleep "$POLL_SECONDS"
        done
        if [[ "$CI_STATUS" == PENDING ]]; then
          warn "CI monitoring window expired; checks may still be pending."
        fi
      fi
    fi
  else
    warn "No open PR found for '$BRANCH_NAME'. The agent may not have pushed/opened one."
  fi
fi

# Verify exact remote branch SHA, not merely branch existence.
REMOTE_HEAD_SHA=""
if [[ "$PUSH_EXPECTED" == true ]]; then
  REMOTE_HEAD_SHA="$(git ls-remote origin "refs/heads/$BRANCH_NAME" 2>/dev/null | awk 'NR==1 {print $1}')"
  if [[ -n "$REMOTE_HEAD_SHA" && "$REMOTE_HEAD_SHA" == "$FINAL_HEAD" ]]; then
    ok "Remote branch SHA matches local HEAD: $REMOTE_HEAD_SHA"
  elif [[ -n "$REMOTE_HEAD_SHA" ]]; then
    warn "Remote branch SHA differs from local HEAD. local=$FINAL_HEAD remote=$REMOTE_HEAD_SHA"
  else
    warn "Feature branch is not confirmed on origin."
  fi
fi

{
  echo
  echo "Delivery checks:"
  echo "Postflight: $POSTFLIGHT_STATUS"
  echo "Remote branch SHA: ${REMOTE_HEAD_SHA:-UNKNOWN}"
  echo "PR: ${PR_URL:-NOT_FOUND}"
  echo "CI: $CI_STATUS"
  echo "Governance: UNKNOWN until independent review and required rules are verified"
  echo "Merge: NOT PERFORMED / NOT AUTHORIZED BY THIS WRAPPER"
} >> "$REPORT"

printf '\n'
log "Run finished. Review artifacts:"
printf '  Run log:   %s\n  Agent log: %s\n  Summary:   %s\n' "$RUN_LOG" "$AGENT_LOG" "$REPORT"
if [[ "$AGENT_RC" -ne 0 ]]; then exit "$AGENT_RC"; fi
[[ "$POSTFLIGHT_STATUS" == PASS ]] || exit 2
