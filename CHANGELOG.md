# Changelog

รูปแบบตาม [Keep a Changelog](https://keepachangelog.com/) — วันที่เป็นเวลา UTC+7

## [Unreleased] — branch `audit/hardening`

### Added
- **Backtest risk-adjusted metrics**: เพิ่ม Sortino ratio จาก downside deviation และ `expectancy_quote` จาก realized net sell PnL; Sortino คืน `null` เมื่อไม่มี downside returns แทนการรายงานค่าเทียม.
- **Stop สำรองบน exchange** (`exchange.protective_stop`, `exchange.protective_stop_buffer_pct`; **live เท่านั้น, ปิดเป็นค่าเริ่มต้น**): หลังซื้อวาง `STOP_LOSS` แบบ market-trigger ค้างไว้บน Binance (ไม่ใช้ `STOP_LOSS_LIMIT` เพราะอาจไม่ fill เมื่อราคา gap) ใต้ stop ของบอท ให้ไม้มี stop ขณะบอทดับ — ยกเลิกก่อนบอทขายเอง, บันทึก fill ที่ stop ขายให้ (`exchange_stop`, ไม่ขายซ้ำ, ค่าธรรมเนียมจาก trade list), ย้ายตาม trailing, วางใหม่ถ้าถูกยกเลิกนอกบอท, เหรียญที่ถูก lock ไม่ถูกมองว่าหายตอนรีสตาร์ท, client id บันทึกก่อนส่ง (crash กลางการส่งไม่ทำให้หลงสถานะ), ข้อความ `STOPPED - fatal error` บอกว่าไม้ยังมี stop บน Binance หรือไม่; 24 tests รวม request shape กับ `ccxt.binance` จริงแบบ offline — **ต้องผ่าน checklist บน Spot Testnet ก่อนใช้เงินจริง** ([OPERATIONS.md](docs/OPERATIONS.md#protective-stop), [RISK.md](docs/RISK.md#protective-stop))
- **รัน 24/7 ด้วย systemd** (`deploy/systemd/binance-bot@.service`, `make service-install|service-status|service-logs|service-stop|service-uninstall`): `Type=notify` + `WatchdogSec=300` (บอทส่ง READY/WATCHDOG/STOPPING ผ่าน `bot/watchdog.py`, ลูปที่ค้างถูก restart), restart ทุก 30 วินาทีไม่จำกัด, ไม่ restart เมื่อ exit 2/3, ไม่มีทางใช้เงินจริง; เอกสาร WSL2 (systemd, `instanceIdleTimeout`, เริ่มหลังบูต) ใน [OPERATIONS.md](docs/OPERATIONS.md#systemd)
- **SQLite schema migrations แบบ versioned และ atomic** (`bot/store.py`): ตรวจ migration chain, ปฏิเสธ schema ใหม่กว่าที่รองรับ, ย้าย legacy DB ภายใน transaction, rollback เมื่อ migration ล้มเหลว และปลด connection/process lock เมื่อ constructor ไม่สำเร็จ; เพิ่ม regression tests สำหรับ restart, legacy preservation, migration ordering, rollback และ failure atomicity. เพิ่ม runbook สำหรับ backup/restore ก่อน deploy migration.
- `research gates --notify` / `make research NOTIFY=1`: ส่งสรุปผลการวิจัยทาง Telegram (morning brief)
- **Research gates** (`run.py research`, `make research`, [docs/RESEARCH.md](docs/RESEARCH.md)): ตรวจว่ากลยุทธ์มี edge จริงก่อนใช้เงิน — (1) optimize grid บน train window แรกด้วยกฎ plateau (maximin ของเพื่อนบ้านใน grid), (2) in-sample Monte Carlo permutation test, (3) walk-forward, (4) walk-forward permutation test; ทุก backtest วิ่งผ่าน `Engine` ตัวเดียวกับ live พร้อมค่าธรรมเนียม/slippage; bar permutation แบบ vectorized (`bot/permutation.py`); กระจายหลาย process โดยผลไม่ขึ้นกับจำนวน worker; รายงาน `summary.md`/`report.json`/CSV ต่อการรัน
- **Paper trading evidence correction**: ระบุชัดว่า PaperBroker ปัจจุบันจำลองเฉพาะ immediate full-fill พร้อม fixed fee/slippage; partial fill, order-book liquidity, latency, cancellation/rejection และ unknown-order recovery ยังไม่ implemented และยังไม่มี 14-day evidence.
- **Research ledger + FDR** (`bot/ledger.py`, `data/research.db`, `make research-fdr`): บันทึกทุกการทดสอบรวมที่ไม่ผ่าน แล้วใช้ Benjamini–Hochberg แก้ multiple testing ข้ามทุกไอเดียที่เคยลอง
- **Locked holdout** (`--holdout-from`, `make research-holdout`): ตัดช่วงท้ายออกจากทุก gate และเปิดดูได้ครั้งเดียวต่อกลยุทธ์/เหรียญ/timeframe (ครั้งถัดไปต้อง `--force` และถูกบันทึก)
- **Deterministic order-book paper execution prototype** (`bot/paper_execution.py`): timestamped depth matching, latency gating, partial fills, participation cap, fee accounting, stale-data rejection, expiry, in-memory idempotency and shared-depth consumption; deliberately not wired into PaperBroker because durable persistence/restart recovery and integration tests remain outstanding.
- **Binance TH adapter** (`bot/th_exchange.py`): signing HMAC + `/api/v1` + order/balance/klines ผ่าน `LiveBroker` ได้เลย; `exchange.name: binanceth` ใช้ได้จริง (**เงินจริงเท่านั้น** ไม่มี testnet, `testnet: true` ถูกปฏิเสธ) พร้อม 8 offline tests + integration test
- `api_keys()` รองรับ alias ชื่อตัวแปร `BINANCE_TH_*` / `BINANCE_US_*` ที่ใช้ใน `.env` ของคุณ ( venue ยังเลือก host เดิม; ประตูเงินจริงไม่เปลี่ยน ) และ `make doctor` โชว์ชื่อทั้ง 2 แบบ
- **Expected Value execution gate (research-only)**: คำนวณ expected net quote/bps หลังค่าธรรมเนียม spread slippage market impact latency fill probability partial fills และ liquidity cap; ปฏิเสธ non-positive/uncertain fills และไม่เชื่อมกับ order path หรือแทน RiskManager.
- `make public-data`: โหลด klines จาก Binance Data Collection พร้อมตรวจ SHA-256, แปลง µs→ms และเขียน CSV ให้ `make backtest CSV=…` ใช้ได้เลย (ไม่แตะ Engine/backtest)
- รองรับ API key แบบ Self-generated (Ed25519/RSA): ใส่ PEM private key ใน `*_API_SECRET` ได้เลย (ccxt ตรวจจับอัตโนมัติ) พร้อมคำแนะนำใน `docs/SECURITY.md` และตัวอย่าง `.env.example`
- **BrainAI walk-forward split controls**: เพิ่ม purge gap ระหว่าง train/test และ embargo gap ระหว่าง test windows พร้อม validation และ regression tests; ยังต้องใช้ purge horizon ให้ตรงกับ label horizon และทดสอบ locked market holdout.
- **BrainAI weighted voting and split-conformal intervals**: รองรับ inverse-validation-MAE tree weights และ finite-sample residual prediction intervals; default ensemble ยังคง equal weights เพื่อ backward compatibility และ confidence score ยังไม่ใช่ calibrated probability.
- Venue abstraction (`bot/venues.py`): รองรับ `binance` และ `binanceus` แยก key prefix/DB suffix; `binanceth` ถูกปฏิเสธพร้อมเหตุผล (ccxt ไม่มีคลาส, TH ใช้ `/api/v1`)
- เอกสารครบชุดใน `docs/` (สถาปัตยกรรม, การตั้งค่า, ความเสี่ยง, กลยุทธ์, runbook, **ความพร้อม production**, ความปลอดภัย, อ้างอิงคำสั่ง, การพัฒนา, แก้ปัญหา) และ `AGENTS.md`
- `Makefile`: setup, quality gates (`check`, `ci`), trading, รันเบื้องหลังด้วย tmux, backup/restore, Docker, ตรวจเอกสาร/ความลับ
- คำสั่ง `run.py health`, `run.py resume`, `run.py backup`
- Kill switch `risk.max_drawdown_halt_pct` (หยุดเปิดไม้เมื่อพอร์ตลดจากจุดสูงสุด, ปลดด้วย `resume`)
- Docker healthcheck, log rotation, `.dockerignore`, `constraints.txt` (เวอร์ชันที่ผ่านเทส), `pyproject.toml` (pytest + ruff)
- Regression tests 68 รายการ (รวม 94) — ครอบ fill reconciliation, stop reason, trailing, resume, config, dashboard, kill switch, atomic save

### Changed
- **backtest เร็วขึ้น ~5 เท่า** (35,000 แท่ง: 0.52 → 0.11 วินาทีบนเครื่องทดสอบ) — loop ใช้ array และ timestamp ที่ format ไว้ล่วงหน้าแทนการ lookup ด้วย label ทีละแท่ง; Engine ได้ค่าชุดเดิมทุกแท่ง (test `test_fast_backtest_loop_matches_reference_loop` เทียบ equity/trades กับ loop เดิมแบบตรงทุกค่า) — จำเป็นสำหรับ research gates ที่รัน backtest หลายพันครั้ง

### Removed
- **โค้ด server-side stop-loss/take-profit (OCO) จาก 889271e (PR #6)** — ไม่เคยวางออเดอร์ได้จริง: `LiveBroker.create_stop_loss_order()` เรียก `ccxt.create_order(**{"quantity": …, "stopPrice": …})` ซึ่ง ccxt ไม่รับ → `TypeError` หลัง market buy ทุกครั้ง ทำให้แถว `buy` ไม่ถูกบันทึกและได้ alert "unexpected error" ทุกครั้งที่เข้าไม้ และมีบั๊กแฝง (`cancel_order(symbol, id)` สลับ argument → `BadSymbol` ทำให้บอทหยุด, `fetch_order("", …, {"id": …})` ผิด API, ไม่จัดการเหรียญที่ stop ฝั่ง exchange lock ไว้ ซึ่งจะทำให้การขายของบอทกลายเป็น `missing`) — position ยังได้รับการป้องกันด้วย stop ฝั่งบอทเหมือนเดิม ([RISK.md](docs/RISK.md#bot-side-stops)); แนวทางที่ถูกต้องอยู่ใน [DEVELOPMENT.md](docs/DEVELOPMENT.md) หัวข้อจุดที่ควรพัฒนาต่อ

### Fixed
- Align Binance TH examples and credential documentation with the implemented `binanceth` adapter: document `BINANCETH_*` / `BINANCE_TH_*`, HMAC-only credentials, and the no-testnet real-money boundary; add alias/isolation regression tests.
- Protective-stop fills now clear the old exchange-order reference in the same SQLite transaction as the position update and trade event. If booking fails, the engine reloads durable state so the next tick/restart can reconcile the original client order ID without a duplicate sell. A still-open stop with a partial fill is cancelled and reconciled before re-protecting the remainder.
- Binance TH precision now uses `Decimal` step quantization with `ROUND_DOWN`; increments such as `0.005`, `0.05`, `0.25` and `1` no longer rely on `log10`/binary-float formatting. Added offline regression coverage.
- **`trailing_stop_type: atr` ไม่เคย trail** — config รับค่าได้ แต่ `Engine.on_price()` ไม่เคยส่งค่า ATR ให้ `update_trailing()` stop จึงไม่ขยับเลย → backtest และ live ส่ง ATR ของแท่งที่ปิดแล้วล่าสุด (ไม่มี look-ahead) และ live ดึงประวัติอย่างน้อย 3 × คาบของ ATR (regression tests)
- **Docker: บอทเริ่มไม่ได้อีกเลยหลัง container ถูกสร้างใหม่** — `Runner` ไม่เคยปลด lock ของ DB และ lock จำ hostname ซึ่งเปลี่ยนทุกครั้งที่ container ถูกสร้างใหม่ (`make up` หลัง rebuild) → `LockError` วนไม่จบ → ปลด lock ตอนจบ, ตั้ง `hostname` คงที่ใน compose และ lock จาก **รอบบูตก่อน** ถือว่าค้าง (กัน PID ถูกใช้ซ้ำหลังรีบูตทำให้เริ่มไม่ได้)
- **ข้อความ Telegram สุดท้ายก่อนปิดมักหาย** (`⛔ STOPPED - fatal error`, `bot stopped`) — ส่งบน daemon thread ที่ตายพร้อมโปรเซส → `Notifier.flush()` รอส่งให้เสร็จสูงสุด 10 วินาที
- บอทตัวที่สองบน DB เดียวกันจบด้วย traceback → ข้อความ `database in use by another bot instance` และ exit 2 (supervisor ไม่ restart วน)
- **`make public-data` เขียนข้อมูลเกินช่วงที่ขอ** — เดือนที่จบแล้วถูกโหลดเป็น monthly archive ทั้งเดือน และเขียนทุกแถวลง CSV (ขอ `START=2025-01-20` ได้ข้อมูลตั้งแต่ 2025-01-01) → ตัดเหลือ [START 00:00 UTC, END+1 วัน) ก่อนเขียน (regression test) — สำคัญกับ walk-forward/holdout ที่อ้างช่วงวันที่
- **CI บน `main` ไม่เคยผ่าน** (run 45842563186 ล้มที่ mypy: `No module named mypy` และ docs/secrets/pytest ถูกข้าม) → เพิ่ม mypy ใน `requirements-dev.txt`, ล็อก mypy/ruff ใน `constraints.txt`, แก้ type error ใน `bot/backtest.py`, `make ci` รัน `format-check` + `typecheck` ชุดเดียวกับ GitHub Actions และ workflow ใช้ `permissions: contents: read`
- **halt ที่เกิดนอก `on_signal` (เช่นตอน restore) ไม่ถูกบันทึกทันที** — `Engine._halt()` เซฟโดยไม่ mark dirty จึงรอถึงแท่งใหม่ และหายถ้าโปรเซสตายก่อน → mark dirty ก่อนเซฟ (regression test)
- **ความเข้ากันได้ของสถานะหลังถอด OCO**: position ที่บันทึกโดย 889271e มี field `stop_order_id`/`take_order_id` → `Position.from_state()` ข้าม field ที่ไม่รู้จักซึ่งเป็น `null` (โหลดได้ตามปกติ); ถ้ามีค่า (order ฝั่ง exchange ที่เวอร์ชันนี้ไม่ได้จัดการ และอาจ lock เหรียญไว้) จะ halt การเปิดไม้ใหม่ให้คนตรวจ open orders ก่อน `resume`
- **ออเดอร์ที่ fill แล้วหายเมื่อเน็ตหลุดหลังส่งคำสั่ง** → ค้นหาด้วย client order id; ถ้ายืนยันไม่ได้ halt + แจ้งเตือน
- **ยืนยัน fill เร็วเกินไปจาก partial fill** → `_settle` รอจนส่วนต่าง balance ตรงกับจำนวนที่ออเดอร์รายงาน
- **live stop ถูกบันทึกเป็น `stop_gap` ทุกครั้ง** → ส่ง `open_=None` จาก runner ให้เหตุผลเป็น `stop_loss`/`trailing_stop` ตามความจริง
- **backtest trailing stop มองดีเกินจริง** → เมื่อเลื่อน stop ด้วย high แล้วเช็คซ้ำกับ low ของแท่งเดียวกัน
- **sell ที่ fill แต่ผลหายแล้วถูกทิ้งเป็น `missing`** → เก็บ client order id และคืนค่า fill/PnL ก่อนลองขายใหม่
- **resume ถูกลบก่อนเซฟสถานะ** → ลบคำขอหลังบันทึก transaction สำเร็จ
- **สัญญาณ/sizing ใช้ราคาเปิดใน backtest ทำให้ kill switch ไม่ตรงกราฟ** → แยก `mark_price` (ราคาปิด) ออกจากราคาส่งคำสั่ง
- **ขนาดไม้ live ใช้ quote ทั้งหมด** → กัน 1% fee headroom
- **เหรียญ base ค้างในกระเป๋าโดยไม่มี position** → halt การเปิดไม้ใหม่และแจ้งเตือนตอน restore
- **ราคา stale ยังเปิดไม้ได้** → ข้ามสัญญาณและไม่ consume แท่งเมื่อ timestamp เก่าเกิน `max(3 × poll_seconds, 90)` (ยังเช็ค stop ต่อ)
- **จำนวนเหรียญไม่ตรงกับ position ที่ track** → halt แทนการเทรดบนขนาดไม้ที่ผิด (`quantity mismatch`, เทียบด้วย tolerance 1%)
- ใช้ข้อมูลจากออเดอร์เมื่ออ่าน balance หลัง fill ไม่ได้
- ไม้ dust ทำให้ขายล้มเหลวทุก 30 วินาทีไม่รู้จบ → เลิกติดตามพร้อมแจ้งเตือน
- Exception ที่ไม่คาดคิดทำให้ลูปตาย (stop ของไม้ที่เปิดไม่ทำงาน) → ลูปทนทาน; error ด้าน auth หยุดบอทอย่างปลอดภัย (exit 3)
- สถานะ position/balances บันทึกแยก transaction → บันทึกแบบ atomic; trailing stop บันทึกทันที
- Dashboard ที่บอกว่า "อ่านอย่างเดียว" เปิด DB แบบเขียนได้ → เปิดแบบ `mode=ro`
- Telegram ถูกส่งข้อความ error ซ้ำทุกรอบ → กรองข้อความซ้ำ 15 นาที
- Config section ว่างทำให้ crash, ค่าผิด/ชื่อ key สะกดผิดไม่ถูกตรวจ → validate พร้อมข้อความชัดเจน
- Permission: `.env` 755 → 600, โฟลเดอร์ 777 → 755; `.gitignore` ไม่ครอบคลุม `.venv/` และ `*.db`

### Security
- **Fail-closed ผลลัพธ์ออเดอร์** (port pattern จาก zksato, MIT): error ที่ไม่ใช่ rejection แน่นอน → ค้นหาด้วย client order id; ถ้ายังไม่แน่ใจ halt แทนการ retry แบบบอด
- `bot/errors.py`: แยกประเภท error (transient/rate_limited/auth/rejected/unknown) พร้อม retry policy — rate limit เคารพ `retry-after`, rejection ไม่เพิ่ม backoff
- Dashboard ไม่ log query string (กัน `DASHBOARD_TOKEN` รั่วผ่าน log บอท); Docker dashboard ได้เฉพาะ `DASHBOARD_TOKEN`
- Config ปฏิเสธ key ที่สะกดผิดทุก section, parse boolean แบบเข้มงวด, ปฏิเสธ `..` ใน `db_path`, และรายงาน type ผิดเป็น `config error` (exit 2)
- `check_secrets.py` ตรวจ git history ด้วย; `check_docs.py` เข้าใจ anchor ที่ซ้ำกัน; `Makefile` ส่งค่า path ผ่าน argv/env แทนการฝังในโค้ด Python; Telegram dedup จำกัดจำนวนข้อความที่ track
- ตรวจประตูเงินจริงซ้ำใน `Runner.run()` (defense in depth)
- ไม่ log URL ของ Telegram (มี token)
- Container รันด้วย uid 1000 คงที่

## [0.1.0] — baseline (commit `fa494cb`)

- Backtest / paper / live (testnet + เงินจริง) ด้วย ccxt, กลยุทธ์ `ema_cross` และ `rsi_reversion`
- Risk: sizing ตามความเสี่ยง, SL/TP/trailing, daily loss limit, จำกัดไม้ต่อวัน, cooldown
- SQLite state, Telegram, web dashboard แบบ read-only, Docker Compose
