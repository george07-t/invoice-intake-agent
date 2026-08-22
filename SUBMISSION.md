# Submission

- Name: George Tonmoy Roy
- Submission date (YYYY-MM-DD): 2026-08-22
- Hours actually spent: 9
- Repository / how to run it: **https://github.com/george07-t/invoice-intake-agent**

```bash
uv sync                        # or: pip install -r requirements.txt
cp .env.example .env           # set LLM_API_KEY / LLM_BASE_URL / LLM_MODEL
uv run python run.py demo      # the single command
```

`run.py demo` starts the mock accounting API, processes all 12 invoices, prints a summary, and opens the review screen. `python selftest.py` runs the whole pipeline with no API key and no model call.

## 1. Understanding the request

**The problem the client described:** staff retype invoices by hand, and month-end close means overtime.

**The problem I solved:** the email also says what actually went wrong. *"Last month a typo nearly caused us to pay the same invoice twice."* Manual AP entry fails in two ways, and only one of them is about speed:

| Failure | Cost |
|---|---|
| The same invoice keyed twice (re-sent, or arriving once as PDF and once as a scan) | Pay twice |
| A transposed digit, or the wrong supplier matched | Pay the wrong amount, or the wrong company |

If I only remove the typing, I also remove the person who was looking at the page, and the second problem gets worse. So the rule I built to is: **auto-post only what the system can prove; stop everything else and say why.** Speed follows from that. It is not the target.

The samples support this reading. `invoice_07.jpg` is a scan of the same invoice as `invoice_01.pdf`: same supplier, same number, same ¥334,400. The double-payment case is in the data on purpose.

## 2. What you would have asked the client

| What you wanted to ask | The assumption you made | Why |
|---|---|---|
| Does registering an invoice trigger payment? | No. Registration ≠ payment; a human approves the payment run. | Sets how much an extraction error can cost, and therefore how much I can auto-post. If registration paid people, I would auto-post nothing. |
| Who adds a new supplier to the partner master? | Only accounting. Unknown suppliers queue; no code is ever guessed. | Master-data changes have tax consequences. `invoice_10` is this case. |
| When handwriting contradicts print, which wins? | Print wins for booking. A handwritten change to **payment details** blocks. | `invoice_08` has a red pen change to the お振込先 bank account. That is the standard invoice-fraud pattern. |
| Do quotations, statements or credit notes arrive too? | No. Everything inbound is a payable invoice. | A monthly statement booked as an invoice double-counts a whole month. Needs a document-type classifier before a real mailbox. |
| Is there a value above which everything gets reviewed? | Yes, ¥1,000,000, configurable. | Where the automation/human line sits is the client's call, not mine. It is one env var. |
| May invoice images leave our network? Any 電子帳簿保存法 duties? | Not in production. Prototyped on a hosted model, documented the on-premise path. | Free tiers train on submitted content, and the Act imposes retention duties. This blocks a real rollout. |

## 3. Scoping decisions

**What you built**

| Piece | Detail |
|---|---|
| Ingest | Text-layer PDF, image-only PDF, JPG. Multi-page kept as one invoice (`invoice_02.pdf` = 2 pages, 26 lines, totals on page 2) |
| Extraction | Any OpenAI-compatible vision endpoint, returning a verbatim transcription |
| Normalisation | 令和 dates, △ negatives, 全角 digits, per-line tax codes. All in Python |
| Verification | Four layers, arithmetic reconciliation as the primary check (§5) |
| Supplier matching | 登録番号 → alias → name → fuzzy → blocked |
| Duplicate gate | Exact match, plus near-duplicate for a re-issue under a new number |
| Registration | Every documented error code mapped to an operator action |
| Review screen | Page image beside editable fields, checks re-run live, approve-and-post |
| Tests | `ground_truth.json` hand-transcribed before any model ran, `evaluate.py`, 73 unit tests, `selftest.py` (37 assertions, no LLM) |

