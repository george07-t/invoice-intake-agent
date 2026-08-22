# Invoice Intake — Analysis, Stack Choice, and Build Plan

> Working document. Written **before** implementation. Much of §1, §2, §7, §8 becomes `SUBMISSION.md` verbatim.

---

## 0. TL;DR

| Decision | Choice |
|---|---|
| Language | **Python 3.11** (mock API is Python; PyMuPDF + Pydantic; brief prefers Python/TS) |
| PDF text layer | **PyMuPDF (`fitz`)** — poppler/`pdftotext` **fails** on these files (see §2.1) |
| Extraction | **Vision-LLM, image-first, structured JSON output** (one call per invoice) |
| Model | **Gemini Flash-family free tier** (primary) · Claude Sonnet/Opus 5 (paid fallback) |
| OCR engine | **None as a separate stage.** PaddleOCR evaluated → rejected for v1, kept as on-prem migration path (§3.3) |
| Verification | **Deterministic arithmetic reconciliation that mirrors the accounting API's own rules**, run locally pre-POST (§4) |
| Review UI | **Streamlit** — page image beside editable fields + issue list |
| Entry point | `python run.py demo` — starts mock API, processes all 12, opens review UI |

**The reframe that drives everything:** the CEO asked for OCR, but the loss event he named was *"a typo nearly caused us to pay the same invoice twice."* So the product is **not** "read invoices fast" — it is **"get invoices into the ledger correctly, and catch duplicates and errors before they become payments."** A fast, confidently-wrong extractor makes his actual problem worse.

---

## 1. What the client actually needs

**Stated problem:** manual keying is slow; month-end close means overtime.

**Problem I'm solving:** manual keying is *slow **and** error-prone*, and the errors are the expensive half. Two failure classes cost real money:

1. **Duplicate payment** — the near-miss he described. Same invoice keyed twice (re-sent by supplier, or arriving as both PDF and scan).
2. **Wrong amount / wrong supplier** — a transposed digit pays the wrong number or the wrong company.

Automation that removes typing but does not address these is a lateral move. So the system is designed around a single principle:

> **The system's job is not to be right. It is to know when it might be wrong.**

Everything that reconciles perfectly and resolves unambiguously posts automatically. Everything else stops and asks a human, with the reason stated. Throughput is the *outcome*; correctness is the *design target*.

---

## 2. What the sample data actually contains

I inventoried all 12 invoices before designing anything. This is not a generic invoice set — it is a **deliberately constructed test suite**. Every file carries at least one planted challenge.

### 2.1 Ground truth

