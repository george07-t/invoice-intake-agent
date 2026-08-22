# Submission

- Name: _(fill in)_
- Submission date (YYYY-MM-DD): _(fill in)_
- Hours actually spent: _(fill in)_
- Repository / how to run it: **https://github.com/george07-t/invoice-intake-agent** — `uv sync`, copy `.env.example` to `.env` and set `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL`, then **`uv run python run.py demo`** (pip fallback documented in the README). That one command starts the mock accounting API, processes all 12 invoices, prints the summary, and opens the review screen. `python selftest.py` runs the whole pipeline with no LLM and no API key.

## 1. Understanding the request

**What the client asked for:** "AI can read invoices — could we do that here?" Staff retype supplier invoices by hand, month-end close means overtime.

**What I decided to solve:** the email names the actual loss event, and it is not slowness — *"last month a typo nearly caused us to pay the same invoice twice."* Two things go wrong in manual AP entry, and only one of them is about speed:

1. **Duplicate payment** — the same invoice keyed twice, because it was re-sent, or arrived once as a PDF and once as a scan.
2. **Wrong amount or wrong supplier** — a transposed digit pays the wrong number, or the wrong company.

Removing the typing without addressing those is a lateral move: a fast, confidently-wrong extractor makes the CEO's actual problem *worse*, because it removes the one human who was previously looking at the page. So I built the intake around a single principle:

> **The system's job is not to be right. It is to know when it might be wrong.**

Everything that reconciles exactly and resolves unambiguously is registered with no human involved. Everything else stops and says why. Throughput is the *outcome* of that; correctness is the *design target*.

The sample set confirms this reading. `invoice_07.jpg` is a rotated scan of the same invoice as `invoice_01.pdf` — same supplier, same number `YM-2026-0107`, same ¥334,400. The double-payment scenario is planted in the data.

## 2. What you would have asked the client

| What you wanted to ask | The assumption you made | Why |
|---|---|---|
| Does registering an invoice trigger payment, or is payment a separate approval step? | Registration ≠ payment; a human approves the payment run separately. | Decides how much an extraction error can actually cost, and therefore how aggressive auto-posting is allowed to be. If registration paid people, I would auto-post nothing. |
| Who owns the partner master, and how does a new supplier get added? | Only accounting adds partners. The system queues an unknown supplier and never invents or nearest-matches a code. | Adding a partner is a master-data change with tax and compliance consequences. `invoice_10` (新星ロジスティクス) is exactly this case. |
| When handwriting contradicts the print, which wins? | Print is authoritative for booking. Any handwritten change to **payment details** is a blocking review flag. | `invoice_08` has a handwritten red change to the お振込先 bank account. That is the classic invoice-fraud pattern, and it is the one annotation that must never be silently dropped. |
| Do documents arrive that should *not* be registered — quotations, monthly statements, credit notes? | All inbound documents are payable invoices. | A statement of account registered as an invoice double-counts an entire month. I would want a document-type classifier before this ran on a real mailbox. |
| What error rate is acceptable, and is there a value above which everything gets reviewed regardless? | Zero tolerance on auto-posted invoices, so auto-post requires a clean sweep of every check; plus a configurable materiality ceiling, defaulted to ¥1,000,000. | This is the central product decision — where the automation/human line sits — and it should be the client's dial, not mine. It is one env var (`AUTO_POST_MAX_TOTAL`). |
| How do invoices actually arrive — shared mailbox, scanner folder, supplier portal? | A watched folder. The intake stage is a swappable adapter. | Keeps the pipeline decoupled from a channel I cannot see. Email intake brings its own problems (threads, forwards, duplicate attachments). |
| Is the printed 8% 軽減税率 ever wrong, and who is allowed to correct it? | Transcribe what is printed; flag implausible cases, never silently "fix" them. | This is a data-entry replacement, not a tax adviser. Quietly changing a tax code creates a discrepancy between the booked record and the supplier's 適格請求書, which is a filing problem. |
| May invoice images leave our network / go to a third-party model? Any 電子帳簿保存法 retention constraints? | Not for production. I prototyped against a hosted model and documented the on-premise path. | Free API tiers train on submitted data, and Japan's Electronic Books Preservation Act imposes retention and searchability duties. This is a blocker for a real rollout, not a detail. |

