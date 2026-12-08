# Security Audit — cvsz/binance-bot

Audited against `main` HEAD `68f0f273729b7ecba726171f770d2025e009eda6`. Evidence: inspected source, docs, CI workflow, GitHub settings.

## Scope

Secrets management, environment variables, API key permissions, authentication, authorization, dashboard access control, CSRF, XSS, SQL injection, command injection, SSRF, path traversal, input validation, dependency vulnerabilities, supply-chain security, Docker security, TLS, logging/PII, error disclosure, rate limiting.

## Findings

### J1 — Secrets management (VERIFIED)
- `.env`, `.env.*` (except `.env.example`), `config.yaml`, `data/`, `backups/`, `logs/`, `.venv/` excluded via `.gitignore` and `.dockerignore`.
- `make perms` sets `.env` to `600`, config `644`, project dir `755`.
- `make doctor` reports secret names only (set/empty), never values. `make secrets-check` fails on tracked secrets or `.env` not `600`, and scans git history.
- `check_secrets.py` scanned 82 files, 0 problems.

### J2 — API key least privilege / withdrawal never required (PARTIAL)
- Documented in `docs/SECURITY.md`: enable Reading + Spot & Margin Trading only, disable Withdrawals/Futures/Margin/Universal Transfer, IP whitelist, sub-account.
- Not enforced in code (no runtime check of key permissions). Binance TH adapter is HMAC-only, real-money, no testnet.

### J3 — No secrets in logs (PARTIAL)
- Dashboard token redacted in logs (`log_message` hides `token=`).
- `run.py` `JsonFormatter` emits structured logs (level, logger, msg); broker logs order ids/qty/prices but not API keys.
- Full broker log output not exhaustively audited for PII.

### J4 — Header-based auth over query tokens (PARTIAL)
- Dashboard supports `X-Dashboard-Token` header (recommended) and `?token=` query (discouraged, may appear in proxy history). Compared with `hmac.compare_digest`.

### J5 — Read-only dashboard (VERIFIED)
- Dashboard opens SQLite with `mode=ro` URI; `Store(read_only=True)` write methods raise `sqlite3.OperationalError`.
- `test_read_only_store_cannot_write` passes.

### J6 — Injection / input validation (PARTIAL)
- Dashboard renders via `textContent` (XSS mitigated); CSP header `default-src 'self'`.
- SQL uses parameterized queries throughout `bot/store.py`; table/column names are whitelisted constants (`TRADE_COLS`).
- `config.py` rejects unknown keys; strict symbol/timeframe regex; `db_path` rejects `..`.
- No comprehensive SSRF/command-injection review performed.

### J7 — Dependency pinning / vulnerabilities (PARTIAL)
- `requirements.txt` version bounds; `constraints.txt` pins versions that passed tests. Docker uses `constraints.txt`.
- No Dependency Review, CodeQL/SAST, or automated vulnerability scanning in CI.

### J8 — Docker security (PARTIAL)
- `Dockerfile` runs as non-root user `bot` (uid 1000). Container gets only `DASHBOARD_TOKEN`, not `.env` (API keys never in image).
- Docker not installed locally; `docker build`/`compose` not tested.

### J9 — TLS (PARTIAL)
- Dashboard has no HTTPS in production; docs advise SSH tunnel or Cloudflare Tunnel + Access; do not expose port directly to internet.

### J10 — Logging and PII / error disclosure (PARTIAL)
- JSON formatter available (`LOG_FORMAT=json`). No audit that all log lines exclude PII/secrets. Error messages go to logs/notifier, not exposed to end users beyond dashboard status.

### J11 — Rate limiting (PARTIAL)
- ccxt `enableRateLimit: True`; `Runner.tick()` backs off on `RateLimitExceeded`/`DDoSProtection`, respects `retry-after`, capped at `MAX_BACKOFF_SECONDS=600`.

### J12 — Supply-chain automation (NOT IMPLEMENTED)
- CI workflow (`.github/workflows/ci.yml`) runs lint, format, mypy, docs-check, secrets-check, pytest only. No CodeQL, Dependency Review, SBOM generation, artifact provenance/attestation, pinned action SHAs (uses `@v4`/`@v5` semver tags).

### J13 — Secret scanning + push protection (PARTIAL)
- Local `make secrets-check` (current files + git history). GitHub secret scanning / push protection not confirmed enabled at repo level.

## Threat model (from docs/SECURITY.md)

| Threat | Impact | Status |
|---|---|---|
| `.env` committed/leaked | key leak | mitigated (ignore + perms; key least privilege limits damage) |
| Host compromised | key usable | mitigated (sub-account, no withdrawal, IP whitelist) |
| Dashboard exposed to internet | portfolio data leak | mitigated (token required off localhost; read-only) |
| Network failure after order | untracked position | mitigated (client-order-id recovery; fail-closed halt) |
| Bot stopped | bot-side stop inactive | mitigated (systemd/Docker restart, optional exchange protective stop) |
| Unintended real-money trade | loss | mitigated (4-layer gate, testnet default) |

## Overall

No critical exploitable vulnerability found in inspected source. Gaps: no automated supply-chain scanning (CodeQL/DepReview/SBOM), no runtime least-privilege enforcement, Docker not locally verifiable, secret scanning/push protection not confirmed on GitHub. None of these weaken existing protections; they are additive hardening to be added.