| # | File | Invoice no. | Supplier (登録番号) | Partner | Issue → Due | Subtotal / Tax / Total | Planted challenge |
|---|---|---|---|---|---|---|---|
| 01 | pdf (text) | YM-2026-0107 | 株式会社山田製作所 T1010001000101 | P-1001 | 2026-01-07 → 02-28 | 304,000 / 30,400 / 334,400 | CID-font text layer; `式` line w/ null qty |
| 02 | pdf (text) | OSK-26-0112 | 大阪機械工業 T4040004000404 | P-1004 | 2026-01-12 → 02-20 | 1,419,080 / 141,908 / 1,560,988 | **2 pages, 26 lines**, totals only on p.2 |
| 03 | pdf (text) | TF-2026-0115 | 東京フーズ T3030003000303 | P-1003 | 2026-01-15 → 02-15 | 115,340 / 10,017 / 125,357 | **Mixed 8%/10%**, floor rounding (6,067.2→6,067) |
| 04 | jpg | SATO-260118 | 有限会社佐藤商店 T2020002000202 | P-1002 | 2026-01-18 → 03-31 | 219,000 / 21,900 / 240,900 | Handwritten 受領 stamp = **noise**; `YYYY/MM/DD` dates |
| 05 | jpg | MIT-2026-011 | みらいITソリューションズ T5050005000505 | P-1005 | 2026-01-20 → 02-28 | 397,000 / 39,700 / 436,700 | Two `式` lines, no qty/unit price; no ¥ symbol |
| 06 | jpg | YM-2026-0122 | **ヤマダ製作所** T1010001000101 | P-1001 | 2026-01-22 → 02-28 | 93,000 / 9,300 / 102,300 | Supplier printed as **alias only** |
| 07 | jpg | YM-2026-0107 | 株式会社山田製作所 T1010001000101 | P-1001 | 2026-01-07 → 02-28 | 304,000 / 30,400 / 334,400 | **DUPLICATE of #01**, rotated/skewed scan |
| 08 | jpg | TF-2026-0125 | 東京フーズ T3030003000303 | P-1003 | 2026-01-25 → 02-25 | 110,000 / 8,936 / 118,936 | Mixed tax + **handwritten red bank-account change** |
| 09 | pdf (scan) | OSK-26-0128 | 大阪機械工業 T4040004000404 | P-1004 | 2026-01-28 → 02-20 | 134,088 / 13,408 / **147,497 printed, 147,496 correct** | Image-only PDF; odd unit prices 2,733/891; **the invoice does not add up — off by +¥1** (see §2.4) |
| 10 | jpg | SSL-2026-0203 | **新星ロジスティクス T9090009000909** | **NOT IN MASTER** | 2026-02-03 → 03-31 | 194,800 / 19,480 / 214,280 | Unregisterable supplier |
| 11 | jpg | SATO-260205 | 有限会社佐藤商店 T2020002000202 | P-1002 | **令和8年**2月5日 → 令和8年3月31日 | 113,700 / 11,370 / 125,070 | **Reiwa imperial-era dates** |
| 12 | jpg | MIT-2026-014 | みらいITソリューションズ T5050005000505 | P-1005 | 2026-02-10 → 03-31 | 540,000 / 54,000 / 594,000 | **Negative discount `△30,000`** |

