# Submission

- Name: George Tonmoy Roy
- Submission date (YYYY-MM-DD): 2026-08-22
- Hours actually spent: 9
- Repository / how to run it: **https://github.com/george07-t/invoice-intake-agent** — `uv sync`, copy `.env.example` to `.env`, set `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL`, then **`uv run python run.py demo`**. That one command starts the mock API, processes all 12 invoices, prints a summary and opens the review screen. `python selftest.py` runs the whole pipeline with **no API key and no model call**.

## 1. Understanding the request

**What the client asked for:** "AI can read invoices — could we do that here?" Staff retype invoices by hand; month-end close means overtime.

**What I set out to solve:** the email names the actual loss event, and it is not slowness — *"last month a typo nearly caused us to pay the same invoice twice."* Two things go wrong in manual AP entry, and only one is about speed:

1. **Duplicate payment** — the same invoice keyed twice, because it was re-sent, or arrived once as a PDF and once as a scan.
2. **Wrong amount or wrong supplier** — a transposed digit pays the wrong number, or the wrong company.

Removing the typing without addressing those is a lateral move: a fast, confidently-wrong extractor makes the CEO's stated problem *worse*, because it removes the one human who was previously looking at the page. So:

> **The system's job is not to be right. It is to know when it might be wrong.**

Everything that reconciles exactly and resolves unambiguously registers with no human; everything else stops and says why, in language an AP clerk can act on. Throughput is the *outcome*, correctness the *design target*.

The data confirms the reading — `invoice_07.jpg` is a rotated scan of the same invoice as `invoice_01.pdf`: same supplier, same number, same ¥334,400. The double-payment case is planted in the samples.

## 2. What you would have asked the client

| What you wanted to ask | The assumption you made | Why |
|---|---|---|
| Does registering an invoice trigger payment, or is payment a separate approval? | Registration ≠ payment; a human approves the payment run. | Decides what an extraction error costs, and therefore how aggressive auto-posting may be. If registration paid people, I would auto-post nothing. |
| Who owns the partner master, and how is a supplier added? | Only accounting adds partners. Unknown suppliers queue; no code is guessed or nearest-matched. | Adding a partner is a master-data change with tax consequences. `invoice_10` is exactly this case. |
| When handwriting contradicts print, which wins? | Print is authoritative for booking. Any handwritten change to **payment details** blocks. | `invoice_08` has a red handwritten change to the お振込先 bank account — the classic invoice-fraud pattern, and the one annotation that must never be dropped silently. |
| Do documents arrive that should *not* be registered — quotations, statements, credit notes? | All inbound documents are payable invoices. | A monthly statement booked as an invoice double-counts a whole month. A document-type classifier is required before this runs on a real mailbox. |
| What error rate is acceptable? Is there a value above which everything is reviewed? | Zero tolerance on auto-posted invoices, plus a materiality ceiling defaulted to ¥1,000,000. | This is the central product decision — where the automation/human line sits — and it should be the client's dial, not mine. It is one env var. |
| May invoice images leave the network? Any 電子帳簿保存法 retention duties? | Not for production. Prototyped on a hosted model; documented the on-premise path. | Free tiers generally train on submitted content, and the Electronic Books Preservation Act imposes retention duties. A rollout blocker, not a detail. |

## 3. Scoping decisions

**What you built**

- **Ingest** for all three shapes — text-layer PDF, image-only PDF, JPG — with multi-page documents kept together as one invoice (`invoice_02.pdf` is 2 pages / 26 lines, totals only on page 2).
- **Vision extraction** through any OpenAI-compatible endpoint, returning a *verbatim* transcription.
- **Deterministic normalisation** in Python: 令和 dates, △ negatives, 全角 digits, per-line tax codes.
- **Four-layer verification** (§5), arithmetic reconciliation as the primary check.
- **Supplier resolution**: 登録番号 → alias → name → fuzzy → blocked.
- **Duplicate detection before POST** — exact, plus near-duplicate for a re-issue under a new number.
- **Registration** with every documented error code mapped to an explicit operator action.
- **A review screen** — page image beside editable fields, checks re-running live, approve-and-post.
- **An evaluation harness**: `ground_truth.json` hand-transcribed from all 12 documents before any model ran, `evaluate.py` for per-field accuracy, 73 unit tests, and `selftest.py` (37 assertions) exercising the whole pipeline with no LLM.

**What you left out, and why**

