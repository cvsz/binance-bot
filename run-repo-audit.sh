#!/usr/bin/env bash
# run-repo-audit.sh
# SSOT entrypoint for controlled, resumable repository audit/remediation.
# Requires: bash, git, timeout (GNU coreutils), selected agent CLI.
# Optional: gh (GitHub CLI), jq.
#
# Safety model:
# - Never starts from a dirty worktree.
# - Never runs on main/master/production.
# - Creates an isolated feature branch from freshly fetched origin/<base>.
# - Agent may commit/push its feature branch and open/update a PR.
# - Agent must NEVER merge; independent review + required checks remain mandatory.
# - No force push, no bypass flags for Git/GitHub governance.

set -Eeuo pipefail
IFS=$'\n\t'
umask 077

readonly SCRIPT_VERSION="2.0.0"

# ----------------------------- Configuration -----------------------------
CLI_TOOL="${CLI_TOOL:-agy}"                         # agy | gemini
MODEL="${MODEL:-gemini-4-hydrogen-low}"
AGY_MODE="${AGY_MODE:-accept-edits}"
AGY_DANGEROUS_SKIP_PERMISSIONS="${AGY_DANGEROUS_SKIP_PERMISSIONS:-true}"
GEMINI_YOLO="${GEMINI_YOLO:-false}"