**What you left out, and why**

Ordering principle: time went to whatever decides if money moves correctly. Anything that only changes how the work looks was cut.

| Cut | Why |
|---|---|
| A React front end | Does not affect whether an invoice books correctly. That day went into verification and into the wording of the review screen instead |
| Parallelism / async | 12 invoices run in about a minute. Pure engineering |
| A database | JSONL is right at this scale. First thing to replace at volume |
| Auth / multi-user | Standard work, proves nothing about this problem |
| Second-opinion re-extraction | Useful (§8), but I would rather the first answer be checkable |
| Email / folder-watch intake | Depends on an answer I do not have (§2) |
| 登録番号 lookup at the tax agency | High value, real public API, no budget left (§8) |
| Cross-file page grouping | One invoice split across two separate files is not detected. Not in this data; flagged rather than hidden |
| Docker | The brief asks for one command, not one container |

I did not cut the ground-truth eval or the verification layer. Both are scored, both are hard to fake, and the eval caught a mistake of my own (§5).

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

| Choice | Reason |
|---|---|
| **The model transcribes, Python interprets** | Every value comes back as the literal string on the page: `"△30,000"`, `"令和8年2月5日"`. Signs, era conversion and all arithmetic happen in `normalize.py`, which is pure and unit-tested. Asking the model for `-30000` or `2026-02-05` would put the two hardest cases in this set beyond testing. It also means changing model cannot change how money is calculated. |
| **Python** | The mock API is Python, PyMuPDF only exists here, and Pydantic gives schema-enforced model output plus validation in one object. |
| **PyMuPDF** | Not interchangeable. The three text-layer PDFs use non-embedded Adobe-Japan1 CID fonts. On these exact files: `pdftotext` → `Unknown character collection 'Adobe-Japan1'`, garbage out. `pypdf` → same cause, unreliable. PyMuPDF → clean, correctly ordered Japanese. Use the obvious tool and the three *easiest* invoices silently return nothing. |
| **Image-first, even where a text layer exists** | 税率 is a column, △ is a glyph, 御請求金額 is a region, and handwriting only exists in pixels. Where a text layer is available it goes alongside the image as a spelling aid, with the model told the pixels win. One code path instead of two. |
| **OpenAI-compatible interface** | Three env vars switch between OpenRouter, Gemini's compatibility layer, OpenAI, or local vLLM/Ollama. Structured output is negotiated at runtime: strict JSON schema → loose schema → JSON mode → prompt only. |

**Which model, and why**

A ground-truth set exists, so this is measurable rather than a matter of opinion. `compare_models.py` runs all 12 invoices through each candidate against a clean accounting system and scores it. Run 2026-08-21 via OpenRouter:

| Model | fields | routing | $/1,000 | s/invoice |
|---|---:|---:|---:|---:|
| **`qwen/qwen3-vl-32b-instruct`** | **100%** | **100%** | **0.64** | 13.3 |
| `google/gemini-3.1-flash-lite` | 100% | 100% | 1.79 | 5.6 |
| `qwen/qwen3-vl-235b-a22b-instruct` | 100% | 100% | 2.06 | 14.8 |
| `google/gemini-3.7-flash` | 100% | 100% | 4.24 | 13.4 |
| `anthropic/claude-sonnet-5` | 100% | 100% | 24.19 | 10.7 |

All five tied at 100%. I read that as my eval set being too easy, not as five endorsements. Twelve clean documents from one generator do not separate current vision models. Since accuracy eliminated nobody, cost and latency were the only things left to choose on, and there the spread is 38×. I took the cheapest. It is also a document/CJK-specialised VLM rather than a general model, which is the right starting assumption for this work.

Two findings worth keeping:

- `gemini-3.1-flash-lite` is 2.4× faster at ~3× the cost. That is the swap if latency ever matters more than unit price.
- `gemini-3.7-flash` used 17,834 output tokens against ~6,900 for everything else. It is a reasoning model and bills its thinking as output. That accounts for its entire 6.6× premium and bought no measurable accuracy. Published $/M prices do not tell you this. You have to run it.