The ordering principle: **effort went to the parts that decide whether money moves correctly, and nowhere else.** Anything that only changes how the work *looks* was cut.

- **A polished front end.** The review screen is Streamlit. Rebuilding it in React is a day spent on a layer that does not decide whether an invoice is booked correctly; that day went into verification and into the *wording* of the screen instead (§4).
- **Parallelism / async.** 12 invoices run sequentially in about a minute. Pure engineering, no insight.
- **A database.** The ledger is JSONL — correct at this scale, first thing to replace at volume.
- **Auth / multi-user.** Standard work that demonstrates nothing about this problem.
- **Second-opinion re-extraction on low confidence.** Genuinely useful (§8), but I preferred to make the *first* answer checkable.
- **Email / folder-watcher intake.** Depends entirely on an answer I do not have (§2).
- **登録番号 validation against the National Tax Agency registry.** High value, real public API, out of budget (§8).
- **Cross-file page grouping.** One invoice split across two *separate* files is not detected — absent from this data, so flagged rather than pretended.
- **Docker.** The brief asks for one command, not one container.

**What I refused to cut:** the ground-truth eval and the verification layer. It is explicitly scored, it is the hardest part to fake, and it caught an error I had made myself (§5).

## 4. Design and technology choices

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

**The architecture in one line: the model transcribes, Python interprets.** Every number and date comes back as the literal string on the page — `"△30,000"`, `"令和8年2月5日"`. Signs, era conversion and all arithmetic happen in `normalize.py`, which is pure and unit-tested. This is the highest-leverage decision here: asking a model for `-30000` or `2026-02-05` moves the two hardest cases in the set from *hope* to *code*, and it means swapping models cannot silently change how money is calculated.

**Python**, because the mock API is Python, PyMuPDF is the only library that reads these PDFs, and Pydantic gives schema-enforced model output and validation in one object.

**PyMuPDF, and this is not interchangeable.** The three "text layer" PDFs use non-embedded **Adobe-Japan1 CID fonts**. Verified on these exact files: `pdftotext` → `Unknown character collection 'Adobe-Japan1'` → garbage; `pypdf` → unreliable, same cause; PyMuPDF → clean, correctly ordered Japanese. Reach for the obvious tool and the three *easiest* invoices silently produce nothing.

**Image-first extraction, even where a text layer exists.** Layout carries meaning: 税率 is a *column*, △ is a *glyph*, 御請求金額 is a *region*, and handwriting exists only in pixels. Where a text layer exists it is passed alongside the image as a spelling aid, with the model told the pixels win. One code path instead of two.

**Provider-agnostic.** Three env vars switch between OpenRouter, Gemini's compatibility layer, OpenAI, or local vLLM/Ollama. Structured output is negotiated at runtime — strict JSON schema → loose schema → JSON mode → prompt-only — so it degrades gracefully against endpoints with varying support.

**Which model — chosen by measurement, not reputation.** Because a ground-truth set exists, "which model?" is an empirical question. `compare_models.py` runs all 12 invoices through each candidate against a clean accounting system and scores it. Run 2026-08-21 via OpenRouter:

| Model | fields | routing | $/1,000 | s/invoice |
|---|---:|---:|---:|---:|
| **`qwen/qwen3-vl-32b-instruct`** | **100%** | **100%** | **0.64** | 13.3 |
| `google/gemini-3.1-flash-lite` | 100% | 100% | 1.79 | 5.6 |
| `qwen/qwen3-vl-235b-a22b-instruct` | 100% | 100% | 2.06 | 14.8 |
| `google/gemini-3.7-flash` | 100% | 100% | 4.24 | 13.4 |
| `anthropic/claude-sonnet-5` | 100% | 100% | 24.19 | 10.7 |

**All five tied at 100%** — which I report as a limitation of my eval set, not as five endorsements. Twelve clean documents from one generator do not separate current vision models. The benchmark eliminated nobody, so it could only select on cost and latency, where the spread is **38×**. Given the tie I took the cheapest, and it is a **document/CJK-specialised VLM** rather than a general model — the right prior for this workload.

Two results worth carrying. `gemini-3.1-flash-lite` is **2.4× faster** at ~3× the cost: the swap if latency ever outweighs unit price. And `gemini-3.7-flash` spent **17,834 output tokens against ~6,900** for every other model, because it is a reasoning model billing its thinking as output — that is its entire 6.6× premium, and it bought **no measurable accuracy**. Published $/M prices understate reasoning models; the only way to price one is to run it.