**Expected outcome: 8 auto-posted, 2 to human review (#02 materiality, #08 payment-detail change, #09 supplier arithmetic), 2 blocked (#07 duplicate, #10 unknown supplier).** After a human approves the review items, 10 are registered.

**11 of the 12 invoices are arithmetically self-consistent. #09 is not.** See §2.4 — that one is worth reading, because it changes what the verification layer has to say.

### 2.4 The invoice that does not add up — and how I found it

My hand-transcription originally recorded #09 as consistent. It is not:

```
小計          134,088
消費税 10%     13,408      (= floor(134,088 × 0.10) = floor(13,408.8))
合計          147,497      ← but 134,088 + 13,408 = 147,496
```

Off by exactly **+¥1**. Confirmed by re-rendering the summary block at 450 DPI.

The cause is that the supplier taxed **each line and rounded**, while printing the tax figure computed on the **subtotal, floored**:

| | line 1 (101,121) | line 2 (32,967) | total |
|---|---|---|---|
| per line, rounded | 10,112 | 3,29**7** | **13,409** → 合計 147,49**7** ✓ |
| on subtotal, floored | — | — | **13,408** ← the figure actually printed |

So the printed 消費税 row and the printed 合計 were produced by two different rules. This is a completely ordinary real-world supplier-system quirk, and it is clearly deliberate in this dataset: it is the one invoice where the supplier's arithmetic disagrees with the accounting system's stated rounding rule (*"tax is computed per tax code, on the subtotal for that code, rounded down"*).

**It cannot be registered at the printed total.** Send 147,497 and the API returns `AMOUNT_MISMATCH`; send 147,496 and it is accepted but books ¥1 less than the supplier billed. That is a reconciliation decision, not a data-entry decision — so it must go to a human.

**Three consequences for the design:**

1. **I found this with the pipeline, not by hand.** My own manual check had recorded 147,497 as correct without actually performing the addition. The verification layer caught its own author's error on the first run. That is the strongest evidence I have that the check earns its place.
2. **The system must distinguish "we misread it" from "the page doesn't add up."** If the lines reconcile to the printed 小計 *and* our tax matches the printed 消費税, but the printed 合計 still disagrees, the discrepancy is the supplier's. Reporting that as a suspected OCR error would send an AP clerk hunting for a bug that does not exist. Implemented as a separate issue code, `SUPPLIER_TOTAL_INCONSISTENT`, with the likely cause named in the message.
3. **The "zero false positives" claim needs restating precisely.** It is not that arithmetic never fires spuriously — it is that **every time it fires, something is genuinely wrong**; the check then has to say *what*, and *whose problem it is*.

### 2.2 Technical landmines

**The "text layer" PDFs are not trivially extractable.** They use non-embedded **Adobe-Japan1 CID fonts** (`HeiseiKakuGo-W5`, `UniJIS-UCS2-H`). Verified locally:

```
pdftotext (poppler) → Syntax Error: Unknown character collection 'Adobe-Japan1'  → garbage
PyMuPDF (fitz)      → clean, correctly-ordered Japanese text                     → works
```

`pypdf`/`PyPDF2` are unreliable here for the same reason. **Library choice is load-bearing, not cosmetic.** A candidate who reaches for the obvious tool gets nothing out of the three "easy" invoices.

**Other traps and their handling:**

| Trap | Handling |
|---|---|
| `令和8年2月5日` | Wareki→Seireki conversion (Reiwa 1 = 2019 → 令和8 = 2026). Also handle 平成/昭和 and `R8.2.5`. |
| `△30,000` | Parse `△ ▲ ▽ ▼ -` and `(30,000)` as negative. |
| Mixed 8%/10% | Tax code is **per line**, never per document. `T08` for 軽減税率 (food/drink), `T10` otherwise. |
| Floor rounding | `floor(subtotal_for_code × rate)` per code, then sum. Never round the document total. |
| `式` / `一式` lines | `quantity: null`, `unit_price: null`, `unit: "式"`. **Never invent `1`** — it would pass schema but be wrong data. |
| Multi-page (#02) | Group pages before extraction. Signals: footer `1/2`, `（明細つづき）`, repeated invoice number. |
| Skew/rotation (#07) | VLM handles natively; add OpenCV deskew only if measured accuracy demands it. |
| 全角 digits / `¥` / `,` | Normalise NFKC, strip symbols and separators before int conversion. |
| Handwriting | Two kinds — **noise** (#04 受領 stamp) and **critical** (#08 bank change). Model must report annotations separately from invoice fields, never merge into line items. |

### 2.3 The free redundancy check

**Every one of the 12 invoices prints its invoice number twice** — once in the header (`請求書番号:`) and once in the bottom-right footer. Confirmed on all 12. `invoice_number` has no arithmetic invariant, so this cross-region agreement is the only independent check available for it. Free, and it costs one extra schema field.

---

## 3. Stack and technology choices

### 3.1 Language — Python 3.11

The mock API is stdlib Python. PyMuPDF is the only library that reads these PDFs cleanly. Pydantic gives schema-enforced LLM output plus validation in one object. Streamlit gives a review UI in ~150 lines. Brief states Python or TypeScript preferred.

### 3.2 Extraction — vision-LLM, image-first

**Every invoice goes to the model as a rendered page image**, even the three with a usable text layer. Rationale:

- Layout carries meaning here. `税率` is a *column*; `△` is a *glyph*; the 御請求金額 box is a *region*. Linearised text loses all of it.
- One code path for 12 files instead of two divergent ones — cheaper to build and to reason about in an 8-hour budget.
- Handwriting only exists in pixels.

When a text layer exists, it is passed **alongside** the image as a hint. The model is instructed: *pixels are authoritative; the text layer is a spelling aid for kanji and long digit strings.* This gets the best of both — the text layer eliminates digit-transcription risk on #01/#02/#03, while vision still supplies layout and column semantics.

Output is constrained to a Pydantic schema (Gemini `response_schema` / Claude `output_config.format`) so parsing never fails. Free-text JSON with regex repair is a class of bug I refuse to own.

### 3.3 PaddleOCR — evaluated, rejected for v1, retained as migration path

Since PaddleOCR was raised explicitly, here is the straight assessment.

**It is genuinely good.** PP-OCRv5 ships Japanese in its default multi-script recognition model. PaddleOCR-VL (0.9B, NaViT encoder + ERNIE-4.5-0.3B) covers 109 languages including Japanese and scores ~92.9 on OmniDocBench vs GPT-4o's ~85.8; the 1.5 release reports 94.5.

**Why it is not the v1 choice:**

1. **It solves the wrong half.** PaddleOCR returns *text + layout boxes*. It does not tell me that column 4 is 税率, that `△30,000` is a negative line, that 令和8年 is 2026, or that `ヤマダ製作所` is P-1001. I would still need an LLM for all of it — so Paddle **adds** a stage rather than replacing one.
2. **Handwriting.** The single most business-critical annotation in the set is #08's handwritten red bank-account change. Japanese handwriting recognition is Paddle's weakest area; a VLM reads it in the same pass that reads everything else.
3. **Budget.** `paddlepaddle` wheels on Windows/Python 3.11 plus model downloads is real setup cost against 8 hours and a hard "single command to start" requirement.
4. **No local GPU.** This machine has an **MX230, 2 GB VRAM** — insufficient for a useful local VLM. PaddleOCR-VL would run CPU-only and slowly. That closes the local-model path in practice.

**Where it comes back:** the moment the client says *"invoice images cannot leave our network."* PaddleOCR-VL + a self-hosted Japanese LLM is then the correct architecture, and the pipeline is deliberately built so the extractor is one swappable interface (`extract(page) -> InvoiceDraft`). That is the honest answer to "what would you do at scale."

**Optional stretch (≈20 min):** run PaddleOCR on one invoice purely to produce a measured comparison sentence for the submission. Nice-to-have, first thing cut.

### 3.4 Model and API key

| Option | Cost | Verdict |
|---|---|---|
| **Gemini Flash free tier** | Free, no card | **Primary.** Strong Japanese vision, native structured output, ample for 12 invoices. Brief explicitly blesses free tiers. |
| Claude Sonnet 5 / Opus 5 | $3/$15 · $5/$25 per MTok | Fallback + quality comparison. Native PDF input, Pydantic-typed structured outputs. |
| Local VLM (Ollama / PaddleOCR-VL) | Free | Rejected — 2 GB VRAM. Documented as the data-residency path. |

**Governance caveat to state plainly in the submission:** Gemini free-tier content is used to improve Google's products. That is fine for 12 synthetic samples; it is **not** acceptable for a real client's supplier invoices. Production path = paid tier / Vertex AI (no-training commitment) or Anthropic API, and this belongs in §7 risk, not buried.

### 3.5 Review UI — Streamlit

Fastest route to the optional "screen for a human to review and correct." Page image on the left, editable extracted fields on the right, issue list with severity, Approve & Post button. FastAPI + a JS front-end is a day of work on its own and buys nothing the evaluator is scoring.

---

## 4. Verification — the core of the submission

The brief asks for *"at least one check, and you should be able to explain why you chose it."* Layered, cheapest-first:

### L0 — Schema
Pydantic types. Dates match `^\d{4}-\d{2}-\d{2}$` and are real dates. Amounts are `int` (JPY, no decimals). `lines` non-empty. `quantity`/`unit_price` nullable, `amount` required.

### L1 — Arithmetic reconciliation ← **the primary check**

```python
expected_subtotal = sum(l.amount for l in lines)
by_code          = {code: sum(amounts for that code)}
expected_tax     = sum(floor(sub * RATE[code]) for code, sub in by_code.items())
expected_total   = expected_subtotal + expected_tax
```

All three must equal the values printed on the invoice.

**Why this check:**

1. **It is a cross-check between two independently printed regions** — the line-item table and the summary block. It is not the model grading its own homework; it is one part of the page auditing another.
2. **Total coverage of the money path.** A single misread digit in *any* line amount, tax code, subtotal, tax, or total breaks the identity. These are exactly the fields where an error costs cash.
3. **Zero false positives on this dataset** (§2.1) — every sample reconciles, so a failure is unambiguously mine.
4. **It is byte-identical to the accounting API's own validation** (`_check_business_rules`, including `math.floor` per tax code). Passing locally guarantees no `AMOUNT_MISMATCH` on POST — converting an opaque remote 422 into a local, explainable, pre-flight failure.
5. **Free and instant.** Pure arithmetic. No second model call, no added latency or cost.

**Secondary:** `quantity × unit_price == amount` per line where both are present. The subtotal check only consumes `amount`, so a wrong `unit_price` with a right `amount` would slip through — this catches it (relevant to #09's 2,733 × 37).

**Honest limits:** arithmetic says nothing about `invoice_number`, dates, supplier identity, or descriptions. Hence L2/L3.

### L2 — Cross-field redundancy
- `invoice_number` header vs footer must agree (§2.3).
- 登録番号 on the page must map to the same partner as the supplier name.
- The 御請求金額（税込） box must equal the computed total.

### L3 — Business rules
- `partner_code` resolves in the master, or → blocked.
- `due_date >= issue_date`.
- Tax code plausibility: `T08` on a clearly non-food line is a soft flag.
- **Duplicate gate** — `(partner_code, invoice_number)` against the local ledger *before* POST. Plus a near-duplicate heuristic on `(partner_code, total_amount, issue_date)` to catch a re-issued invoice under a new number, which the API's own check would miss.

### L4 — Human review
Anything L1–L3 flags, plus any document where handwriting/annotation was detected, plus anything over a configurable materiality threshold.

### Measurement
`ground_truth.json` (§2.1) + `evaluate.py` → per-field accuracy across all 12. This turns *"it works"* into *"93% of fields exact-match; here is every miss."*

---

## 5. Where the automation/human line sits

**Auto-post only when ALL hold:**
- L1 arithmetic reconciles exactly
- partner resolved by **登録番号 exact match** (not fuzzy name)
- invoice number agrees header↔footer
- no duplicate / near-duplicate in the ledger
- no handwriting or annotation detected
- total below the materiality threshold (config knob, conservative default)

**Everything else → review queue**, ranked by severity.

**Two things the system will never decide alone:**

1. **Supplier not in the master (#10).** Adding a partner is a master-data change with tax and compliance consequences. Queue it; never invent a `partner_code`; never guess the nearest match.
2. **Any change to payment details (#08).** A handwritten bank-account change is *the* classic invoice-fraud pattern (BEC). Note that the accounting API does not even accept bank details — so the booking data is unaffected and the invoice is technically registerable. It is still surfaced as a **high-severity payment-hold alert**, because the whole reason the CEO wants this system is that a payment went wrong. Silently registering it and dropping the annotation would be the single worst outcome in the set.

Partner resolution ladder: **登録番号 exact → alias exact → normalised-name exact → fuzzy ≥ threshold (flag) → UNRESOLVED (block).** The 登録番号 is the reliable key precisely because it is a machine-readable ID that appears on all 12 invoices under the Japanese qualified-invoice system (インボイス制度), and it is what catches #06, where the supplier prints only an alias.

---

## 6. Pipeline

```
invoices/
  │
  ├─ [1] Classify        PDF w/ text layer  → PyMuPDF text + render image
  │                      PDF image-only     → render @ 200–300 DPI
  │                      JPG                → load
  │
  ├─ [2] Page-group      footer "1/2" · （明細つづき） · repeated invoice no.
  │
  ├─ [3] Extract         VLM, image(+text hint) → Pydantic InvoiceDraft
  │                      annotations captured SEPARATELY from fields
  │
  ├─ [4] Normalise       令和→西暦 · △→negative · NFKC · ¥/, strip · 税率→T08/T10
  │
  ├─ [5] Verify          L0 → L1 → L2 → L3  ⇒ confidence + issue list
  │
  ├─ [6] Resolve partner 登録番号 → alias → name → UNRESOLVED
  │
  ├─ [7] Dedup gate      local ledger, exact + near-duplicate
  │
  ├─ [8] Route           AUTO_POST | REVIEW | BLOCKED
  │
  ├─ [9] Register        POST /invoices, error-code → action map, retries
  │
  └─ [10] Audit          JSONL: file, model, prompt hash, tokens, cost, decisions, response
```

**API error → action map** (never blind-retry):

| Code | Action |
|---|---|
| `PARTNER_NOT_FOUND` | → review queue, "supplier not in master" |
| `DUPLICATE_INVOICE` | → blocked, link to the existing record (should be caught pre-flight; a hit here means my dedup missed) |
| `AMOUNT_MISMATCH` | → review, show expected-vs-received from the error `details` (should be impossible if L1 passed — a hit means L1 has a bug, so it's logged loudly) |
| `VALIDATION_ERROR` | → bug in my normaliser; log payload + fix, do not retry |
| `DUE_DATE_BEFORE_ISSUE_DATE` | → review, likely a date-parse error |
| `UNAUTHORIZED` | → fail fast, config problem |

---

## 7. Cost, limits, risk

**Per invoice (Gemini Flash-family, $0.75/M in · $3.75/M out):**
- page image ≈ 1,300 tok · prompt + schema ≈ 1,200 tok · output JSON ≈ 400–900 tok (≈2,000 for #02's 26 lines)
- typical ≈ 2,500 in + 700 out ≈ **$0.0045 ≈ ¥0.7 / invoice**
- **1,000 invoices/month ≈ $4.50 ≈ ¥700/month.** On Claude Opus 5 ≈ $0.03/invoice ≈ $30/month.

**The model cost is noise. The real cost is human review time.** At a 30% review rate × 2 min × 1,000 invoices = **~10 staff-hours/month**. That is the number the CEO actually cares about, and it means the metric to optimise is *automation rate*, not tokens.

**Processing time:** ~3–8 s/invoice (one model call). 12 invoices ≈ 1 min. 1,000 ≈ 100 min at free-tier 10 RPM.

**Where it breaks first:**
1. **Partner-master drift** — the true scaling limit. Real accounting departments onboard suppliers constantly; #10 is not an edge case, it is the steady state. The exception queue grows and automation rate falls unless partner onboarding is part of the workflow.
2. **Free-tier RPD/RPM** — 1,000/month is fine spread out, but a month-end burst of 1,000 in one day hits daily caps. Batch overnight or move to paid.
3. **Page count, not invoice count** — #02 is 2 pages; a 20-page construction invoice is 20 images.
4. **Long line-item tables** — output tokens and per-line error probability both scale with row count.
5. **Mock ≠ real system** — in-memory, no idempotency key, no bulk endpoint, trivial auth. The real integration will differ.

**How I'd know something was registered incorrectly:**
- Reconcile `GET /invoices` against the local audit ledger after every run (count, per-invoice totals, hash).
- Every registered record traces back to its source file, page image, model version, and prompt hash.
- Alert on: automation-rate drop, per-supplier monthly total deviating from a 3-month average, any registered invoice with no matching source file, any `AMOUNT_MISMATCH` from the API (implies an L1 bug).
- Monthly sample audit of N auto-posted invoices; track field-level error rate over time.

**Risks beyond cost:**
- **Data governance** — free-tier training use; 電子帳簿保存法 retention/searchability requirements; whether invoice images may leave Japan.
- **Silent degradation** — a model version change shifts behaviour with no error. Mitigation: the ground-truth eval is a regression test, run on every model change.
- **Over-trust** — the worst outcome is staff rubber-stamping the review queue. Mitigation: keep the queue small and every flag genuinely actionable; a noisy queue trains people to ignore it.

---

## 8. Questions for the client (+ the assumption made instead)

| Wanted to ask | Assumption made | Why |
|---|---|---|
| Does registration trigger payment, or is payment a separate approval? | Registration ≠ payment; a human approves payment separately | Determines how much an extraction error can actually cost, and how aggressive auto-posting may be |
| Who owns the partner master; how are new suppliers onboarded? | Only accounting adds partners; system queues, never creates | Master-data changes carry tax/compliance consequences (#10) |
| When handwriting contradicts print, which wins? | Print is authoritative for booking; any handwritten **payment-detail** change is a blocking alert | Handwritten bank changes are the classic fraud vector (#08) |
| Do non-payable documents arrive (quotes, statements, credit notes)? | All inbound are payable invoices | A monthly statement registered as an invoice double-counts the month |
| Acceptable error rate? Value threshold for mandatory review? | Zero tolerance on auto-posted → auto-post only on a clean sweep; materiality threshold configurable | Sets the automation/review boundary, which is the main product decision |
| How do invoices arrive — mailbox, scanner folder, portal? | A watched folder; intake is a swappable adapter | Keeps the pipeline decoupled from an unknown intake channel |
| Is the printed 8% reduced rate ever wrong, and who corrects it? | Transcribe what is printed; flag, never silently "fix" | This is a data-entry replacement, not a tax adviser; changing a tax code creates a filing discrepancy |
| May invoice images leave the network / go to a third-party model? | No for production — prototyped on a free tier, documented the on-prem path | 電子帳簿保存法 + free tiers train on submitted data |

---

## 9. Eight-hour budget

| Time | Work |
|---|---|
| 0:00–0:45 | Inventory all 12; hand-build `ground_truth.json` ← **the eval set; without it no accuracy claim is credible** |
| 0:45–1:15 | Mock API up; API client + error→action map |
| 1:15–2:15 | Ingest, classify, page-group, rasterize; Pydantic schema |
| 2:15–3:30 | VLM extraction + prompt (令和 / △ / per-line tax / null qty / annotations-separate) |
| 3:30–4:30 | Normalisation + verification L0–L3 |
| 4:30–5:15 | Partner resolution + duplicate gate |
| 5:15–6:00 | Registration + audit log + `run.py` single command |
| 6:00–7:00 | Streamlit review UI |
| 7:00–8:00 | `SUBMISSION.md` + demo recording |

**Cut list (state explicitly in §3 of the submission):** async/parallelism · database (JSONL ledger instead) · auth/multi-user · retry-on-low-confidence with a second model · email/folder watcher · NTA 適格請求書 registry verification · Docker · unit-test suite beyond the eval harness.

**Never cut:** the ground-truth eval and the verification layer. *"How you verified what the AI produced"* is explicitly scored and is the one thing that cannot be faked.

---

## 10. Scoring alignment

| Area | Pts | Where it is earned |
|---|---|---|
| Requirements & scoping | 30 | §1 reframe (duplicate payment, not OCR); §2 evidence-driven inventory; §8 questions+assumptions; §9 explicit cut list |
| Design & technology | 20 | §3 choices **and rejections** (PaddleOCR, local VLM, poppler) with reasons; §6 pipeline |
| Implementation | 30 | §4 layered verification mirroring the API; §6 error→action map; eval harness with measured accuracy; runs on one command |
| Production considerations | 10 | §7 cost model, the human-review-cost insight, partner-master drift as the true limit, governance |
| Communication | 10 | Submission document + a 3-min demo that shows the *blocked* cases, not just the happy path |

---

## 11. Demo script (≤3 min)

| t | Beat |
|---|---|
| 0:15 | One command. Mock API up, 12 files discovered. |
| 0:45 | Processing: text-layer fast path vs vision path; per-invoice verification results streaming. |
| 1:15 | Results table — **10 posted, 1 duplicate blocked, 1 supplier unresolved**. |
| 2:00 | Review UI: #08 with the red handwritten bank change flagged; #10 unresolved supplier. |
| 2:30 | `GET /invoices` proves 10 registered; audit-log entry showing tokens and cost. |
| 2:50 | One sentence on cost at 1,000/month and where it breaks first. |

Show the failures. A demo that only shows the happy path answers none of the five things the brief says it is evaluating.

---

## 12. Predicted "a case where the AI got it wrong" (§5 of submission)

Record whichever actually occurs — but the likely candidates, in order:

1. **#12 `△30,000` read as `+30,000`.** Subtotal check fires (600,000 ≠ 540,000). The poster child: model wrong → deterministic check caught it → never reached the API.
2. **#11 `令和8年` → `0008-02-05` or `2008-02-05`.** Caught by date sanity, not arithmetic.
3. **#02 returns only page-1 lines.** Subtotal 1,105,320 ≠ 1,419,080 → caught.
4. **#09 `2,733` misread.** Caught by `qty × unit_price == amount`.