I used a paid endpoint. A free tier is allowed, but free tiers generally train on submitted content, which is not acceptable for a client's supplier invoices.

**What I decided against**

| Rejected | Why |
|---|---|
| PaddleOCR / PaddleOCR-VL | Solves the wrong half. It returns text and boxes, not invoice fields, so I would still need an LLM for 税率 columns, 令和 dates, △ signs and alias matching. It adds a stage rather than replacing one. Japanese handwriting is also its weakest area, and the most important annotation here is a handwritten bank-account change. It comes back if images may not leave the network, which is why the extractor sits behind one interface. |
| A local VLM | The dev machine has a 2 GB GPU. Documented as the data-residency path rather than claimed as tested. |
| Template / zonal extraction | Five suppliers, three layouts, and layouts change without notice. Templates are roughly what the client already has. |
| Sending my own totals to satisfy the API | Would always return 2xx, and that is the trap: a misread line amount gives internally consistent but wrong figures, which the API accepts. Recalculated values go out only after being checked against the printed totals. |
| A custom front end | ~450 lines of Streamlit covers the whole screen. The time saved went into what the screen *says*: every check is a sentence with an action, not a code. `DUPLICATE_INVOICE` renders as "This invoice has already been paid" plus what to do about it. Registering asks for confirmation and states what will happen. No button is greyed out without the reason printed under it. A prettier screen showing `SUPPLIER_TOTAL_INCONSISTENT` helps nobody. |

## 5. How you used AI, and how you checked it

**What you delegated to AI**

One job: **read the page**. Given page images, return a verbatim transcription: header fields, every row of the item table, the summary block, the footer number, and any handwriting as a separate annotation list. The model does no arithmetic, no date conversion, no sign interpretation, no supplier matching, and makes no decision about registering.

The prompt names the failure modes I expected: keep △ signs, leave 令和 unconverted, the 御中 company is the recipient and not the supplier, blank 数量/単価 are `null` and never `1`, 税率 is per row, several images may be one invoice, handwriting is never a line item.

**How you verified the output**

| Layer | Check | Catches |
|---|---|---|
| L0 | Pydantic types and formats | Malformed output |
| **L1** | **Recompute subtotal, per-code `floor()` tax and total from the lines; compare against the printed 小計 / 消費税 / 合計** | **Any wrong digit in the money path** |
| L2 | Header invoice number vs the footer invoice number; 御請求金額 box vs printed 合計 | Misread invoice numbers |
| L3 | Supplier in master, `due_date ≥ issue_date`, 軽減税率 plausibility, duplicate gate | Wrong supplier, wrong dates, double payment |

L1 is the primary check for three reasons:

1. It compares two independently printed regions of the page: the line table against the summary block. The model is not marking its own homework.
2. It is byte-identical to `_check_business_rules` in `accounting_api.py`, including the per-code `math.floor`. Passing locally guarantees no `AMOUNT_MISMATCH` on POST, so an opaque remote 422 becomes a local, explainable failure.
3. It costs nothing and needs no second model call.

**Measured:** live run with `qwen/qwen3-vl-32b-instruct` scored **96/96 fields and 12/12 routing decisions** against `ground_truth.json`, including `invoice_02`'s 26 lines, `invoice_11`'s 令和8年 and `invoice_12`'s `△30,000`. Three runs at temperature 0 gave identical values with different output-token counts, so they were separate generations rather than cache hits.

I would not call that an accuracy figure. It is 12 documents from one generator. The honest version is "no detected error on this set", and the detector was itself wrong once.

**A case where the AI got it wrong**

