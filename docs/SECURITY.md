# ความปลอดภัย

## สิ่งที่ต้องปกป้อง

| ทรัพย์สิน | ความเสี่ยง | การป้องกันในระบบ |
|---|---|---|
| Binance API key/secret | ถูกขโมยไปเทรดหรือถอนเงิน | อยู่ใน `.env` เท่านั้น (gitignored, dockerignored, `chmod 600`), ไม่เคยถูก log หรือแสดงโดย `make doctor` |
| เงินในบัญชี | บั๊ก/การตั้งค่าผิดทำให้เทรดเงินจริงโดยไม่ตั้งใจ | ประตูความปลอดภัยหลายชั้น (ด้านล่าง), kill switch, testnet เป็นค่าเริ่มต้น |
| Telegram bot token | ปลอมข้อความ/อ่านแชท | อยู่ใน `.env`, ไม่ log URL ที่มี token เมื่อส่งไม่สำเร็จ |
| ประวัติเทรด/ยอดเงิน (`data/*.db`, `backups/`) | ข้อมูลการเงินรั่ว | gitignored, dashboard อ่านอย่างเดียวและต้องใช้ token เมื่อเปิดนอกเครื่อง |

## API key ของ Binance

ตั้งค่าบน Binance (API Management):

- ✅ **Enable Reading** และ **Enable Spot & Margin Trading** เท่านั้น
- ❌ **ปิด Enable Withdrawals** — บอทไม่ต้องใช้ ถ้า key รั่วก็ถอนเงินไม่ได้
- ❌ ปิด Futures/Margin/Universal Transfer
- ✅ **Restrict access to trusted IPs** — ใส่ IP สาธารณะของเครื่องที่รันบอท
- ✅ ใช้ **sub-account** แยกสำหรับบอท และโอนเงินเข้าเท่าที่ยอมเสียได้
- 🔁 หมุนเวียน key เป็นระยะ และทันทีถ้าสงสัยว่ารั่ว (ลบ key บน Binance → สร้างใหม่ → แก้ `.env` → `make restart`)

