# Research gates: ตรวจว่ากลยุทธ์มี edge จริงก่อนใช้เงิน

`run.py research` ตอบคำถามเดียวก่อนให้กลยุทธ์ไปถึง paper trading: **ผล backtest ที่ดูดีเป็น pattern จริง หรือเป็นสิ่งที่ optimizer ขุดเจอจาก noise?**

ถ้าลองพารามิเตอร์มากพอ optimizer จะหาค่าที่ "ดูดี" เจอเสมอ แม้ในข้อมูลสุ่มก็ตาม งานจริงจึงไม่ใช่การหากลยุทธ์ แต่เป็น **การคัดกลยุทธ์ที่ดีเพราะโชคทิ้ง** ระบบนี้ทำแบบนั้นด้วย 4 gate ที่ต้องผ่านตามลำดับ

ทุก backtest ในทุก gate วิ่งผ่าน `bot/backtest.py` → `Engine` ตัวเดียวกับ paper/live พร้อม stop/TP/trailing, sizing, kill switch, ค่าธรรมเนียม และ slippage จาก `config.yaml` ตัวเลขทุกตัวมาจากโค้ดที่ deterministic ไม่มีโมเดลภาษาเป็นคนคำนวณ

## 4 gates

| Gate | ทำอะไร | ผ่านเมื่อ |
|---|---|---|
| 1 `in_sample` | optimize grid ของพารามิเตอร์บน **train window แรก** แล้วเลือกค่าตามกฎ `--selection` | ค่าที่เลือก **และเพื่อนบ้านทุกตัวใน grid** ทำได้ดีกว่าจุดคุ้มทุน และมีไม้ ≥ `--min-trades` (30) |
| 2 `is_mcpt` | in-sample Monte Carlo permutation test: สลับลำดับแท่ง (bar permutation) ของ window เดียวกัน แล้ว optimize ซ้ำแบบเดิมทุกชุด | `p < --alpha-is` (0.01) |
| 3 `walk_forward` | optimize บน train window ย้อนหลัง → เทรดช่วง test ถัดไปด้วยค่าที่เลือก → เลื่อนไปเรื่อยๆ จนสุดข้อมูล | ผลรวม out-of-sample ดีกว่าจุดคุ้มทุน และมีไม้ ≥ `--min-oos-trades` (10) |
| 4 `wf_mcpt` | สลับลำดับเฉพาะแท่ง **หลัง** train window แรก แล้วรัน walk-forward ทั้งหมดซ้ำ | `p < --alpha-wf` (ค่าเริ่มต้น 0.05 ถ้า out-of-sample ≤ 1 ปี, 0.01 ถ้านานกว่า) |

Gate 1–2 ใช้เฉพาะ train window แรก ข้อมูลหลังจากนั้นจึงยังไม่เคยถูกใช้ตัดสินใจตอนถึง gate 3–4 ค่าเริ่มต้นคือหยุดที่ gate แรกที่ไม่ผ่าน (`--no-stop` ให้รันครบทุก gate)

### Objective และจุดคุ้มทุน

คะแนนคำนวณจาก **log return ต่อแท่งของ equity** (หักค่าธรรมเนียม/slippage แล้ว เพราะมาจาก Engine) ไม่ได้คำนวณต่อไม้ จึงได้จุดข้อมูลมากและนิ่งกว่า

| `--objective` | สูตร | จุดคุ้มทุน |
|---|---|---|
| `profit_factor` (ค่าเริ่มต้น) | ผลรวม return ที่เป็นบวก ÷ ผลรวม return ที่เป็นลบ (เพดาน 100; ไม่เทรดเลย = 1.0) | 1.0 |
| `log_return` | ผลรวม log return | 0 |
| `sharpe` | mean ÷ std × √(แท่งต่อปี) | 0 |

### การเลือกพารามิเตอร์ (`--selection`)