## 3. Scoping decisions

**What you built**

- **Ingest** for all three input shapes — text-layer PDF, image-only PDF, JPG — with multi-page documents kept together as one invoice (`invoice_02.pdf` is 2 pages / 26 line items with the totals printed only on page 2).
- **Image-first vision extraction** through any OpenAI-compatible endpoint, returning a *verbatim* transcription.
- **Deterministic normalisation** in Python: imperial-era dates, △ negatives, 全角 digits, per-line tax codes.
- **A four-layer verification stack** (§5) with the arithmetic reconciliation as the primary check.
- **Supplier resolution** by 登録番号 → alias → name → fuzzy → blocked.
- **Duplicate detection before POST**, exact and near-duplicate.
- **Registration** with every documented error code mapped to an explicit operator action.
- **A human review screen** — page image beside editable fields, checks re-running live, approve-and-post.
- **An evaluation harness**: `ground_truth.json` hand-transcribed from all 12 documents, plus `evaluate.py` producing per-field accuracy, and 51 tests in `tests/` covering the deterministic layer against documented Japanese notation rather than against the sample set.
- **An offline test suite** (`selftest.py`, 37 assertions) that exercises the entire pipeline with no LLM call, so pipeline bugs and model errors never get confused for one another.

**What you left out, and why**

Ordered by what I judged least likely to change the evaluation:

- **Parallelism / async.** 12 invoices run sequentially in about a minute. Pure engineering, no insight.
- **A database.** The ledger is a JSONL file. Correct at this scale; first thing to replace at volume.
- **Auth and multi-user on the review screen.** Real, but it is standard work that demonstrates nothing about this problem.
- **Retry-on-low-confidence with a second model.** Genuinely useful (§8) but I preferred to spend the time making the *first* answer checkable.
- **Email / folder-watcher intake.** Depends entirely on an answer I do not have (§2).
- **Verifying 登録番号 against the National Tax Agency's public 適格請求書発行事業者 registry.** High value, real API, out of budget (§8).
- **Cross-file page grouping.** One invoice split across two *separate* files is not detected. Does not occur in this data set; I flag it rather than pretend otherwise.
- **A PaddleOCR comparison run.** I researched it and made a reasoned choice (§4); I did not spend budget benchmarking the road not taken.
- **Docker.** The brief asks for one command, not one container.

**What I refused to cut:** the ground-truth eval and the verification layer. "How you verified what the AI produced" is explicitly scored, it is the hardest part to fake, and — as §5 shows — it caught an error I had made myself.

## 4. Design and technology choices

**Flow**

```
invoices/ ─► classify + render ─► vision extract ─► normalise ─► verify
                (PyMuPDF)          (1 call/doc)      (Python)     (L0-L3)
                                                                    │
            register ◄─ route ◄─ duplicate gate ◄─ resolve supplier ┘
          (+ audit log)   │
                          ├─ AUTO_POST → POST /invoices
                          ├─ REVIEW    → human screen → approve → POST
                          └─ BLOCKED   → needs a decision elsewhere
```

**Python**, because the mock API is Python, PyMuPDF is the only library that reads these PDFs, and Pydantic gives schema-enforced model output and validation in one object.

**PyMuPDF, and this is not interchangeable.** The three "text layer" PDFs use non-embedded **Adobe-Japan1 CID fonts** (`HeiseiKakuGo-W5` / `UniJIS-UCS2-H`). I verified on these exact files:

```
pdftotext (poppler) → Syntax Error: Unknown character collection 'Adobe-Japan1' → garbage
pypdf / PyPDF2      → unreliable, same cause
PyMuPDF (fitz)      → clean, correctly ordered Japanese text
```

Reach for the obvious tool and the three *easiest* invoices silently produce nothing.

**Image-first extraction, even where a text layer exists.** Layout carries meaning on these documents: 税率 is a *column*, △ is a *glyph*, 御請求金額 is a *region*, and handwriting exists only in pixels. Where a text layer is available it is passed alongside the image as a spelling aid for kanji and long digit strings, with the model told the pixels win. One code path instead of two.