BASE_BRANCH="${BASE_BRANCH:-main}"
BRANCH_PREFIX="${BRANCH_PREFIX:-audit/remediation}"
BRANCH_NAME="${BRANCH_NAME:-}"
ALLOW_DIRTY="${ALLOW_DIRTY:-false}"                 # Reserved; dirty trees are always refused.
MAX_AGENT_MINUTES="${MAX_AGENT_MINUTES:-240}"
MAX_CI_MINUTES="${MAX_CI_MINUTES:-20}"
POLL_SECONDS="${POLL_SECONDS:-15}"
LOG_DIR="${LOG_DIR:-.repo-audit-logs}"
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
trim() { sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'; }

on_error() {
  local rc=$?
  printf '\n[ERROR] line=%s exit=%s command=%s\n' "${BASH_LINENO[0]:-?}" "$rc" "${BASH_COMMAND:-?}" >&2
  printf '[ERROR] Logs: %s\n' "${ABS_LOG_DIR:-$LOG_DIR}" >&2
  exit "$rc"
}
trap on_error ERR

# ------------------------------- Preflight --------------------------------
[[ "${BASH_VERSINFO[0]}" -ge 4 ]] || die "Bash 4+ is required."
for bin in git timeout date mktemp; do have "$bin" || die "Required command missing: $bin"; done

git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "Run inside a Git worktree."
ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"

CURRENT_BRANCH="$(git symbolic-ref --quiet --short HEAD || true)"
[[ -n "$CURRENT_BRANCH" ]] || die "Detached HEAD: checkout a branch first."
case "$CURRENT_BRANCH" in
  main|master|production|release|release/*)
    die "Refusing to run on protected/release-like branch '$CURRENT_BRANCH'."
    ;;
esac

SELF_PATH="$(realpath "${BASH_SOURCE[0]}")"
SELF_REL="$(realpath --relative-to="$ROOT" "$SELF_PATH")"

DIRTY_FILES="$(
  git status --porcelain=v1 --untracked-files=all |
  SELF_REL="$SELF_REL" awk '
    substr($0, 4) != ENVIRON["SELF_REL"] { print }
  '
)"

if [[ -n "$DIRTY_FILES" ]]; then
  printf '%s\\n' "$DIRTY_FILES" >&2
  die "Working tree contains changes other than this audit wrapper."
fi
ok "Clean worktree (audit wrapper excluded)."

REMOTE_URL="$(git remote get-url origin 2>/dev/null || true)"
[[ -n "$REMOTE_URL" ]] || die "Remote 'origin' is not configured."
log "Origin: $REMOTE_URL"

git check-ref-format --branch "$BASE_BRANCH" >/dev/null || die "Invalid BASE_BRANCH: $BASE_BRANCH"
git fetch --prune origin "$BASE_BRANCH" || die "Unable to fetch origin/$BASE_BRANCH."
git show-ref --verify --quiet "refs/remotes/origin/$BASE_BRANCH" || die "origin/$BASE_BRANCH not found."
BASE_SHA="$(git rev-parse "origin/$BASE_BRANCH")"

if [[ -z "$BRANCH_NAME" ]]; then
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  BRANCH_NAME="${BRANCH_PREFIX}-${stamp}"
fi
git check-ref-format --branch "$BRANCH_NAME" >/dev/null || die "Invalid branch name: $BRANCH_NAME"
git show-ref --verify --quiet "refs/heads/$BRANCH_NAME" && die "Local branch already exists: $BRANCH_NAME"
git ls-remote --exit-code --heads origin "$BRANCH_NAME" >/dev/null 2>&1 && die "Remote branch already exists: $BRANCH_NAME"

# Require the source branch to be fully integrated into the chosen base.
if ! git merge-base --is-ancestor "$CURRENT_BRANCH" "$BASE_SHA"; then
  die "Current branch is not an ancestor of origin/$BASE_BRANCH. Reconcile it manually; refusing to discard or rewrite work."
fi

git switch --create "$BRANCH_NAME" "$BASE_SHA"
ok "Created isolated branch '$BRANCH_NAME' from origin/$BASE_BRANCH ($BASE_SHA)."

# GitHub CLI: authentication/repository context are checked, but inaccessible
# branch-protection endpoints are never interpreted as 'unprotected'.
REPO_SLUG=""
GH_AVAILABLE=false
if have gh; then
  GH_AVAILABLE=true
  REPO_SLUG="$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null || true)"
  if [[ "$REQUIRE_GH_AUTH" == "true" ]]; then
    gh auth status >/dev/null 2>&1 || die "GitHub CLI is not authenticated."
  fi
  if [[ -n "$REPO_SLUG" ]]; then
    log "GitHub repository: $REPO_SLUG"
    if gh api "repos/$REPO_SLUG/branches/$BASE_BRANCH/protection" >/dev/null 2>&1; then
      ok "GitHub protection data is readable for '$BASE_BRANCH'."
    else
      warn "Cannot read branch protection for '$BASE_BRANCH' (unprotected, insufficient scope, rulesets, or API restriction are indistinguishable). Governance remains UNKNOWN; do not bypass."
    fi
  else
    warn "gh is installed, but repository context could not be resolved."
  fi
else
  [[ "$GH_REQUIRED" == "false" ]] || die "gh CLI is required but not installed."
  warn "gh CLI unavailable; PR/CI monitoring will be limited."
fi

# Verify actual Git commit signing configuration and produce a signed commit
# object without moving HEAD or changing the index/worktree.
GPG_STATUS="NOT_REQUIRED"
if [[ "$REQUIRE_GPG" == "true" ]]; then
  have gpg || die "GPG is required but gpg is missing."
  SIGNING_ENABLED="$(git config --bool --get commit.gpgsign 2>/dev/null || printf 'false')"
  [[ "$SIGNING_ENABLED" == "true" ]] || die "Set 'git config commit.gpgsign true' before running."
  SIGNING_KEY="$(git config --get user.signingkey 2>/dev/null || true)"
  [[ -n "$SIGNING_KEY" ]] || die "Git user.signingkey is not configured."
  git config --get gpg.format >/dev/null 2>&1 && [[ "$(git config --get gpg.format)" != "openpgp" ]] && die "This wrapper requires OpenPGP GPG signing."
  gpg --list-secret-keys "$SIGNING_KEY" >/dev/null 2>&1 || die "Configured secret signing key is unavailable: $SIGNING_KEY"

  TEST_COMMIT="$(
    git -c commit.gpgsign=true \
        -c "user.signingkey=$SIGNING_KEY" \
        -c gpg.program="$(git config --get gpg.program || printf gpg)" \
        commit-tree -S"$SIGNING_KEY" HEAD^{tree} -m "chore: verify GPG signing preflight"
  )" || die "Git could not create a signed test commit object."
  git verify-commit "$TEST_COMMIT" >/dev/null 2>&1 || die "Signed test commit failed verification."
  GPG_STATUS="VERIFIED"
  ok "Git-native signed commit object verified (key: $SIGNING_KEY; test object: $TEST_COMMIT)."
fi

# ------------------------------- Logging ----------------------------------
mkdir -p "$LOG_DIR"
ABS_LOG_DIR="$(cd "$LOG_DIR" && pwd)"
RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)"
RUN_LOG="$ABS_LOG_DIR/repo-audit-$RUN_ID.log"
REPORT="$ABS_LOG_DIR/repo-audit-$RUN_ID-summary.txt"
touch "$RUN_LOG" "$REPORT"
exec > >(tee -a "$RUN_LOG") 2>&1

log "SSOT wrapper v$SCRIPT_VERSION"
log "Root: $ROOT"
log "Base: origin/$BASE_BRANCH ($BASE_SHA)"
log "Work branch: $BRANCH_NAME"
log "Agent: $CLI_TOOL / $MODEL"
log "GPG: $GPG_STATUS"
log "Run log: $RUN_LOG"

# ------------------------------- Agent prompt -----------------------------
read -r -d '' AUDIT_PROMPT <<'PROMPT' || true
You are the autonomous implementation agent for this repository. Execute a
complete, evidence-based audit and remediation on the CURRENT FEATURE BRANCH.
The wrapper created this branch from freshly fetched origin/BASE_BRANCH.
Do not switch branches or modify the base branch.

SOURCE OF TRUTH / SSOT:
- Repository instructions (AGENTS.md, CONTRIBUTING, security policies,
  architecture docs, CI workflows) take precedence for project conventions.
- Actual source, tests, schemas, workflows and runtime behavior are the
  evidence. Do not infer implementation from README claims.
- Preserve existing behavior and backward compatibility unless a verified
  defect requires a documented change.

EXECUTION:
1. Print repository, branch, HEAD SHA, clean status, and phased checklist.
2. Inventory tracked files. Inspect all relevant text/source/config/test/docs
   files individually or in coherent file groups. Skip binary, generated,
   vendored, dependency cache and lockfiles for line-by-line review; inspect
   lockfiles for consistency when dependencies change. Do not claim literally
   every line of binary/generated content was reviewed.
3. Find and investigate TODO, FIXME, HACK, XXX, BUG, stub, placeholder,
   unimplemented, deprecated, disabled, skipped, pending, and incomplete
   markers. Also inspect functions, classes, API routes, CLI commands, scripts,
   configuration, migrations, permissions, integrations, jobs and workflows.
   A marker is not automatically a defect: establish intent and classify it.
4. Identify root causes, severity, affected files, exploitability/impact and
   reproducibility. Distinguish verified defects from hypotheses and pre-existing
   failures.
5. Implement the smallest safe, maintainable fixes. Do not invent product
   requirements, add speculative features, perform broad rewrites, or remove
   markers without implementing/justifying the behavior.
6. Review authentication/authorization, RBAC, tenant isolation, validation,
   injection, SSRF, path traversal, secrets, cryptography, TLS, rate limits,
   dependency/supply-chain risk, PII/logging, concurrency and resource handling
   as relevant to this codebase.
7. Add/update focused regression tests. Run repository-prescribed formatting,
   lint, type checks, unit/integration/API/E2E tests, builds and security scans
   where available. Record exact commands and exit codes. Do not claim tests
   passed if not executed. Separate unavailable checks from failures.
8. Inspect the complete diff, check whitespace, accidental files, secrets,
   generated artifacts, migrations and compatibility. Re-run relevant tests
   after final changes.
9. Create clear, atomic, GPG-signed commits on this feature branch. Do not amend
   published commits. Do not use --no-verify, --force, --force-with-lease,
   branch-protection bypasses, or destructive cleanup. If signing fails, stop
   delivery and report the blocker; do not create unsigned commits.
10. Push ONLY this feature branch to origin if permitted. Open/update a PR
    against the configured base branch when gh is available. NEVER merge.
    Never self-approve. Independent review by policedbc and merge authorization
    by cvsz are mandatory organizational gates; do not impersonate or bypass
    either account.
11. Report progress after each phase/file group; do not stay silent. If output
    is long, summarize progress and continue. Stop and report promptly on
    authentication, permission, external-service or destructive-action blockers.

SCOPE / QUALITY:
- Inspect all tracked source/config/docs/test/workflow files relevant to behavior.
- Search all markers, but do not blindly change TODOs in vendored/generated code.
- Review dependency upgrades for compatibility, license, security and lockfile
  consistency. Upgrade only when justified and tested.
- Consider validation, error paths, timeouts, retries, idempotency, concurrency,
  observability, backup/restore and failure modes where applicable.
- Do not expose secret values in logs or reports.
- Do not deploy, alter production infrastructure, rotate credentials, delete
  user data, or change billing/access controls.

CI:
- After PR creation/update, identify checks for the exact PR head SHA.
- Wait for checks within the wrapper's monitoring window. Diagnose failures
  using logs where permissions allow. Fix only failures attributable to this
  change; identify pre-existing/environment failures separately.
- Do not report green while checks are pending, skipped unexpectedly, missing,
  or inaccessible. Required checks are determined by repository policy.
- Never merge. A green CI is not a substitute for independent review.

FINAL REPORT:
Return COMPLETED / VERIFIED only if implementation, tests, signed commits,
push/PR, required CI and required review gates are actually verified. Since
this workflow does not authorize merging, do not claim merged or production
verified. Otherwise use PARTIALLY COMPLETED or BLOCKED.
Include: baseline and final SHA; files inspected/changed; findings by severity;
fixes; dependency changes; exact tests/build/security commands and results;
GPG verification; push/PR URL; CI checks with states; independent-review and
merge-gate status; remaining TODOs with rationale; blockers; rollback steps.
PROMPT

# ------------------------------- Launch -----------------------------------
AGENT_LOG="$ABS_LOG_DIR/agent-$RUN_ID.log"
set +e
case "$CLI_TOOL" in
  agy)
    have agy || die "agy CLI not found."
    AGY_ARGS=(--mode "$AGY_MODE" --model "$MODEL")
    [[ "$AGY_DANGEROUS_SKIP_PERMISSIONS" == "true" ]] && AGY_ARGS+=(--dangerously-skip-permissions)
    timeout --signal=INT --kill-after=30s "${MAX_AGENT_MINUTES}m" \
      agy "${AGY_ARGS[@]}" -p "$AUDIT_PROMPT" 2>&1 | tee "$AGENT_LOG"
    AGENT_RC=${PIPESTATUS[0]}
    ;;
  gemini)
    have gemini || die "gemini CLI not found."
    GEMINI_ARGS=(-m "$MODEL" -p "$AUDIT_PROMPT")
    [[ "$GEMINI_YOLO" == "true" ]] && GEMINI_ARGS=(--yolo "${GEMINI_ARGS[@]}")
    timeout --signal=INT --kill-after=30s "${MAX_AGENT_MINUTES}m" \
      gemini "${GEMINI_ARGS[@]}" 2>&1 | tee "$AGENT_LOG"
    AGENT_RC=${PIPESTATUS[0]}
    ;;
  *)
    die "Unsupported CLI_TOOL='$CLI_TOOL' (use agy or gemini)."
    ;;
esac
set -e

# ------------------------------- Postflight -------------------------------
{
  echo "SSOT Repository Audit Summary"
  echo "Version: $SCRIPT_VERSION"
  echo "Run ID: $RUN_ID"
  echo "Repository: $ROOT"
  echo "Origin: $REMOTE_URL"
  echo "Base: origin/$BASE_BRANCH ($BASE_SHA)"
  echo "Work branch: $BRANCH_NAME"
  echo "Agent: $CLI_TOOL / $MODEL"
  echo "Agent exit code: $AGENT_RC"
  echo "GPG preflight: $GPG_STATUS"
  echo "Agent log: $AGENT_LOG"
  echo
  echo "Final git status:"
  git status --short
  echo
  echo "Final HEAD:"
  git log -1 --format='%H%n%G? %GS%n%s' 2>&1 || true
  echo
  echo "Diff summary against base:"
  git diff --stat "$BASE_SHA"...HEAD 2>&1 || true
  echo
  echo "Commits against base:"
  git log --oneline "$BASE_SHA"..HEAD 2>&1 || true
} | tee "$REPORT"

if [[ "$AGENT_RC" -eq 124 || "$AGENT_RC" -eq 137 ]]; then
  warn "Agent exceeded ${MAX_AGENT_MINUTES} minutes or was terminated."
elif [[ "$AGENT_RC" -ne 0 ]]; then
  warn "Agent exited with code $AGENT_RC."
else
  ok "Agent process exited successfully; this does NOT prove repository completion."
fi

# ----------------------------- PR / CI polling -----------------------------
PR_NUMBER=""
if [[ "$GH_AVAILABLE" == "true" && -n "$REPO_SLUG" ]]; then
  PR_NUMBER="$(gh pr list --head "$BRANCH_NAME" --base "$BASE_BRANCH" --state open --json number --jq '.[0].number // empty' 2>/dev/null || true)"
  if [[ -n "$PR_NUMBER" ]]; then
    PR_META="$(gh pr view "$PR_NUMBER" --json url,headRefOid,headRefName,baseRefName 2>/dev/null || true)"
    PR_URL="$(printf '%s' "$PR_META" | jq -r '.url // empty' 2>/dev/null || true)"
    PR_HEAD_SHA="$(printf '%s' "$PR_META" | jq -r '.headRefOid // empty' 2>/dev/null || true)"
    PR_HEAD_BRANCH="$(printf '%s' "$PR_META" | jq -r '.headRefName // empty' 2>/dev/null || true)"
    PR_BASE_BRANCH="$(printf '%s' "$PR_META" | jq -r '.baseRefName // empty' 2>/dev/null || true)"
    LOCAL_HEAD_SHA="$(git rev-parse HEAD)"
    log "PR: ${PR_URL:-#${PR_NUMBER}}"
    if [[ "$PR_HEAD_BRANCH" != "$BRANCH_NAME" || "$PR_BASE_BRANCH" != "$BASE_BRANCH" || "$PR_HEAD_SHA" != "$LOCAL_HEAD_SHA" ]]; then
      warn "PR ref/SHA does not match local branch/HEAD. Refusing to attribute CI results to this checkout. Local=$LOCAL_HEAD_SHA PR=$PR_HEAD_SHA branch=$PR_HEAD_BRANCH base=$PR_BASE_BRANCH"
    else
      log "PR head SHA verified: $PR_HEAD_SHA"
      log "Monitoring checks for PR #$PR_NUMBER (max ${MAX_CI_MINUTES} minutes)."
      deadline=$((SECONDS + MAX_CI_MINUTES * 60))
    last_state=""
    while (( SECONDS < deadline )); do
      set +e
      CHECK_JSON="$(gh pr checks "$PR_NUMBER" --json name,state,link,bucket 2>/dev/null)"
      CHECK_RC=$?
      set -e
      if [[ "$CHECK_RC" -ne 0 || -z "$CHECK_JSON" ]]; then
        warn "Unable to retrieve PR checks; CI state is UNKNOWN."
        break
      fi
      if have jq; then
        printf '%s\n' "$CHECK_JSON" | jq -r '.[] | [.state, .name, (.link // "")] | @tsv'
        STATES="$(printf '%s\n' "$CHECK_JSON" | jq -r '[.[].state] | unique | join(",")')"
        if [[ "$STATES" != "$last_state" ]]; then
          log "CI states: ${STATES:-NONE}"
          last_state="$STATES"
        fi
        if [[ -z "$CHECK_JSON" || "$CHECK_JSON" == "[]" ]]; then
          warn "No check runs reported; required-check status is UNKNOWN."
          break
        fi
        if printf '%s' "$CHECK_JSON" | jq -e 'all(.[]; .state == "SUCCESS" or .state == "SKIPPED" or .state == "NEUTRAL")' >/dev/null; then
          ok "All reported PR checks are successful/skipped/neutral. Repository-required check completeness still depends on branch policy."
          break
        fi
        if printf '%s' "$CHECK_JSON" | jq -e 'any(.[]; .state == "FAILURE" or .state == "ERROR" or .state == "CANCELLED" or .state == "ACTION_REQUIRED" or .state == "TIMED_OUT")' >/dev/null; then
          warn "One or more PR checks failed. Review logs and remediate; wrapper will not auto-merge."
          break
        fi
      else
        warn "jq unavailable; cannot safely interpret CI JSON. CI state is UNKNOWN."
        break
      fi
      sleep "$POLL_SECONDS"
    done
      (( SECONDS < deadline )) || warn "CI monitoring window expired; checks may still be pending."
    fi
  else
    warn "No open PR found for '$BRANCH_NAME'. Push/PR may be blocked or not completed."
  fi
fi

if [[ "$PUSH_EXPECTED" == "true" ]]; then
  if git ls-remote --exit-code --heads origin "$BRANCH_NAME" >/dev/null 2>&1; then
    ok "Feature branch exists on origin."
  else
    warn "Feature branch is not confirmed on origin. Check agent log for push/auth/governance blocker."
  fi
fi

echo
log "Run completed. Review these artifacts:"
printf '  Run log:   %s\n  Agent log: %s\n  Summary:   %s\n' "$RUN_LOG" "$AGENT_LOG" "$REPORT"
if [[ "$AGENT_RC" -ne 0 ]]; then exit "$AGENT_RC"; fi