On this set it did not. Every error I found was mine. The guard is there anyway: `selftest.py` injects the failure I expect (`invoice_12`'s △ dropped, so the discount adds instead of subtracting) and asserts the lines then sum to ¥600,000, the arithmetic check fires, confidence drops to 0.0, and the blame is not put on the supplier. It never reaches the API.

The real error was in my ground truth. I recorded `invoice_09` as internally consistent. The pipeline disagreed. At 450 DPI the page does print 小計 134,088 + 消費税 13,408 = **147,497**, off by ¥1, because the supplier taxed each line and rounded while printing tax computed on the floored subtotal. I had ticked that total without doing the addition. The checker had not.

That changed the design: the system now separates "we misread it" from "the supplier's own arithmetic disagrees". Telling a clerk the totals mismatch would send them looking for an OCR bug that does not exist.

## 6. Integrating with the accounting system

Constraints handled:

- Dates coerced to `YYYY-MM-DD` from three printed formats plus imperial-era years
- Amounts as integer JPY, never decimals
- Tax as a per-line `T08`/`T10` code, with the API's per-code floor replicated exactly
- `quantity` / `unit_price` left `null` on 式 lines rather than invented
- `partner_code` only ever taken from `GET /partners`

Nothing is blind-retried. A `422 AMOUNT_MISMATCH` after L1 passed would mean my own check has a bug, so it is raised rather than hidden behind a retry.

**The failure that is not an error.** If the connection drops or the server returns 5xx after a POST, I do not know whether the invoice was committed. Retrying is how a system built to stop double payment causes one. Reporting failure loses the ledger row and lets the next run post it again. The spec is fixed so there is no `Idempotency-Key`, so the client reconciles against `GET /invoices` on the same key the API enforces uniqueness on, and returns three separate outcomes: committed (recorded, not resent), not committed (safe to retry), or cannot tell (do not retry).

Live run below. All 12 documents, 125 s, $0.0078. Every `ACC-` id came back from the mock system. Reproducible with no API key via `python run.py run --mock`.

| Invoice | Result | How you handled it |
|---|---|---|
| invoice_01.pdf | `ACC-0001` | Clean. CID-font text layer read via PyMuPDF |
| invoice_02.pdf | **Review** → registered | 2 pages, 26 lines, totals on page 2. Everything passed; held only because ¥1,560,988 is over the auto-post ceiling |
| invoice_03.pdf | `ACC-0002` | Mixed 8%/10% assigned per line, tax floored per code |
| invoice_04.jpg | `ACC-0003` | 受領 stamp logged as an annotation, not booked, and not escalated. A benign stamp should not cost a human |
| invoice_05.jpg | `ACC-0004` | Two 式 lines with blank 数量/単価 sent as `null` |
| invoice_06.jpg | `ACC-0005` | Supplier printed only as the alias ヤマダ製作所; resolved by 登録番号 |
| invoice_07.jpg | **Blocked** | Duplicate of `invoice_01.pdf`, arriving as a rotated scan. Caught before POST, so the operator sees which file it duplicates and its `ACC-` id instead of a bare 409 |
| invoice_08.jpg | **Review** → registered | Numbers reconcile perfectly. Held for the red pen change to the お振込先 bank account, with the fraud pattern and the callback procedure named. The API carries no bank details, so registering is safe. Losing the note would not be |
| invoice_09.pdf | **Review** | Image-only PDF, read fine. Off by +¥1 (§5). Reported as the supplier's arithmetic, stating the ¥147,496 that will be booked. A human accepts it or queries the supplier |
| invoice_10.jpg | **Blocked** | 新星ロジスティクス is not in the partner master. No code guessed. Queued for accounting to onboard |
| invoice_11.jpg | `ACC-0006` | 令和8年 → 2026 in Python, not by the model |
| invoice_12.jpg | `ACC-0007` | 値引き `△30,000` parsed as −30,000; subtotal reconciles |

**7 auto-posted with no human, 3 held, 2 blocked.** Once a reviewer approves `invoice_02` and `invoice_08`, 9 are registered. `invoice_09` needs a real ¥1 decision. `invoice_07` and `invoice_10` correctly never register.

## 7. Cost, limits, and risk in production

- **Cost per invoice**: **$0.00065 ≈ ¥0.1**. Measured: 47,135 input and 6,893 output tokens across 12 documents, so 3,928 in / 574 out each. My estimate beforehand was ~50% low on input, because a rendered page image costs more than I assumed, and 2× low on output for the reasoning model I first tried. Published $/M prices are not a costing method.
- **Monthly cost at 1,000 invoices per month**: **≈ $0.65**. Even the most expensive model tested lands at ≈ $24, so model spend is not worth managing. The real cost is human review time: roughly 8 staff-hours a month, about 400× the model spend. That means the number to optimise is automation rate (currently **58% straight-through**, against a published AP best-in-class of ~35%), and it means never trading accuracy for token cost.
- **Processing time per invoice**: **9–11 s** measured, one model call, sequential. 110–129 s for all 12. At 1,000 invoices that is ~3 hours sequentially, or ~18 minutes at 10-way concurrency, which the pipeline does not do yet. Rate limits will bite before compute does.
- **Where this breaks first**:
  1. **Partner-master drift.** `invoice_10` is not an edge case, it is the steady state. Without supplier onboarding in the workflow, the blocked queue grows and the automation rate falls quietly.
  2. **Pages, not invoices.** A 20-page construction invoice is 20 images. Output tokens and per-line error probability both scale with row count.
  3. **The mock is not the real system.** In-memory, no bulk endpoint, trivial auth, no idempotency key.
  4. **JSONL ledger and sequential processing.** Fine at 1,000/month, wrong at 50,000.
  5. **A negative marked only in red ink.** 弥生 and freee both document colour as a valid negative marker. Text cannot carry it, so the line reads positive. L1 catches the consequence but reports it as an unexplained mismatch. Finding the cause needs colour analysis.
- **How you would find out if something was registered incorrectly**:
  - Reconcile `GET /invoices` against the local ledger after every run: count, totals, ids.
  - `output/audit.jsonl` traces every registered record back to its source file, page image, model and token cost. "Which pixels produced this booking?" is answerable.
  - Alert on a falling automation rate, a supplier's monthly total drifting from its 3-month average, any registered invoice with no source file, and **any `AMOUNT_MISMATCH` at all**, which after L1 can only be a bug in my checker.
  - Monthly, sample auto-posted invoices for human audit and track field-level error rate. `ground_truth.json` is also the regression test to re-run on every model change.

The risk I designed against is **over-trust**. The worst realistic outcome is staff rubber-stamping the queue, which is why a benign 受領 stamp does not route to a human. A noisy queue teaches people to ignore it, and that recreates the failure we were hired to prevent. **Silent model drift** is the other one. A provider updates a model, behaviour shifts, nothing errors. That is what the eval harness is for.

## 8. What you would do with another 8 hours

1. **Make the eval set hard enough to fail.** All five models scored 100% on all 12 documents, so the eval set is exhausted rather than the problem being solved. I would add skewed phone photos, fax-quality scans, two invoices stapled into one PDF, an unseen layout, a 40-line invoice, red-stamp bleed-through and 平成/昭和 dates, then re-run the comparison and expect the tie to break. First, because every number in this document rests on twelve files from one generator.
2. **Close the two verification gaps.** Re-extract low-confidence documents with a stronger model and diff the readings, so disagreement becomes a confidence signal that only costs extra where it is needed. Then validate 登録番号 against the National Tax Agency's public 適格請求書発行事業者 registry, which would flag `invoice_10` as genuinely unregistered rather than merely unknown. Second, because both harden the part the client's money depends on.
3. **Make the review queue a real workflow.** Persistent state, assignment, a record of who approved what, and a supplier-onboarding request so `invoice_10` gets resolved inside the tool instead of over email. Third, because it only pays off at real volume. But it decides whether review is 3 staff-hours a month or 15.