- `plateau` (ค่าเริ่มต้น): **maximin** — เลือกค่าที่ "เพื่อนบ้านที่แย่ที่สุด" ใน grid (ตัวเองและค่าที่ห่างไม่เกิน 1 ช่องในทุกมิติ) ยังได้คะแนนดีที่สุด edge จริงควรอยู่รอดเมื่อขยับพารามิเตอร์ 1 ช่อง ส่วน edge ที่มาจากโชคจะพังทันที
- `best`: เลือกจุดที่คะแนนสูงสุดจุดเดียว (เสี่ยง overfit กว่า)

ไม่ว่าจะใช้กฎไหน permutation test จะใช้ **กฎเดียวกัน** กับข้อมูลที่ถูกสลับ ผลทดสอบจึงยัง valid

### Bar permutation

ทำงานใน log space ([`bot/permutation.py`](../bot/permutation.py)): แยกแต่ละแท่งเป็น gap (`open − close ก่อนหน้า`) กับรูปทรงแท่ง (`high/low/close` เทียบกับ `open` + volume) แล้วสลับสองส่วนนี้แยกกัน ผลคือแท่งแรก ราคาปิดสุดท้าย การกระจายของ return และรูปทรงแท่งเหมือนเดิมทั้งหมด แต่ลำดับเวลาถูกทำลาย อัลกอริทึมมาจาก Timothy Masters (*Testing and Tuning Market Trading Systems*, 2018) และมี reference implementation สาธารณะที่ [neurotrader888/mcpt](https://github.com/neurotrader888/mcpt) (MIT) โค้ดในโปรเจกต์นี้เขียนใหม่แบบ vectorized

## อ่าน p-value ให้ถูก

`p = (k + 1) / (n + 1)` โดย k คือจำนวน permutation ที่ทำคะแนนได้ **ไม่ต่ำกว่า** ข้อมูลจริง (นับข้อมูลจริงเป็นหนึ่งในลำดับที่เป็นไปได้ด้วย จึงไม่มีวันได้ 0)

- p = 0.2 หมายความว่า **ถ้ากลยุทธ์ไม่มี edge เลย** จะได้ผลดีเท่านี้หรือดีกว่าราว 20% ของครั้ง ซึ่ง **ไม่ใช่** "โอกาส 20% ที่ edge นี้เป็นโชค"
- ความละเอียดของ p ถูกจำกัดด้วยจำนวน permutation: ถ้า `--perms 1000` ค่าต่ำสุดที่เป็นไปได้คือ ≈ 0.001 ดังนั้นการทดสอบที่ระดับ 0.01 ต้องใช้อย่างน้อยหลักพัน
- Null hypothesis ของ bar permutation คือ "ลำดับเวลาไม่มีโครงสร้างอะไรเลย" การสลับจึงทำลายทั้ง trend/autocorrelation และ **volatility clustering** ไปพร้อมกัน กลยุทธ์ที่กินกำไรจาก regime ความผันผวนอาจผ่าน gate ได้ แม้จะทำนายทิศทางไม่ได้จริง ให้ถือว่าการผ่านเป็นหลักฐาน ไม่ใช่ข้อพิสูจน์

## ทดสอบหลายไอเดีย = ต้องแก้ multiple testing

ถ้าทดสอบคืนละ 10 ไอเดีย 30 คืน (300 การทดสอบ) ที่ระดับ p < 0.01 แม้ไม่มีไอเดียไหนดีเลย ก็คาดได้ว่าจะมี **≈ 3 ตัวผ่าน gate 2 เพราะโชค** ดังนั้น:

1. ทุกผลลัพธ์ (รวมที่ไม่ผ่าน) ถูกบันทึกลง **ledger** (`data/research.db`) อัตโนมัติ การรันการทดสอบเดิมซ้ำ (ข้อมูล/grid/ตั้งค่าเดิม) นับเป็นการทดสอบเดียว
2. `make research-fdr` ใช้ **Benjamini–Hochberg** กับ p-value ทุกตัวใน ledger แยกตาม gate แล้วบอกว่าตัวไหน **ยังมีนัยสำคัญหลังแก้ multiple testing** ที่ FDR `Q` (0.10) ตัวที่ไม่มี `*` ให้ถือว่ายังไม่ผ่าน
3. **ล็อก holdout**: `--holdout-from YYYY-MM-DD` ตัดแท่งตั้งแต่วันนั้นออกจากทุก gate ใช้วันที่ตายตัว (ไม่ใช่ "N วันล่าสุด") เพื่อให้ holdout เป็นช่วงเดิมทุกคืน เมื่อกลยุทธ์ผ่านทุก gate และผ่าน FDR แล้ว จึงเปิด holdout **ได้ครั้งเดียว** ด้วย `make research-holdout` (คำสั่งจะปฏิเสธถ้าช่วง holdout นั้นถูกดูไปแล้วสำหรับกลยุทธ์/เหรียญ/timeframe เดียวกัน เว้นแต่ใส่ `--force` ซึ่งจะถูกบันทึกไว้ใน ledger)

## ใช้งาน

```bash
# 1) ข้อมูล: Binance public data (ตรวจ SHA-256 ทุกไฟล์, ตัดให้ตรงช่วงวันที่ที่ขอ)
make public-data SYMBOL=BTCUSDT INTERVAL=1h START=2022-01-01 DATA_FILE=data/research/BTCUSDT_1h.csv

# 2) gates (กลยุทธ์/risk/ค่าธรรมเนียมมาจาก config.yaml; พารามิเตอร์ที่ไม่อยู่ใน GRID ใช้ค่าจาก config)
make research CSV=data/research/BTCUSDT_1h.csv GRID="fast=5,9,13 slow=21,34,55" \
     HOLDOUT_FROM=2026-06-01 WORKERS=4

# 3) แก้ multiple testing ข้ามทุกการทดสอบที่เคยรัน
make research-fdr

# 4) ครั้งเดียวต่อช่วง holdout: ค่าที่ gate 1 เลือก (ดู summary.md)
make research-holdout CSV=data/research/BTCUSDT_1h.csv HOLDOUT_FROM=2026-06-01 PARAMS="fast=9 slow=34"
```

ตัวเลือกทั้งหมดดูที่ [CLI.md](CLI.md#research) — ค่าเริ่มต้น: train 365 วัน, test 30 วัน, `PERMS=1000`, `WF_PERMS=200`, `SEED=42`

ผลลัพธ์ต่อการรันอยู่ใน `reports/research/<run_id>/`:

| ไฟล์ | เนื้อหา |
|---|---|
| `summary.md` | ตารางผลแต่ละ gate พร้อมเหตุผล, histogram ของ permutation (มีเครื่องหมายตำแหน่งข้อมูลจริง), ตาราง walk-forward ทีละ window |
| `report.json` | ทุกอย่างแบบ machine-readable: data hash, setup, config, ผลแต่ละ gate (ให้ LLM/สคริปต์อ่านต่อได้โดยไม่ต้องคำนวณเอง) |
| `in_sample_grid.csv` | คะแนนและจำนวนไม้ของทุกจุดใน grid (ดูว่าเป็น plateau หรือ spike) |
| `walk_forward_folds.csv` | พารามิเตอร์ที่เลือกและผลของแต่ละ window |
| `*_permutations.csv` | คะแนนของทุก permutation |

Exit code: 0 = ผ่านทุก gate ที่ขอ, 1 = มี gate ไม่ผ่าน (ผลวิจัยปกติ), 2 = ข้อมูล/พารามิเตอร์ผิด

### ต้นทุนการคำนวณ

คำสั่งพิมพ์จำนวน backtest โดยประมาณก่อนเริ่ม ตัวอย่าง: grid 9 จุด, ข้อมูล 1h 2 ปี, train 1 ปี, test 30 วัน → gate 2 ≈ 9,000 backtest, gate 4 ≈ 200 × 13 window × 10 = 26,000 backtest backtest 1 ปีของแท่ง 15m ใช้ราว 0.1 วินาทีบนเครื่องทดสอบ (หลังปรับ loop ให้เร็วขึ้น) ใช้ `WORKERS` เพื่อกระจายงานไปหลาย process ได้ และผลจะ **เหมือนเดิมทุกครั้งไม่ว่าใช้กี่ worker** (seed ต่อ permutation ถูกกำหนดจาก `SEED`) งานนี้เหมาะกับการรันตอนกลางคืน และไม่ต้องใช้โมเดลภาษาหรือบริการเสียเงินใดๆ

## รันทุกคืนอัตโนมัติ

งานคำนวณทั้งหมด deterministic จึงรันด้วย cron ได้เลย ตัวอย่าง (เวลาเครื่อง, log ลง `logs/research.log`):

```cron
# 21:15 ทุกคืน: อัปเดตข้อมูลถึงเมื่อวาน แล้วรัน gates (exit 1 = ไม่ผ่าน ซึ่งเป็นผลปกติ)
15 21 * * * cd ~/binance-bot && make public-data SYMBOL=BTCUSDT INTERVAL=1h START=2022-01-01 DATA_FILE=data/research/BTCUSDT_1h.csv >> logs/research.log 2>&1 && make research CSV=data/research/BTCUSDT_1h.csv GRID="fast=5,9,13 slow=21,34,55" HOLDOUT_FROM=2026-06-01 WORKERS=2 NOTIFY=1 >> logs/research.log 2>&1
```

`NOTIFY=1` ส่งสรุปผล (verdict + เหตุผลของแต่ละ gate + path ของ report) ทาง Telegram ชุดเดียวกับบอท — เป็น "morning brief" ตอนเช้า

ถ้าจะให้ AI agent (เช่น Claude Code แบบ headless) เป็นคนเลือกไอเดียและอ่านผล ให้มันเรียกได้เฉพาะ `make research*` และอ่าน `reports/research/` เท่านั้น: **ห้ามให้ agent ฝั่ง research มีสิทธิ์ส่งคำสั่งเทรด อ่าน `.env` หรือแก้ `config.yaml` ของบอทที่รันอยู่** การนำค่าที่ผ่าน gate ไปใช้จริงต้องผ่าน pull request และคนอนุมัติเสมอ (ดู [PRODUCTION.md](PRODUCTION.md))

## หลังผ่านทุก gate

การผ่าน gate ทั้งหมดได้สิทธิ์แค่ **paper trading** ยังไม่ใช่เงินจริง เส้นทางคือ paper ≥ 2 สัปดาห์ → ผล paper ใกล้เคียง walk-forward → testnet → เงินจริงจำนวนน้อยพร้อม kill switch ตาม [checklist ใน RISK.md](RISK.md#pre-live-checklist) และควรรัน gate 3–4 ซ้ำกับข้อมูลใหม่ทุกสัปดาห์ ถ้าเริ่มไม่ผ่านให้หยุดกลยุทธ์นั้น

## ข้อจำกัดที่ควรรู้

- **ไม่มี order book** — slippage เป็นค่าคงที่จาก `paper.slippage_pct` เพราะ Binance ไม่มีประวัติ order book ของ spot ให้โหลด
- **ขอบ window ของ walk-forward**: แต่ละ test window เริ่มจากไม่มีไม้ และถ้ามีไม้ค้างตอนจบ window จะถูกคิดค่าออกแบบ market (fee + slippage) ที่ราคาปิดสุดท้าย จึงไม่มีกำไรที่ยังไม่ปิดถูกนับ
- Spot long-only: ไม่มี short/funding/leverage ในการจำลอง (ตรงกับบอท)
- ผ่านทุก gate ไม่ได้รับประกันกำไรในอนาคต เพราะ regime อาจเปลี่ยน และการทดสอบจำนวนมากยังมีโอกาสเกิด false discovery เสมอ