**The model transcribes; Python interprets.** Every number and date comes back as the literal string on the page — `"△30,000"`, `"令和8年2月5日"`. Signs, era conversion and all arithmetic are done in `normalize.py`, which is pure and unit-tested. This is the single highest-leverage decision in the codebase: asking a model for `-30000` or `2026-02-05` moves the two hardest cases in the sample set from *hope* to *code*.

**Provider-agnostic via the OpenAI-compatible interface.** Three env vars (`LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`) switch between OpenRouter, Gemini's compatibility layer, OpenAI, or a local vLLM/Ollama. Structured output is negotiated at runtime — strict JSON schema → loose schema → JSON mode → prompt-only — so it degrades gracefully against endpoints with varying support.

**Which model, and why — chosen by measurement, not by reputation.** Because a ground-truth set exists, "which model?" is an empirical question, so `compare_models.py` runs all 12 invoices through each candidate on a clean accounting system and scores it. Run 2026-08-21 via OpenRouter:

| Model | fields | routing | $/1,000 | s/invoice |
|---|---:|---:|---:|---:|
| **`qwen/qwen3-vl-32b-instruct`** | **100%** | **100%** | **0.64** | 13.3 |
| `google/gemini-3.1-flash-lite` | 100% | 100% | 1.79 | 5.6 |
| `qwen/qwen3-vl-235b-a22b-instruct` | 100% | 100% | 2.06 | 14.8 |
| `google/gemini-3.7-flash` | 100% | 100% | 4.24 | 13.4 |
| `anthropic/claude-sonnet-5` | 100% | 100% | 24.19 | 10.7 |

**All five tied at 100%** — 96/96 fields and 12/12 routing decisions each. I am reporting that as a limitation of my eval set rather than as five endorsements. Twelve clean, synthetic-looking documents from a single generator do not separate current vision models; the benchmark eliminated nobody and could therefore only select on cost and latency, where the spread is **38×**. Making it discriminate needs harder documents — skewed phone photos, stapled multi-invoice scans, unseen layouts, genuinely poor scans — which is the first thing I would build with more time (§8).

Given the tie I took the cheapest, and it is a **document/CJK-specialised VLM** rather than a general model, which is the right prior for this workload. Two results worth carrying:

- `gemini-3.1-flash-lite` is **2.4× faster** (5.6 s vs 13.3 s) at ~3× the cost. That is the swap if latency ever matters more than unit price.
- `gemini-3.7-flash` spent **17,834 output tokens against ~6,900** for every other model. It is a reasoning model and bills its thinking as output tokens — that is the whole of its 6.6× cost premium here, and it bought **no measurable accuracy**. My own pre-run estimate for it was 2× low for exactly this reason. Published $/M prices understate reasoning models; the only way to price one is to run it.

The decision is also cheap to revisit, which is the point of keeping the extractor behind one interface: changing `LLM_MODEL` is a one-line edit, and re-running the benchmark costs about $0.40.

I ran a **paid** endpoint. The assignment permits a free tier, but the governance caveat belongs here rather than buried in §7: **free tiers generally train on submitted content, which is not acceptable for a real client's supplier invoices.**

**What I decided against**

- **PaddleOCR / PaddleOCR-VL.** Genuinely strong — PP-OCRv5 covers Japanese, and PaddleOCR-VL (0.9B) beats much larger models on OmniDocBench. I rejected it for v1 on three grounds. (a) It solves the wrong half: it returns *text and boxes*, not *invoice fields*, so I would still need an LLM for 税率 columns, 令和 dates, △ signs and alias→partner matching — Paddle **adds** a stage rather than replacing one. (b) Japanese **handwriting** is its weakest area, and the single most business-critical annotation in this set is `invoice_08`'s handwritten bank-account change. (c) Setup cost on Windows against a hard 8-hour budget and a "single command to start" requirement. **It comes back the moment the client says invoice images cannot leave the network** — the extractor is deliberately one swappable interface for exactly that.
- **A local VLM.** Evaluated and closed on hardware grounds: the development machine has a 2 GB GPU. Documented as the data-residency path, not as something I pretended to test.
- **Template/zonal extraction.** Five suppliers, three layouts, and layouts change without warning. Templates are the thing the client already effectively has.
- **Sending our own recalculated totals to satisfy the API.** The API recalculates from the lines and rejects mismatches, so always sending my own figures would guarantee a 2xx — and would be a trap: a misread line amount produces internally-consistent, *wrong* figures that the API accepts happily. I send recalculated values **only after** checking them against the totals printed on the page.
- **Streamlit over a custom front end.** ~450 lines for a usable review screen. A React front end is a day that buys nothing being scored. The effort went into the *content* of the screen instead, because the person using it books invoices for a living and has never read this codebase: every check is a sentence with an action rather than an issue code — `DUPLICATE_INVOICE` becomes "This invoice has already been paid" plus what to do about it; the queue is grouped by what the operator must do rather than by filename; registering asks for confirmation and states what will happen rather than "are you sure?", because it moves money and cannot be undone from that screen; and no button is ever greyed out without the reason printed directly beneath it. The issue codes are still shown, in small type, because the audit trail needs them — but they are not what the operator reads first.