Testnet key (https://testnet.binance.vision) แยกจาก key จริงโดยสิ้นเชิง

ถ้าเปลี่ยน `exchange.name` เป็น `binanceus` ให้ใช้ prefix `BINANCEUS_*`; ถ้าเลือก `binanceth` ให้ใช้ `BINANCETH_*` หรือ alias `BINANCE_TH_*`. ประตูความปลอดภัยตรวจ key ตาม venue ที่เลือก และ DB แยก suffix ให้โดยอัตโนมัติ. Binance TH ไม่มี testnet และ adapter รองรับ HMAC เท่านั้น

**Binance TH (`exchange.name: binanceth`)** ใช้ adapter เฉพาะ `bot/th_exchange.py` (ยิง `https://api.binance.th/api/v1` พร้อม HMAC signing) เพราะ ccxt ไม่มีคลาสรองรับ **TH ไม่มี testnet → ทุกออเดอร์เป็นเงินจริง** config จะปฏิเสธ `testnet: true` สำหรับ venue นี้ และต้องผ่านประตู `--real-money` + `BOT_CONFIRM_REAL_MONEY` เหมือน venue อื่น (ตั้งค่า `exchange.testnet: false` และใช้ `make live-real` เท่านั้น) รองรับเฉพาะ key แบบ HMAC ใน adapter นี้ (RSA/Ed25519 ยังไม่รองรับและจะ error ชัดเจน)

<a id="real-money-gates"></a>
## ประตูก่อนใช้เงินจริง

บอทจะส่งคำสั่งด้วยเงินจริงก็ต่อเมื่อผ่าน **ทุกข้อ**:

1. `exchange.testnet: false` ใน `config.yaml`
2. มี API key/secret ตาม venue: `BINANCE_*` สำหรับ `binance`, `BINANCEUS_*` สำหรับ `binanceus`, หรือ `BINANCETH_*` / `BINANCE_TH_*` สำหรับ `binanceth`
3. สั่งด้วย `--real-money` (หรือ `make live-real CONFIRM=YES_I_ACCEPT_THE_RISK`)
4. `.env` มี `BOT_CONFIRM_REAL_MONEY=YES_I_ACCEPT_THE_RISK`

ตรวจทั้งใน `run.py` (ก่อนสร้าง Runner) และใน `Runner.run()` อีกชั้น — ขาดข้อใดบอทไม่เริ่ม (exit code 2) ส่วน `make start` (tmux) ไม่รองรับเงินจริงโดยตั้งใจ

<a id="api-key-types"></a>
## ประเภท API key: System generated vs Self-generated

Binance มี 2 แบบ และ **บอทนี้รองรับทั้งคู่โดยไม่ต้องแก้โค้ด** (ccxt ตรวจจับจากเนื้อหาของ `secret`):

| แบบ | สิ่งที่ใส่ใน `.env` | ccxt ใช้ |
|---|---|---|
| **System generated** (HMAC) | `BINANCE_API_KEY` + `BINANCE_API_SECRET` (secret ที่ Binance ออกให้) | `hmac(..., sha256)` |
| **Self-generated** (Ed25519 / RSA) | `BINANCE_API_KEY` + `BINANCE_API_SECRET` = **PEM private key** | ถ้า `secret` มีคำว่า `PRIVATE KEY`: ยาว > 120 ตัว = RSA, สั้นกว่า = Ed25519 (`ccxt/binance.py:12576-12582`) |

### ควรเลือกแบบไหน

- **Self-generated Ed25519 แนะนำถ้าตั้งใหม่** — private key ถูกสร้างบนเครื่องคุณและ **ไม่ถูกส่งไปเก็บที่ Binance** (Binance ได้แค่ public key) ลดความเสียหายถ้า Binance ฝั่ง server รั่ว
- **System generated HMAC ใช้ได้เลย** และเป็น path ที่บอทเทสต์ครบ — ปลอดภัยพอถ้าปิด withdrawal + IP whitelist + ใช้ sub-account

### วิธีใช้ Self-generated กับบอทนี้

1. ดาวน์โหลด/ใช้ [Binance Asymmetric Key Generator](https://github.com/binance/asymmetric-key-generator/releases) (ล่าสุด v1.1.8) หรือ CLI: `npm run generate -- -k ed25519 -o id_ed25519.tar.gz`
2. **อย่าใส่ `-p/--passphrase`** — ccxt ไม่มีทางถอดรหัส PEM ที่ encrypt ได้ (ถ้าใช้ passphrase ต้อง decrypt เองก่อนใส่ `.env`)
3. อัปโหลด **public key** (`id_ed25519.pub`) ให้ Binance ตอนสร้าง API key แบบ Self-generated
4. ใส่ **private key** (PEM) ลงใน `BINANCE_API_SECRET` แบบมีขึ้นบรรทัดจริงใน quote (ดูตัวอย่างใน `.env.example`) — `python-dotenv` อ่าน multiline quote ได้ อย่าเขียน `\n` เป็นตัวอักษร
5. `make perms` (`.env` ต้อง 600) → `make doctor` → เทสต์ testnet ก่อนเสมอ

PEM key ใช้ได้กับ adapter ccxt ของ `binance` และ `binanceus`; Binance TH เป็น custom adapter ที่รับ HMAC เท่านั้นและไม่มี testnet. ประตูเงินจริง 4 ชั้นยังเหมือนเดิมทุกประการ (ดู [real-money gates](#real-money-gates))

## ไฟล์และ permission

| ไฟล์ | Permission | ตั้งด้วย |
|---|---|---|
| `.env` | `600` | `make perms` |
| โฟลเดอร์โปรเจกต์ | `755` (ห้าม `777`) | `make perms` |
| `config.yaml` | `644` | `make perms` |

`.gitignore` และ `.dockerignore` กัน `.env`, `.env.*` (ยกเว้น `.env.example`), `config.yaml`, `data/`, `backups/`, `logs/`, `.venv/` — Docker image ไม่มี `.env` ข้างใน (ส่งเข้าตอนรันด้วย `env_file`)

ตรวจก่อน commit ทุกครั้ง: `git status` ต้องไม่มี `.env` หรือ `config.yaml`

## Dashboard

- **อ่านอย่างเดียว**: เปิด SQLite ด้วย `mode=ro` ไม่มี endpoint ที่ส่งคำสั่งเทรดหรือแก้สถานะ
- **bind `0.0.0.0` เป็นค่าเริ่มต้น**; bind ที่อื่นต้องมี `DASHBOARD_TOKEN` ไม่งั้นไม่ยอมเริ่ม
- Token เทียบด้วย `hmac.compare_digest` (กัน timing attack) รับทาง header `X-Dashboard-Token` หรือ query `?token=` (แนะนำ header เพื่อไม่ให้ token ติด history)
- บอทเขียน log เฉพาะ path ของ request และซ่อน `token=…` ในข้อความอื่น → token ไม่รั่วผ่าน log ของบอทเอง (อย่างไรก็ตาม proxy/docs อื่นยังอาจเก็บ URL ได้)
- Header ความปลอดภัย: CSP (`default-src 'self'`; อนุญาต `unsafe-inline` เฉพาะ `<style>`/`<script>` ที่เป็นไฟล์ของบอทเอง), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`
- **ไม่มี HTTPS ในตัว** — token ใน URL อาจติดใน history/log ของ proxy → เข้าจากนอกเครื่องผ่าน **SSH tunnel** หรือ **Cloudflare Tunnel + Access** เท่านั้น อย่าเปิดพอร์ตตรงสู่อินเทอร์เน็ต
- Docker: container `dashboard` ได้เฉพาะ `DASHBOARD_TOKEN` (ไม่ได้ `.env` ทั้งไฟล์) จึงไม่มี API key จริงอยู่ใน container ที่หันสู่อินเทอร์เน็ต
- Docker เผยพอร์ต `0.0.0.0:8080` (ต้องตั้ง `DASHBOARD_TOKEN`)
- `/healthz` ไม่ต้องใช้ token (ไม่มีข้อมูลภายใน)

<a id="fail-closed-order-outcomes"></a>
## ผลลัพธ์ออเดอร์ที่ไม่แน่นอน (fail-closed)

port pattern จากโปรเจกต์ [zksato](https://github.com/cvsz/zksato) (MIT, owner เดียวกัน): ทุกครั้งที่ส่งออเดอร์แล้วได้ error ที่ **ไม่ใช่ rejection ที่แน่นอน** (auth/symbol/insufficient funds/invalid order) บอทจะถือว่าผลไม่แน่นอนเสมอ — error แบบ exchange ขัดข้องหรือไม่รู้จักก็รวมอยู่ด้วย

ลำดับการจัดการ (`bot/broker.py::_submit`):

1. ส่งออเดอร์พร้อม `clientOrderId`
2. ถ้า error ที่ทราบแน่ว่าไม่ได้ส่ง (auth/symbol/invalid/insufficient) → ไม่ halt หรือ lookup (เป็น BrokerError หรือ fatal ตามประเภท)
3. ถ้า error อื่น → ค้นหาออเดอร์ด้วย `clientOrderId` สูงสุด 3 ครั้ง
4. พบออเดอร์ → ใช้ข้อมูลจริงจาก exchange; ไม่พบและยืนยันได้ว่าส่งไม่สำเร็จ → `BrokerError` (ไม่ทำอะไรต่อ); ยังไม่แน่ใจ → `OrderStateUnknown` → **halt การเปิดไม้ใหม่** + แจ้งเตือน

กฎนี้กันไม่ให้บอทส่งคำสั่งซ้ำแบบบอดหลังเน็ตหลุดหรือ exchange ตอบ error แปลกๆ (duplicate order / ไม้ไร้ stop)

## Supply chain

- `make secrets-check` ตรวจทั้งไฟล์ปัจจุบัน **และ git history** (key ที่เคย commit แล้วลบไปก็ยัง fail) — ยังควรใช้ secret scanner เฉพาะทางควบคู่กัน ไม่ใช่หลักฐานว่าหมดความเสี่ยง
- Dependency มีเพดานเวอร์ชันใน `requirements.txt` และล็อกเวอร์ชันที่ผ่านเทสใน `constraints.txt` (Docker ใช้ไฟล์นี้)
- อัปเดต dependency: ติดตั้งเวอร์ชันใหม่ใน venv → `make check` → `make lock` → review diff ของ `constraints.txt`
- Container รันด้วย user ไม่ใช่ root (`bot`, uid 1000)

## Threat model สรุป

| ภัย | ผลกระทบ | สถานะ |
|---|---|---|
| `.env` ถูก commit/แชร์ | key รั่ว | ป้องกันด้วย ignore + perms; key ปิด withdrawal + IP whitelist จำกัดความเสียหาย |
| เครื่องที่รันบอทถูกเจาะ | ผู้บุกรุกใช้ key เทรดได้ | IP whitelist ไม่ช่วยกรณีนี้ — ใช้ sub-account เงินจำกัด, ปิด withdrawal |
| Dashboard เปิดสู่อินเทอร์เน็ตโดยไม่ตั้งใจ | ข้อมูลพอร์ตรั่ว | ต้องมี token เมื่อ bind นอก localhost; อ่านอย่างเดียว |
| เน็ตหลุดหลังส่งออเดอร์ | ไม้ไม่ถูกติดตาม (ไม่มี stop) | ค้นหาออเดอร์ด้วย client order id; ไม่แน่ใจ → halt + แจ้งเตือน |
| บอทหยุดทำงาน | stop ฝั่งบอทไม่ทำงาน | healthcheck, systemd/Docker restart, แจ้งเตือน Telegram; ทางเลือก: stop สำรองบน Binance (`exchange.protective_stop`, [RISK.md](RISK.md#protective-stop)) |
| เทรดเงินจริงโดยไม่ตั้งใจ | ขาดทุน | ประตู 4 ชั้น, testnet เป็นค่าเริ่มต้น |

## รายงานปัญหาด้านความปลอดภัย

ถ้าพบช่องโหว่ อย่าเปิด issue สาธารณะที่มีรายละเอียด — แจ้งเจ้าของ repo โดยตรง และหมุนเวียน API key ที่อาจได้รับผลกระทบทันที