I used a **paid** endpoint. A free tier is permitted, but free tiers generally train on submitted content, which is not acceptable for a client's supplier invoices.

**What I decided against**

- **PaddleOCR / PaddleOCR-VL.** Strong, and rejected for three reasons. (a) It solves the wrong half — it returns *text and boxes*, not *invoice fields*, so I would still need an LLM for 税率 columns, 令和 dates, △ signs and alias→partner matching; it **adds** a stage rather than replacing one. (b) Japanese **handwriting** is its weakest area, and the most business-critical annotation here is a handwritten bank-account change. (c) Setup cost against a hard budget and a "single command to start" requirement. It returns the moment images may not leave the network — which is why the extractor sits behind one swappable interface.
- **A local VLM.** Closed on hardware grounds: the dev machine has a 2 GB GPU. Documented as the data-residency path rather than pretended.
- **Template / zonal extraction.** Five suppliers, three layouts, and layouts change without warning. Templates are what the client effectively already has.
- **Sending our own recalculated totals to satisfy the API.** It would guarantee a 2xx — and would be a trap: a misread line amount produces internally consistent, *wrong* figures the API accepts happily. Recalculated values go out **only after** being checked against the totals printed on the page.
- **A custom front end.** ~450 lines of Streamlit gives the whole screen. What that bought was time for the screen's *content* rather than its styling: every check is a sentence with an action rather than a code — `DUPLICATE_INVOICE` renders as "This invoice has already been paid" plus what to do about it; registering asks for confirmation and states what will happen, because it moves money and cannot be undone; and no button is greyed out without the reason printed beneath it. **A prettier screen that says `SUPPLIER_TOTAL_INCONSISTENT` is worth less than a plain one that says what to do about it.**

## 5. How you used AI, and how you checked it

**What you delegated to AI**

Exactly one thing: **reading the page**. Given page images, return a verbatim transcription — header fields, every row of the item table, the summary block, the footer number, and any handwriting as a *separate* annotation list. Nothing else. The model does no arithmetic, no calendar conversion, no sign interpretation, no supplier matching, and makes no decision about whether to register.

The prompt names the failure modes I expected: keep △ signs; leave 令和 unconverted; the 御中 company is the *recipient*, not the supplier; blank 数量/単価 are `null`, never `1`; 税率 is per row; several page images may be **one** invoice; handwriting is never a line item.

**How you verified the output**

Four layers, cheapest first.

- **L0 — schema.** Pydantic types and formats.
- **L1 — arithmetic reconciliation (the primary check).** Recompute subtotal, per-tax-code `floor()` tax and total from the extracted lines, then compare against the figures **printed on the page**. I chose it because it compares two *independently printed regions* — the line table against the summary block. That is not the model marking its own homework; it is one part of the document auditing another. One wrong digit anywhere in the money path breaks the identity, and those are exactly the fields where an error costs cash. It is also **byte-identical to `_check_business_rules` in `accounting_api.py`**, so passing locally *guarantees* no `AMOUNT_MISMATCH` on POST — an opaque remote 422 becomes a local, explainable, pre-flight failure — and it costs nothing.
- **L2 — cross-field redundancy already on the page.** All 12 invoices print their number **twice**, header and footer. `invoice_number` has no arithmetic invariant, so this is its only independent evidence, at the cost of one schema field.
- **L3 — business rules.** Supplier resolves in the master; `due_date ≥ issue_date`; 軽減税率 plausibility; the duplicate gate.

**Measured:** on a live run with `qwen/qwen3-vl-32b-instruct`, **96/96 fields and 12/12 routing decisions** against `ground_truth.json` — including `invoice_02`'s 26 lines, `invoice_11`'s 令和8年 and `invoice_12`'s `△30,000`. Three runs at temperature 0 gave identical values, with differing output-token counts, so these were separate generations rather than cache hits.

I would not present 100% as an accuracy estimate. It is 12 documents from one generator, and the honest reading is "no *detected* error on this set" — where the detector is a ground-truth file that was itself wrong once.

**A case where the AI got it wrong**