## 5. How you used AI, and how you checked it

**What you delegated to AI**

Exactly one thing: **reading the page**. Given page images, return a verbatim transcription — header fields, every row of the item table, the summary block, the footer number, and any handwriting as a *separate* annotation list. Nothing else. The model performs no arithmetic, no calendar conversion, no sign interpretation, no supplier matching, and no decision about whether to register.

The prompt is explicit about the failure modes I expected: keep △ signs; keep 令和 era text unconverted; the 御中 company is the *recipient*, not the supplier; blank 数量/単価 cells are `null`, never `1`; the 税率 is per row; several page images are **one** invoice; handwriting is never a line item.

**How you verified the output**

Four layers, cheapest first.

- **L0 — schema.** Pydantic types and formats.
- **L1 — arithmetic reconciliation (the primary check).** Recompute `subtotal`, per-tax-code `floor()` tax, and `total` from the extracted lines, and compare against the figures **printed on the page**. I chose this one because:
  1. It compares two *independently printed regions* — the line table against the summary block. It is not the model marking its own homework; it is one part of the document auditing another.
  2. One wrong digit anywhere in the money path breaks the identity, and those are exactly the fields where an error costs cash.
  3. It is **byte-identical to `_check_business_rules` in `accounting_api.py`**, including the per-code `math.floor`. Passing locally therefore *guarantees* no `AMOUNT_MISMATCH` on POST — an opaque remote 422 becomes a local, explainable, pre-flight failure.
  4. It is free and instant. No second model call.
