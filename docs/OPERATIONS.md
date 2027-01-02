# คู่มือการรันและดูแลระบบ (Runbook)

## เส้นทางสู่เงินจริง

```mermaid
flowchart LR
    A[backtest\nหลายช่วง/หลายเหรียญ] --> B[paper\n≥ 1–2 สัปดาห์] --> C[testnet\n≥ 1 สัปดาห์] --> D[เงินจริง\nจำนวนน้อย]
```

ข้ามขั้นไม่ได้ — ถ้าขั้นไหนผลแย่หรือมี error ให้ย้อนกลับไปแก้ก่อน (checklist ใน [RISK.md](RISK.md#pre-live-checklist))

## ติดตั้งครั้งแรก

```bash
cd ~/binance-bot
make setup        # .venv + deps (ล็อกเวอร์ชันด้วย constraints.txt) + config.yaml/.env + permissions
make doctor       # ตรวจสภาพแวดล้อม
make check        # lint + tests ต้องผ่าน
```

## วิธีรัน

| วิธี | คำสั่ง | เหมาะกับ |
|---|---|---|
| Foreground | `make paper` / `make live` | ทดลอง ดู log สด (Ctrl+C หยุด) |
| เบื้องหลังด้วย tmux | `make start MODE=paper` | WSL/เครื่องส่วนตัว — ไม่ตายเมื่อปิด SSH |
| systemd user service | `make service-install MODE=paper` | **24/7 บน Linux/WSL2** — เริ่มเองหลังรีบูต, restart เมื่อ crash, watchdog จับลูปค้าง ([ด้านล่าง](#systemd)) |
| Docker Compose | `make up` | 24/7 บน VPS — รีสตาร์ทอัตโนมัติ + healthcheck |

### tmux (`make start`)

```bash
make start MODE=paper        # เริ่ม session binance-bot-paper, log → logs/paper.log
make ps                      # session ที่รันอยู่
make logs MODE=paper         # tail log
make attach MODE=paper       # เข้า session (ออก: Ctrl+B แล้ว D)
make health MODE=paper       # exit 0 = heartbeat ปกติ
make stop MODE=paper         # ส่ง Ctrl+C → บอทบันทึกสถานะแล้วปิด (รอสูงสุด 30 วินาที)
make restart MODE=paper
```

- `make start` ไม่ยอมเริ่มซ้ำถ้า session ยังอยู่ และไม่รองรับเงินจริง (ใช้ `make live-real` แบบ foreground หรือ Docker)
- tmux ไม่รอดการรีบูตเครื่อง/`wsl --shutdown` — หลังรีบูตต้อง `make start` ใหม่ (สถานะเดิมใน DB ยังอยู่)

<a id="systemd"></a>
### systemd user service (`make service-install`) — แนะนำสำหรับ 24/7

```bash
make service-install MODE=paper   # ติดตั้ง ~/.config/systemd/user/binance-bot@.service แล้ว enable + start
make service-status MODE=paper    # สถานะ (active/failed, PID, สถานะล่าสุด)
make service-logs MODE=paper      # journalctl -f (log เป็น JSON)
make health MODE=paper            # heartbeat ใน DB ยังสดอยู่ไหม
make service-stop MODE=paper      # SIGTERM → บันทึกสถานะแล้วปิด (เหมือน make stop) — ยัง enable อยู่ เริ่มเองรอบบูตถัดไป
make service-uninstall MODE=paper # หยุด + disable
sudo loginctl enable-linger $USER # ครั้งเดียว: ให้ user service รันต่อแม้ไม่ได้ login / ปิด terminal
```

Unit ([`deploy/systemd/binance-bot@.service`](../deploy/systemd/binance-bot@.service)) ทำงานแบบนี้:

| เหตุการณ์ | พฤติกรรม |
|---|---|
| crash / exception ที่ไม่คาดคิดจนโปรเซสตาย | restart อัตโนมัติทุก 30 วินาที ไม่จำกัดจำนวนครั้ง (ทนเน็ต/exchange ล่มนานๆ) |
| ลูปค้าง (เช่น network call ไม่ timeout) | บอทส่ง watchdog ping ให้ systemd ตลอดแม้ช่วงรอ ถ้าเงียบเกิน 5 นาที systemd kill แล้ว restart — ตอนเริ่มใหม่ `restore()` เทียบกระเป๋ากับ position ที่บันทึกไว้ก่อนเทรดต่อ |
| exit 2 (config ผิด, ประตู live ไม่ผ่าน, DB ถูกบอทอีกตัวใช้อยู่) / exit 3 (API key ใช้ไม่ได้, บัญชีถูกระงับ) | **ไม่ restart** — การรันซ้ำไม่ช่วย ให้คนแก้ (Telegram แจ้งแล้ว) |
| `systemctl stop` / รีบูต | SIGTERM → บันทึกสถานะ → ส่งข้อความ `bot stopped` (รอส่งให้เสร็จสูงสุด 10 วินาที) → ปลด lock ของ DB |

- `MODE=live` = testnet ตาม `exchange.testnet: true` — service **ไม่มีทางใช้เงินจริง** เพราะไม่ส่ง `--real-money` (ถ้า `testnet: false` บอทจะปฏิเสธด้วย exit 2 และ unit หยุดอยู่)
- ห้ามรันโหมดเดียวกันซ้อนกันหลายวิธี: `service-install` ปฏิเสธถ้ามีบอทโหมดนั้นรันอยู่ใน tmux/Docker และบอทตัวที่สองจะได้ `database in use by another bot instance` (exit 2)
- อัปเดตโค้ด: `make service-stop` → `git pull` → `make install` → `make ci` → `make service-install` (เขียน unit ใหม่และเริ่ม)

**WSL2** (Windows 11) — ต้องให้ systemd และ distro ทำงานตลอด ตาม [เอกสาร Microsoft](https://learn.microsoft.com/windows/wsl/wsl-config):

1. เปิด systemd: ใน WSL แก้ `/etc/wsl.conf` (ด้วย `sudo`) ให้มี

   ```ini
   [boot]
   systemd=true
   ```

2. กัน distro ดับเองเมื่อไม่มี terminal เปิด: ใน Windows แก้ `%UserProfile%\.wslconfig`

   ```ini
   [general]
   instanceIdleTimeout=-1
   ```

   (`-1` = ปิดการ shutdown อัตโนมัติของ distro; ค่าเริ่มต้นคือ 15,000 ms) แล้ว `wsl --shutdown` รอราว 8 วินาที เปิด WSL ใหม่ให้ค่ามีผล — ถ้า VM ยังดับเองให้ดูค่า `vmIdleTimeout` ใน section `[wsl2]` ด้วย
3. ให้ WSL เริ่มเองหลัง Windows บูต: สร้างงานใน Task Scheduler ที่ trigger ตอน log on/startup รัน `wsl.exe -d <distro> --exec /bin/true` — systemd + linger จะเริ่ม service ให้เอง
4. ปิด sleep/hibernate ของ Windows ตอนเสียบไฟ และตั้ง Active hours ของ Windows Update — หลัง Windows รีบูต งานในข้อ 3 จะพาบอทกลับมา
5. ตรวจ: ปิดทุก terminal รอ 1–2 นาที แล้ว `make service-status` จากอีก session ต้องยัง `active (running)`

> เครื่องที่บ้านยังมีความเสี่ยงไฟดับ/เน็ตหลุด และ IP บ้านอาจเปลี่ยนจน IP whitelist ของ API key ใช้ไม่ได้ (exit 3) — สำหรับเงินจริงพิจารณา VPS ที่มี IP คงที่ และ **stop ฝั่งบอททำงานเฉพาะตอนบอทรันอยู่** เสมอ ([RISK.md](RISK.md#bot-side-stops)) — stop บน Binance ต้องเปิด [`exchange.protective_stop`](#protective-stop)

### Docker Compose (`make up`)

```bash
make up                  # สร้าง data/ ให้ แล้ว build + up bot (paper) + dashboard
make up MODE=live        # บอทโหมด live (testnet ตาม config)
make dps         # สถานะ + healthcheck (bot ใช้ run.py health, dashboard ใช้ /healthz)
make dlogs
make down        # หยุด (data/ ไม่ถูกลบ)
```

- โหมด: `make up MODE=live` (ตั้ง `BOT_MODE` ให้ compose ทั้ง command และ healthcheck) — เงินจริงผ่าน compose ไม่รองรับ (ไม่มี `--real-money`)
- dashboard ใน Docker ต้องตั้ง `DASHBOARD_TOKEN` ใน `.env` และเปิดที่ `http://localhost:8080/?token=<ค่า>`
- log ถูกหมุนเวียนอัตโนมัติ (10 MB × 5 ไฟล์ต่อ service)
- `restart: unless-stopped` restart เมื่อโปรเซสตายเท่านั้น — Docker Compose **ไม่ restart container ที่ `unhealthy`** (เช่นลูปค้างแต่โปรเซสยังอยู่) และ restart แม้ exit 2/3 ซึ่ง restart ไม่ช่วย ถ้าต้องการ watchdog ให้ใช้ systemd ด้านบน
- container ของบอทมี `hostname` คงที่ (`binance-bot-<mode>`) เพราะ lock ของ DB จำ host ไว้ — container ที่ถูกสร้างใหม่ (`make up` หลัง rebuild) จึงยังเริ่มได้

### Dashboard

```bash
make dashboard                        # http://localhost:8080 (เฉพาะเครื่องนี้)
make dashboard HOST=0.0.0.0           # ต้องมี DASHBOARD_TOKEN
```

เข้าจากเครื่องอื่นอย่างปลอดภัย: ใช้ SSH tunnel แทนการเปิดพอร์ต เช่น
`ssh -N -L 8080:127.0.0.1:8080 -p 2223 cvsz@<host>` แล้วเปิด http://localhost:8080 บนเครื่องตัวเอง

## งานประจำ

| ความถี่ | งาน | คำสั่ง |
|---|---|---|
| ทุกวัน | ดูสถานะ, ไม้ที่เปิด, halt | `make status MODE=…` หรือ dashboard |
| ทุกวัน | ดู error ใน log | `make errors` |
| ทุกสัปดาห์ | Backup DB | `make backup` (ปลอดภัยแม้บอทรันอยู่) |
| ทุกสัปดาห์ | เทียบผล paper/live กับ backtest ช่วงเดียวกัน | `make backtest DAYS=7` |
| เมื่ออัปเดตโค้ด | หยุด → อัปเดต → `make ci` → เริ่ม | ดูด้านล่าง |

### Monitoring อัตโนมัติ

`run.py health` คืน exit 0 เมื่อ heartbeat ใหม่กว่า `max(3 × poll_seconds, 90)` วินาที ใช้กับ cron ได้:

```cron
*/5 * * * * cd ~/binance-bot && .venv/bin/python run.py health --mode live >/dev/null || echo "binance-bot unhealthy" | mail -s alert you@example.com
```

### อัปเดตโค้ด

```bash
make backup
make stop MODE=live
git pull                       # หรือ merge branch
make install                   # ติดตั้ง deps ใหม่ถ้า requirements เปลี่ยน
make ci
make start MODE=live
make health MODE=live
```

สถานะ (ไม้ที่เปิด, risk state) อยู่ใน DB และถูกโหลดกลับเมื่อเริ่มใหม่ — ไม้ที่เปิดอยู่จะถูกดูแลต่อทันที

<a id="protective-stop"></a>
## Stop สำรองบน exchange (`exchange.protective_stop`)

ปิดไว้เป็นค่าเริ่มต้น หลักการและข้อจำกัดอยู่ใน [RISK.md](RISK.md#protective-stop) — **ต้องผ่าน checklist นี้บน Spot Testnet ก่อนเปิดกับเงินจริง** (จดผล PASS/FAIL ทีละข้อ):

1. **เปิดใช้**: `config.yaml` → `exchange.testnet: true`, `exchange.protective_stop: true` แล้วเริ่ม live (`make service-install MODE=live` หรือ `make start MODE=live`)
2. **วางหลังซื้อ**: เมื่อได้ Telegram `BUY` → ที่ [testnet.binance.vision](https://testnet.binance.vision) → Open Orders มีออเดอร์ขาย `STOP_LOSS` **หนึ่งรายการ**, client order id ขึ้นต้น `bbp`, จำนวน ≈ ขนาดไม้, stop price ≈ `SL` ใน Telegram × (1 − buffer%) — `make status MODE=live` แสดง `protective_order_id` ตรงกัน
3. **รีสตาร์ทขณะ stop ค้าง**: หยุดแล้วเริ่มบอทใหม่ → ไม่มี `missing from wallet`/`quantity mismatch`/halt และยังมี stop ตัวเดิมตัวเดียว (ไม่ซ้ำ)
4. **บอทขายเอง** (signal/TP/stop ของบอท): Order History มี stop สถานะ `CANCELED` **ก่อน** market sell, trades มี sell แถวเดียว, ไม่เหลือออเดอร์ `bbp` ค้าง
5. **stop ทำงานขณะบอทดับ**: ตั้ง `risk.stop_loss_pct` แคบ (เช่น `0.3`) และ `exchange.protective_stop_buffer_pct: 0` บน testnet, รอเข้าไม้, หยุดบอท, รอจน Order History แสดง stop `FILLED`, เริ่มบอท → Telegram `SELL … (exchange_stop)`, ไม่มี market sell ซ้ำ, `make status` ไม่มี position — คืนค่า config เดิมหลังทดสอบ
6. **ถูกยกเลิกนอกบอท**: ยกเลิก stop ด้วยมือขณะบอทรัน → ภายในรอบ poll ถัดไปได้แจ้งเตือน `protective stop canceled - placing it again` และมี `bbp` ตัวใหม่
7. **ปิด feature**: ตั้ง `protective_stop: false` แล้วรีสตาร์ทขณะมี stop ค้าง → stop ถูกยกเลิก และบอทยังดูแลไม้ต่อด้วย stop ฝั่งบอท

ผ่านครบแล้วจึงค่อยใช้กับเงินจริง (เริ่มจากจำนวนน้อย) — ถ้าข้อไหน FAIL ให้ปิด feature และแจ้งรายละเอียดจาก `make service-logs MODE=live`

ขายเองด้วยมือขณะเปิด feature: **หยุดบอทก่อน** (ไม่งั้นบอทจะวาง stop ใหม่) แล้วยกเลิกออเดอร์ `bbp…` ใน Open Orders (เหรียญถูก lock อยู่) จึงขายได้

## เหตุการณ์ฉุกเฉิน

### บอทแจ้ง `⛔ HALTED … order state unknown`

1. เปิด Binance → Orders → Order History และ Spot Wallet
2. ถ้ามีออเดอร์ซื้อที่ fill แล้วแต่บอทไม่รู้: ตัดสินใจเองว่าจะขายด้วยมือหรือถือไว้ (บอทจะไม่ดูแลเหรียญนั้น)
3. ถ้าเป็นออเดอร์ขาย: บอทเก็บ client order id ไว้ และในรอบถัดไปจะค้นหาออเดอร์ก่อนส่งขายซ้ำ — ถ้าขายไปแล้วจริงจะบันทึก sell/PnL ให้ครบ แทนที่จะทิ้งไม้แบบ `missing`
4. เมื่อบัญชีสอดคล้องแล้ว: `make resume MODE=live`

### บอทแจ้ง `⛔ HALTED … untracked … in wallet (no position/stop)`

ตอนเริ่มต้นบอทพบเหรียญ base ในกระเป๋า แต่ไม่มี position บันทึกอยู่ (ซื้อแล้ว fill แต่สถานะยังไม่เซฟ / crash) — เหรียญส่วนนี้ **ไม่มี stop** และบอทจะหยุดเปิดไม้ใหม่

1. เปิด Binance → Spot Wallet เช็คยอดเหรียญนั้น
2. ตัดสินใจเอง: ขายด้วยมือ หรือรับเป็นไม้ที่บอทจะต้องดูแล (ถ้าต้องการให้บอทดูแล ต้องป้อนสถานะไม้เข้าระบบเอง — ปัจจุบันไม่มี CLI สำหรับทำเรื่องนี้)
3. เมื่อยอดในกระเป๋าสอดคล้องกับ position ที่บอทรู้จักแล้ว: `make resume MODE=…`

### บอทแจ้ง `⛔ max drawdown …`

พอร์ตลดจากจุดสูงสุดเกินกำหนด — ทบทวนกลยุทธ์/ตลาดก่อน ถ้าตัดสินใจไปต่อ: `make resume MODE=…`

### บอทหยุดเองด้วย `STOPPED - fatal error` (exit code 3)

API key ผิด/หมดอายุ/ถูกจำกัดสิทธิ์/IP ไม่อยู่ใน whitelist หรือ symbol ผิด — แก้ `.env`/`config.yaml` แล้วเริ่มใหม่ **ถ้ามีไม้เปิดอยู่ stop ไม่ทำงานระหว่างที่บอทหยุด** ให้ดูแลเองบน Binance (ยกเว้นเปิด [`exchange.protective_stop`](#protective-stop) ซึ่ง stop บน Binance ยังทำงาน)

### ต้องการหยุดทุกอย่างทันที (kill switch ด้วยมือ)

```bash
make stop MODE=live            # หรือ make down สำหรับ Docker
```

ไม้ที่เปิดอยู่ยังค้างบน Binance — ขายเองบนแอป/เว็บ Binance ถ้าต้องการปิดสถานะ (ถ้าเปิด `exchange.protective_stop`: ยกเลิกออเดอร์ `bbp…` ก่อน เพราะเหรียญถูก lock) เมื่อเริ่มบอทใหม่ บอทจะเห็นว่าเหรียญหายไปและเลิกติดตามไม้นั้น

### เครื่องดับ/รีบูต

- systemd: กลับมาเองหลังบูต (ต้อง `enable-linger`; WSL ต้องตั้งตามหัวข้อ [systemd](#systemd)) — lock ของ DB จากรอบบูตก่อนถูกถือว่าค้างและถูกเอาคืนอัตโนมัติ
- Docker: กลับมาเองเมื่อ Docker daemon เริ่ม
- tmux: `make start MODE=…` ใหม่ แล้ว `make status` ตรวจไม้ที่เปิด

## SQLite schema migrations

ฐานข้อมูล SQLite มี schema version แยกจาก application version และจะตรวจ/ย้าย schema ตอนเปิด Store ในโหมดเขียน:

- Migration chain ต้องต่อเนื่องและเลขเวอร์ชันต้องเพิ่มขึ้น; schema ที่ใหม่กว่า binary ปัจจุบันจะถูกปฏิเสธแบบ fail-closed
- DDL/DML ของ migration และการบันทึก schema version ทำใน transaction เดียว; เมื่อ statement ใดล้มเหลวจะ rollback ทั้งชุด
- ฐานข้อมูล legacy ที่ไม่มี version table จะถูกตรวจ schema เดิมและย้ายแบบรักษาข้อมูล; migration ไม่ได้ลบ trade/state/equity history
- constructor ที่ migration ล้มเหลวต้องปิด connection และปลด process lock เพื่อให้ operator แก้ไข/กู้คืนได้
- rollback_to() ใช้ได้เฉพาะ migration ที่มี rollback SQL; migration ที่ไม่มี rollback จะปฏิเสธ ไม่พยายามย้อน schema แบบเดา

ก่อน deploy migration บนข้อมูลจริง: หยุด writer, ทำ make backup, ตรวจ backup ด้วย PRAGMA integrity_check, ทดสอบ restore ลงสำเนาแยก, แล้วจึงเปิดเวอร์ชันใหม่ การทดสอบอัตโนมัติไม่ทดแทนการ restore drill บน environment จริง

## Backup และกู้คืน

```bash
make backup                                   # → backups/bot.<mode>.<YYYYMMDD-HHMMSS>.db
make backups                                  # รายการ backup
make stop MODE=paper
make restore MODE=paper FILE=backups/bot.paper.20261118-153348.db
make start MODE=paper
```

`make restore` ปฏิเสธถ้าบอทยังรันอยู่ และย้าย DB เดิม (รวม `-wal`/`-shm`) ไปเก็บที่ `backups/pre-restore-<ts>/` ก่อนกู้คืน — ย้อนกลับได้เสมอ

> ไฟล์ backup มีประวัติเทรดและยอดเงิน — เก็บในที่ปลอดภัย (ไม่มี API key อยู่ใน DB)

## รีเซ็ต paper trading

```bash
make stop MODE=paper
make reset-paper        # ย้าย DB paper ไป backups/paper-reset-<ts>/ (ไม่ลบ)
make start MODE=paper   # เริ่มด้วยเงิน paper.starting_quote
```