Honestly: on this set, it did not. Every error I found was mine — worth saying plainly rather than inventing a model failure. The guard exists regardless: `selftest.py` injects the exact failure I expect (`invoice_12`'s △ dropped, so the discount adds instead of subtracting) and asserts the lines then sum to ¥600,000, the arithmetic check fires, confidence collapses to 0.0, and it is **not** misattributed to the supplier. It never reaches the API.

The error that did occur was in my ground truth. I recorded `invoice_09` as internally consistent; the pipeline failed it. At 450 DPI the page really does print 小計 134,088 + 消費税 13,408 = **147,497** — off by +¥1, because the supplier taxed each line and rounded while printing tax computed on the floored subtotal. I had written "✓" without doing the addition; the checker had not. That drove a design change: the system now separates "we misread it" from "the supplier's own arithmetic disagrees", because telling a clerk the totals mismatch sends them hunting for an OCR bug that does not exist.

The most useful lesson came later. The pipeline scored 100% while the *review screen* was separately offering to register `invoice_07` — the known duplicate — under "All checks pass", because live re-verification called `verify()`, which has no view of the ledger. No pipeline test could see it: they all test the pipeline and none open the UI. **My green checks were measuring the part I had already thought about.**

## 6. Integrating with the accounting system

Constraints handled: dates coerced to `YYYY-MM-DD` from three printed formats plus imperial-era years; amounts as integer JPY; tax as a per-line `T08`/`T10` code with the API's per-code floor replicated exactly; `quantity`/`unit_price` left `null` on 式 lines rather than invented; `partner_code` only ever taken from `GET /partners`.

Every documented error code maps to an explicit action, and nothing is blind-retried — a `422 AMOUNT_MISMATCH` after L1 passed would mean *my* check has a bug, so it is surfaced rather than papered over.

**The failure that is not an error.** If the connection drops or the server returns 5xx after a POST, the invoice may or may not have been committed. Retrying is how a system built to stop double payment causes one; reporting failure loses the ledger row and lets the *next* run post it again. The spec is fixed, so no `Idempotency-Key` is available — instead the client reconciles against `GET /invoices` on the same key the API enforces uniqueness on, and returns three distinct outcomes: **committed** (recorded, not resent), **not committed** (safe to retry), or **cannot tell** (do not retry).

Results below are an **actual live run** — all 12 documents, 125 s, $0.0078. Every `ACC-` id was returned by the mock system. Reproducible without an API key via `python run.py run --mock`.

| Invoice | Result | How you handled it |
|---|---|---|
| invoice_01.pdf | Registered `ACC-0001` | Clean. CID-font text layer read via PyMuPDF. |
| invoice_02.pdf | **Review** → registered | 2 pages, 26 lines, totals only on page 2. All checks passed; held only because ¥1,560,988 exceeds the auto-post ceiling. |
| invoice_03.pdf | Registered `ACC-0002` | Mixed 8%/10% assigned **per line**; tax floored per code. |
| invoice_04.jpg | Registered `ACC-0003` | Handwritten 受領 stamp logged as an annotation, **not booked**, and deliberately not escalated — a benign stamp should not consume a human. |
| invoice_05.jpg | Registered `ACC-0004` | Two 式 lines with blank 数量/単価 sent as `null`. |
| invoice_06.jpg | Registered `ACC-0005` | Supplier printed only as the alias ヤマダ製作所; resolved by 登録番号. |
| invoice_07.jpg | **Blocked** | Duplicate of `invoice_01.pdf`, arriving as a rotated scan. Caught *before* POST, so the operator is told which file it duplicates and its `ACC-` id rather than getting a bare 409. |
| invoice_08.jpg | **Review** → registered | Booking data reconciles perfectly. Held for the red handwritten change to the お振込先 bank account, with the fraud pattern and the callback control named. The API carries no bank details, so registering is safe — losing the note would not be. |
| invoice_09.pdf | **Review** | Image-only PDF, read fine. Off by +¥1 (§5). Reported as the supplier's arithmetic, with the ¥147,496 the system will book stated explicitly. A human accepts it or queries the supplier. |
| invoice_10.jpg | **Blocked** | 新星ロジスティクス is not in the partner master. No code is guessed. Queued for accounting to onboard. |
| invoice_11.jpg | Registered `ACC-0006` | 令和8年 → 2026 in Python, not by the model. |
| invoice_12.jpg | Registered `ACC-0007` | 値引き `△30,000` parsed as −30,000; subtotal reconciles. |

**Net: 7 auto-posted with no human, 3 held, 2 blocked.** After a reviewer approves `invoice_02` and `invoice_08`, 9 are registered; `invoice_09` needs a genuine ¥1 decision, and `invoice_07` / `invoice_10` correctly never register at all.

## 7. Cost, limits, and risk in production

- **Cost per invoice** — measured: 47,135 input and 6,893 output tokens for 12 documents, i.e. **3,928 in / 574 out per invoice = $0.00065 ≈ ¥0.1**. My pre-run estimate was ~50% low on input (a rendered page image costs more than I assumed) and 2× low on output for the reasoning model I first tried. Both point the same way: **published $/M prices are not a costing method — you have to run the thing.**
- **Monthly cost at 1,000 invoices per month** — **≈ $0.65**; even the most expensive model tested lands at ≈ $24. **Model spend is not a line item worth managing**, which reframes the cost question: the dominant cost is **human review time**, at roughly 8 staff-hours a month — about 400× the model spend. So the metric worth optimising is automation rate, currently **58% straight-through** against a published AP best-in-class of ~35%. The corollary: at these prices, **never trade accuracy for token cost.**
- **Processing time per invoice** — **9–11 s measured** (one model call, sequential); 110–129 s for all 12. 1,000 invoices ≈ 3 hours sequentially, ~18 minutes at 10-way concurrency, which the pipeline does not yet do. Rate limits, not compute, are the real ceiling.
- **Where this breaks first**
  1. **Partner-master drift — the real scaling limit.** `invoice_10` is not an edge case, it is the steady state. Unless supplier onboarding is part of the workflow, the blocked queue grows and the automation rate quietly falls.
  2. **Pages, not invoices.** A 20-page construction invoice is 20 images; output tokens and per-line error probability both scale with row count.
  3. **The mock is not the real system** — in-memory, no bulk endpoint, trivial auth, no idempotency key.
  4. **JSONL ledger and sequential processing** — both fine at 1,000/month, both wrong at 50,000.
  5. **A negative marked only in red ink.** 弥生 and freee both document colour as a valid negative marker; a text transcription cannot carry it, so the line reads as positive. L1 catches the *consequence* but reports it as an unexplained mismatch. Detecting the cause needs colour analysis.
- **How you would find out if something was registered incorrectly**
  - Reconcile `GET /invoices` against the local ledger after every run — count, totals, ids.
  - Every registered record traces to its source file, page image, model and token cost via `output/audit.jsonl`. "Which pixels produced this booking?" is answerable.
  - Alert on: a drop in automation rate; a supplier's monthly total deviating from its 3-month average; any registered invoice with no matching source file; **any `AMOUNT_MISMATCH` from the API at all**, since after L1 that is definitionally a bug in my checker.
  - Monthly: sample N auto-posted invoices for human audit and track field-level error rate. `ground_truth.json` doubles as a regression test whenever the model version changes.

**The risk I designed against:** **over-trust.** The worst realistic outcome is staff rubber-stamping the queue, so a benign 受領 stamp does *not* route to a human — a noisy queue trains people to ignore it, recreating the exact failure we were hired to prevent. Also live: **silent model drift** (a provider updates a model and behaviour shifts with no error), which is what the eval harness exists to catch.

## 8. What you would do with another 8 hours

1. **Make the eval set hard enough to fail.** All five models scored 100% on all 12 documents, which says the *eval set* is exhausted, not that the problem is solved — a benchmark nothing fails cannot rank anything. I would attack it with skewed phone photos, fax-quality scans, two invoices stapled into one PDF, an unseen layout, a 40-line invoice, red-stamp bleed-through and 平成/昭和 dates, then re-run the model comparison and expect the tie to break. **First, because every number in this document rests on twelve documents from one generator, and I would rather find the failures myself than have the client find them.**
2. **Close the two verification gaps I know about.** A second-opinion pass — re-extract low-confidence documents with a stronger model and diff the readings, so disagreement becomes a confidence signal that costs an extra call only where needed. And validate 登録番号 against the National Tax Agency's public 適格請求書発行事業者 registry, turning supplier identity from an internal lookup into an externally verified fact; it would flag `invoice_10` as genuinely unregistered rather than merely unknown. **Second, because these harden the part the client's money depends on.**
3. **Make the review queue a real workflow.** Persistent state, assignment, an audit trail of who approved what, and a supplier-onboarding request path so `invoice_10` is resolved *inside* the tool instead of by email. **Third, because it only pays off once volume is real — but it decides whether the review burden is 3 staff-hours a month or 15.**