- **L2 — cross-field redundancy already printed on the page.** Every one of the 12 invoices prints its invoice number **twice** — header and bottom-right footer. `invoice_number` has no arithmetic invariant, so this is the only independent evidence available for it, and it costs one extra schema field. The 御請求金額 headline box is likewise checked against the printed 合計.
- **L3 — business rules.** Supplier resolves in the master; `due_date ≥ issue_date`; 軽減税率 plausibility; and the duplicate gate (exact, plus a near-duplicate check on supplier + total + date that catches a *re-issued* invoice under a new number — which the API's own check cannot see).

Anything L1–L3 flags goes to a human. **Measured**: `evaluate.py` scores every run against `ground_truth.json`, hand-transcribed from all 12 documents before any model ran, and prints per-field accuracy plus every miss.

On a live run with `qwen/qwen3-vl-32b-instruct` the result was **96/96 fields (100%) and 12/12 routing decisions (100%)** across all 12 documents — every invoice number, both dates, partner code, line count, subtotal, tax and total exact, including `invoice_02`'s 26 lines, `invoice_11`'s 令和8年, and `invoice_12`'s `△30,000`. Three independent runs at temperature 0 produced identical field values and identical routing (output tokens differed each time — 6,922 / 6,894 / 6,893 — so these were genuinely separate generations rather than cache hits). Reproduce with `python run.py run --reset && python run.py evaluate`.

I would not present 100% as an accuracy estimate. It is 12 documents from one generator, and the honest reading is "no *detected* error on this set", where the detector is `ground_truth.json` — which §5 already shows was itself wrong once. The number that survives contact with production is the automation rate (7/12 with no human) and the fact that every one of the 5 held-back documents was held for a **correct and specific** reason.

**A case where the AI got it wrong**

The one worth reporting is the one where the checker caught **me**.

I hand-transcribed all 12 invoices to build the ground-truth set, and recorded `invoice_09` as internally consistent. On the first pipeline run it failed the arithmetic check. Re-rendering the summary block at 450 DPI confirmed the page really does print:

```
小計       134,088
消費税 10%  13,408      ← floor(134,088 × 0.10) = floor(13,408.8)
合計       147,497      ← but 134,088 + 13,408 = 147,496
```

Off by exactly **+¥1**. The supplier taxed *each line and rounded* (10,112 + 3,29**7** = 13,409 → 147,497) while printing the tax computed on the *subtotal, floored* (13,408). Two different rules in one document. I had written "✓" against that total without performing the addition; the verification layer had not.

That produced a real design change. A check that says "the totals don't match" invites an AP clerk to hunt for an OCR bug that does not exist. So the system now distinguishes the two cases: if the lines reconcile to the printed 小計 **and** our tax matches the printed 消費税, but the printed 合計 still disagrees, the discrepancy is the **supplier's arithmetic**, and it is reported as `SUPPLIER_TOTAL_INCONSISTENT` with the likely cause named and the figure the accounting system will actually book. That invoice cannot be registered at its printed total — send 147,497 and the API returns `AMOUNT_MISMATCH`; send 147,496 and you book ¥1 less than you were billed. It is a reconciliation decision, so it goes to a human.

**A second one, found by reviewing my own code rather than by running it**

The parser treated a trailing hyphen as a minus sign, so `¥12,000-` came back as **−12,000**.

That is backwards. Japanese invoices and receipts close an amount with a *security frame* against tampering — `¥12,000-`, or `金12,000円也` — precisely so nobody can append a zero and turn 10,000 into 100,000. The trailing dash means the amount is **positive**. I had also ordered the parser to strip the sign *before* the currency symbol, so `¥△30,000` failed to parse at all — a format my own extraction prompt explicitly asks the model to produce.

Neither fired on these 12 invoices, which is the point worth making: **the sample set is not the specification.** I found these by reading 弥生 / freee / マネーフォワード / INVOY on how amounts are actually written, not by testing. A sign flip on a routine format is the worst defect this module could carry, and no amount of passing 12/12 would have surfaced it. Both are fixed, and `tests/test_normalize.py` now pins 36 cases drawn from those conventions rather than from the sample invoices. I also stopped the parser silently truncating `1,234.5` to `1,234` — JPY has no minor unit, so a fraction is evidence of a misread, and inventing a number that was never printed is worse than refusing it.

**And a third, which is the one I would actually want you to read**

Everything above passes the pipeline. Then I opened the review screen and looked at it.

`invoice_07` — the cross-format duplicate, the case the client's "we nearly paid the same invoice twice" story is *about* — rendered as:

> **All checks pass.** ✅ Approve and register — *approving will register this invoice.*

The screen was offering the operator the exact double payment the system exists to prevent. The cause: the review screen re-verifies live as fields are edited, calling `verify()`, which covers L1–L3 and **has no view of the ledger**. Duplicate detection lived inside the pipeline, so on the review path the blocker was silently dropped. A second bug sat next to it — blank 数量/単価 cells return from `st.data_editor` as pandas `NaN` rather than `None`, which pydantic rejects, so every invoice with a 式 line crashed the screen on open.

Neither was visible to `run.py`, `selftest.py` or `evaluate.py`, because **all three test the pipeline and none of them open the UI**. The pipeline was right the whole time and scored 100% while the screen was both crashing and offering to double-pay. Duplicate detection is now one shared `check_duplicates()` used by both paths — not because sharing is tidier, but because two implementations of "is this a duplicate" is precisely how one of them ends up wrong. `tests/test_review_guards.py` pins both.

The transferable lesson is the same one as the notation bugs: **my green checks were measuring the part I had already thought about.** A 100% score is a statement about the harness, not the system.

For the model specifically, the failure I built the system to expect is `invoice_12`'s `△30,000`. `selftest.py` includes that exact corruption — the △ dropped, so the discount adds instead of subtracting — and asserts that the lines then sum to ¥600,000, that the arithmetic check fires, that confidence collapses to 0.0, and that it is **not** misattributed to the supplier. It never reaches the accounting API.

On the live run the model did **not** make that error, nor any other on this set — the △ was read correctly on `invoice_12`, and the handwritten bank-account change on `invoice_08` was captured as an annotation rather than booked as invoice data. The guard stays regardless: it is cheap, and a model that reads △ correctly on twelve documents has not proven it reads △ correctly.

## 6. Integrating with the accounting system

Constraints handled: dates coerced to `YYYY-MM-DD` from three printed formats plus imperial-era years; all amounts integer JPY; tax expressed as a per-line `T08`/`T10` code rather than a rate, with the API's own per-code floor rounding replicated exactly; `quantity`/`unit_price` left `null` on 式 lines rather than invented; `partner_code` only ever taken from `GET /partners`.

Every documented error code maps to an explicit action, and nothing is blind-retried — a `422 AMOUNT_MISMATCH` after L1 passed would mean *my* check has a bug, so it is surfaced loudly rather than papered over with a retry.

**The failure that is not an error.** The dangerous case on the write path is silence, not a 4xx. If the connection drops or the server returns 5xx after a POST, the invoice may or may not have been committed. Retrying is how a system built to stop double payment causes one; reporting failure loses the ledger row and lets the *next* run post it again. The API spec is fixed, so an `Idempotency-Key` header is not available — instead the client reconciles against `GET /invoices` on the same `(partner_code, invoice_number)` key the API enforces uniqueness on, and returns one of three honest outcomes: **committed** (recorded from the reconciled record, not resent), **definitively not committed** (safe to retry), or **cannot tell** (do not retry — check by hand). Collapsing the last two into one "failed" is precisely the bug worth avoiding, so they are different return values rather than different wording. Nine tests in `tests/test_operations.py` pin this, including the one that matters: after a timeout on an invoice the server had already committed, `register()` must not send a second POST.

Results below are an **actual live run** — `qwen/qwen3-vl-32b-instruct` via OpenRouter, all 12 documents, 125 s, $0.0078. Four other models produce the identical table (§4). Every `ACC-` id below was returned by the mock accounting system. The identical outcome is reproducible without an API key via `python run.py run --mock`, which drives the same pipeline from hand-written fixtures.

| Invoice | Result | How you handled it |
|---|---|---|
| invoice_01.pdf | Registered `ACC-0001` | Clean. CID-font text layer read via PyMuPDF. |
| invoice_02.pdf | **Human review** → registered | 2 pages, 26 lines, totals only on page 2. Pages kept together as one document. All checks passed; held only because ¥1,560,988 is above the ¥1,000,000 auto-post ceiling. |
| invoice_03.pdf | Registered `ACC-0002` | Mixed 8%/10% assigned **per line**; tax floored per code (75,840 × 0.08 = 6,067.2 → 6,067). |
| invoice_04.jpg | Registered `ACC-0003` | Handwritten 受領 stamp captured as an annotation, logged, **not booked**, and deliberately not escalated — a benign stamp should not consume a human. |
| invoice_05.jpg | Registered `ACC-0004` | Two 式 lines with blank 数量/単価 sent as `null`. |
| invoice_06.jpg | Registered `ACC-0005` | Supplier printed as the alias ヤマダ製作所 only; resolved to P-1001 by 登録番号. |
| invoice_07.jpg | **Blocked** | Duplicate of `invoice_01.pdf` — same supplier, same number, arriving as a rotated scan instead of a PDF. Caught *before* POST, so the operator is told which file it duplicates and its `ACC-` id, rather than getting a bare 409. |
| invoice_08.jpg | **Human review** → registered | Booking data reconciles perfectly. Held because of the handwritten red change to the お振込先 bank account, raised as a blocker with the fraud pattern named. The accounting API does not carry bank details, so registering it is safe — losing the note would not be. |
| invoice_09.pdf | **Human review** | Image-only PDF, read fine. The invoice itself is off by +¥1 (§5). Reported as the supplier's arithmetic, with the ¥147,496 the system will book stated explicitly. Cannot be auto-posted; a human must accept the difference or query the supplier. |
| invoice_10.jpg | **Blocked** | 新星ロジスティクス (T9090009000909) is not in the partner master. No `partner_code` is guessed. Queued for accounting to onboard the supplier. |
| invoice_11.jpg | Registered `ACC-0006` | 令和8年 → 2026 in Python, not by the model. |
| invoice_12.jpg | Registered `ACC-0007` | 値引き `△30,000` parsed as −30,000; subtotal 540,000 reconciles. |

**Net: 7 auto-posted with no human, 3 held for review, 2 blocked.** After a reviewer approves `invoice_02` and `invoice_08`, 9 are registered; `invoice_09` needs a genuine ¥1 decision and `invoice_07`/`invoice_10` correctly never register at all.

## 7. Cost, limits, and risk in production

**Read against the industry's own scoreboard.** AP automation is bought and measured on *straight-through processing rate*; "7 auto-posted" is a fact about my program, not about the client's finance function. `run.py` prints the standard metrics beside published benchmarks:

| Metric | This run | Industry average | Best-in-class |
|---|---|---|---|
| **Straight-through processing** | **58.3%** | 25% | 35% |
| Exception rate | 41.7% | 14% | 9% |
| Model cost per invoice | $0.00065 | *(not comparable — see below)* | |

Both caveats are printed *with* the numbers, because a metric shipped without its caveat is a marketing claim. The 41.7% exception rate is a property of a **deliberately adversarial sample** — one in six of these documents is a planted duplicate or an unknown supplier — not of a real invoice mix. And the cost figure is **model spend only**, where the industry's $2.78–$10.89 is fully loaded with staff time; the tool therefore refuses to rank or colour that row, because winning a race I did not run is not a result. What the benchmark literature *does* confirm is the scoping call in §1: published exception analysis finds most AP exceptions are **not extraction failures** — they are duplicate checks and vendor-master problems. That is exactly where this system spends its effort, and I would rather cite that than assert it.

**One policy dial, shipped at the cautious end.** Standard AP practice allows a small variance before spending a human on it. `invoice_09` is off by exactly ¥1 because the supplier taxes each line and rounds where the accounting system taxes the subtotal and floors. Setting `TOTAL_TOLERANCE_JPY=1` books it automatically and takes straight-through processing from 58% to **67%** — measured, not estimated; `run.py` prints that counterfactual on every run. **The shipped default is 0.** How many yen of someone else's money may pass unexamined is the client's decision, not mine, and handing over a dial with a documented effect beats handing over a default I picked for them. The tolerance is also deliberately narrow: it applies only where the lines *already* reconcile to the printed 小計 and the tax *already* matches the printed 消費税, so supplier rounding is the sole remaining explanation. A 小計 or 消費税 mismatch is tolerated at no setting, because there a "small" difference is indistinguishable from a digit I misread.

- **Cost per invoice — measured, not estimated**: 47,135 input and 6,893 output tokens for the 12 documents, i.e. **3,928 in / 574 out per invoice**, costing **$0.00065 ≈ ¥0.1**. My pre-run estimate was 2,500 in / 700 out; input was ~50% low because a rendered page image costs more than I assumed, and `invoice_02` is two pages. On the reasoning model I first tried, *output* was also 2× low, because it bills its thinking as output tokens (§4). Both directions of error point the same way: **published $/M prices are not a costing method — you have to run the thing.** `run.py` prints these figures and `output/audit.jsonl` records them per invoice.
- **Monthly cost at 1,000 invoices per month**: **≈ $0.65.** Even the most expensive model I tested lands at ≈ $24. **Model spend is not a line item worth managing** — and that reframes the whole cost question. **The dominant cost is human review time**: at the measured 25% hold rate (3 of 12) × ~2 minutes, that is **~8 staff-hours a month**, roughly 400× the model spend. So the metric worth optimising is *automation rate*, and the corollary matters for §4: at these prices, **never trade accuracy for token cost**. If a 38× more expensive model bought even one fewer false auto-post, it would pay for itself many times over. It did not here, which is the only reason the cheap model wins.
- **Processing time per invoice**: **9–11 s measured** (one model call, sequential), 110–129 s for all 12 across runs. 1,000 invoices ≈ 3 hours sequentially, or ~18 minutes at 10-way concurrency, which the pipeline does not yet do (§3). Rate limits, not compute, are the real ceiling.
- **Where this breaks first**:
  1. **Partner-master drift — the real scaling limit.** `invoice_10` is not an edge case, it is the steady state; a real AP department onboards suppliers constantly. Unless supplier onboarding is part of the workflow, the blocked queue grows and the automation rate quietly falls.
  2. **Free-tier daily caps.** 1,000/month spread out is fine; 1,000 arriving on the last day of the month is not. Batch overnight or move to paid.
  3. **Pages, not invoices.** A 20-page construction invoice is 20 images. Output tokens and per-line error probability both scale with row count.
  4. **The mock is not the real system** — in-memory, no bulk endpoint, trivial auth, and no `Idempotency-Key` header. The last one is worked around by reconciling against `GET /invoices` (§6), which is correct but costs a round trip and races against a concurrent writer; a real integration should ask the vendor for the header instead. Real integration will differ.
  5. **JSONL ledger and sequential processing** — both fine at 1,000/month, both wrong at 50,000.
  6. **A negative marked only in red ink.** 弥生 and freee both document colour as a valid way to indicate a negative amount. A text transcription cannot carry it, so such a line reads as positive. The arithmetic check would catch the consequence — the lines would stop reconciling to the printed 小計 — but the *cause* would be reported as an unexplained mismatch. Detecting it properly needs colour analysis of the rendered page.
- **How you would find out if something was registered incorrectly**:
  - Reconcile `GET /invoices` against the local ledger after every run — count, per-invoice totals, and ids.
  - Every registered record traces to its source file, page image, model, and token cost via `output/audit.jsonl`. "Which pixels produced this booking?" is answerable.
  - Alert on: a drop in automation rate; a supplier's monthly total deviating from its 3-month average; any registered invoice with no matching source file; **any `AMOUNT_MISMATCH` returned by the API at all**, since after L1 that is definitionally a bug in my checker.
  - Monthly: sample N auto-posted invoices for human audit and track field-level error rate over time. `ground_truth.json` doubles as a regression test to re-run whenever the model version changes.
- **Other risks**: **data governance** — free tiers train on submitted content, and 電子帳簿保存法 imposes retention and searchability duties; **silent model drift** — a provider updates a model and behaviour shifts with no error, which the eval harness is there to catch; and **over-trust** — the worst realistic outcome is staff rubber-stamping the review queue. That last one is why a benign 受領 stamp does *not* route to a human: a noisy queue trains people to ignore it, which would recreate exactly the failure we were hired to prevent.

## 8. What you would do with another 8 hours

1. **Make the eval set hard enough to fail.** This was going to be "run a real model and tune against the harness", but that is now done and it came back 100% on all 12 documents for all five models tested (§4) — which tells me the *eval set* is exhausted, not that the problem is solved. A benchmark that nothing fails cannot rank anything, and a 100% I cannot break is not evidence of a system that holds. So I would attack it: skewed and shadowed phone photos, 200 dpi fax-quality scans, two invoices stapled into one PDF, an unseen supplier layout, a 40-line construction invoice, red-stamp bleed-through, and 平成/昭和 dates that the sample set never exercises. Then re-run the model comparison and expect the tie to break. **First, because every number in this document — accuracy, model choice, the 25% review rate — currently rests on twelve documents from one generator, and I would rather find the failures myself than have the client find them.**
2. **Close the two verification gaps I know about: a second-opinion pass and 登録番号 verification.** Re-extract low-confidence documents at higher resolution or with a stronger model and diff the two readings — disagreement is a confidence signal that costs one extra call only on the invoices that need it. Alongside that, validate 登録番号 against the National Tax Agency's public 適格請求書発行事業者 registry, which turns supplier identity from an internal-master lookup into an externally verified fact and would have flagged `invoice_10` as a genuinely unregistered counterparty rather than merely an unknown one. **Second, because these harden the part of the system the client's money depends on.**
3. **Make the review queue a real workflow.** Persistent state, assignment, an audit trail of who approved what, and a supplier-onboarding request path so `invoice_10` can be resolved *inside* the tool instead of by email. **Third, because it only pays off once volume is real — but it is what determines whether the 8–10 staff-hours a month is 3 or 15.**
