# Invoice Intake

[![CI](https://github.com/george07-t/invoice-intake-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/george07-t/invoice-intake-agent/actions/workflows/ci.yml)

Automated intake of Japanese supplier invoices (請求書) into the accounting system,
with verification and a human review gate.

Reads PDFs and scans, extracts structured data with a vision model, **verifies the
result against arithmetic the model never sees**, resolves the supplier against the
partner master, blocks duplicates, and registers what it can vouch for. Everything
else goes to a review screen with the reason stated.

---

## What it looks like

![Queue overview](screenshots/01-queue-overview.png)

One `python run.py demo`: 12 invoices in, 7 registered with no human involved,
3 held for review, 2 blocked — model and total cost stated on screen.

![Duplicate blocked](screenshots/02-duplicate-blocked.png)

**The client's actual problem.** `invoice_07.jpg` is a rotated scan of an invoice
already registered as a PDF. It is caught *before* the POST, and the operator is
told which file it duplicates and under which `ACC-` id. Approve is disabled.

![Bank detail change flagged](screenshots/03-bank-change-flagged.png)

`invoice_08.jpg` reconciles perfectly and is held anyway, because of the handwritten
red change to the お振込先 bank account — the classic invoice-fraud vector. Note the
式 line correctly carrying no quantity rather than an invented `1`.

More detail in [`screenshots/README.md`](screenshots/README.md).

---

## Quick start

Dependencies are managed with [uv](https://docs.astral.sh/uv/). It creates the
virtualenv, installs from `uv.lock`, and runs the command — no `activate` step,
and the same resolved versions CI uses.

```bash
uv sync                       # creates .venv from uv.lock
cp .env.example .env          # Windows: copy .env.example .env
#   ... put your LLM_API_KEY / LLM_BASE_URL / LLM_MODEL in .env ...

uv run python run.py demo     # <- the single command
```

`run.py demo` starts the mock accounting API, clears any previous state,
processes every invoice in `invoices/`, prints a summary, and opens the review screen.

<details>
<summary>No uv? pip works too</summary>

```bash
python -m venv .venv && .venv/Scripts/activate   # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
python run.py demo
```

`requirements.txt` is kept in step with `pyproject.toml` by hand. `pyproject.toml`
is the source of truth; the pip path exists so nothing here *requires* uv.
</details>

### Verify your setup first — no API key needed

```bash
uv run python run.py check   # config, input files, accounting API reachability
uv run pytest                # 73 tests, no network at all
uv run python selftest.py    # full pipeline test with NO LLM call and NO API key
```

Two layers of test, both free to run:

- **`tests/`** — 73 tests. `test_normalize.py` covers the deterministic layer
  the model is deliberately not trusted with: negative markers (`△ ▲ ー －`),
  the 改ざん防止 security frame (`¥12,000-` is **positive**), era dates, and the
  per-tax-code floor. `test_review_guards.py` pins two bugs the review *screen*
  had that the pipeline tests could never see — see `SUBMISSION.md` §5.
  `test_operations.py` pins the write path: a POST whose outcome is unknown must
  never be guessed at, and the rounding tolerance must never stretch to cover a
  subtotal or tax mismatch.
- **`selftest.py`** — the entire pipeline against the real accounting API using
  hand-written transcriptions of the six hardest invoices. It proves
  normalisation, verification, partner resolution, duplicate detection, routing
  and registration all work before a single token is spent, and it injects a
  corrupted `△30,000` to assert the arithmetic check actually fires.

---

## Configuring the model

Any **OpenAI-compatible** endpoint works. Only three variables are provider-specific:

```ini
LLM_API_KEY=...
LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_MODEL=qwen/qwen3-vl-32b-instruct
```

| Provider | `LLM_BASE_URL` | Example `LLM_MODEL` |
|---|---|---|
| OpenRouter | `https://openrouter.ai/api/v1` | `qwen/qwen3-vl-32b-instruct` |
| Google (OpenAI compat) | `https://generativelanguage.googleapis.com/v1beta/openai/` | `gemini-3.7-flash` |
| OpenAI | `https://api.openai.com/v1` | `gpt-5-mini` |
| Local (vLLM / LM Studio / Ollama) | `http://localhost:11434/v1` | `qwen2.5vl:7b` |

The model must support **image input**. Structured output is negotiated
automatically: the client tries strict JSON schema, then loose JSON schema, then
JSON mode, then falls back to prompt-only extraction — so it works against endpoints
with varying levels of support.

### Which model?

Don't take a recommendation on faith — measure it:

```bash
python compare_models.py                       # benchmark the default shortlist
python compare_models.py --models a b c        # specific OpenRouter model ids
python compare_models.py --budget 0.50         # stop before spending $0.50
```

Each model gets a clean accounting system and ledger, processes all 12 invoices, and
is scored against `ground_truth.json`. The table reports **measured field accuracy
next to measured cost per 1,000 invoices**, using live OpenRouter prices, and lists
every miss per model.

### Measured results

All 12 invoices, scored against `ground_truth.json`, run 2026-08-21:

| Model | fields | routing | $/1,000 | s/invoice |
|---|---:|---:|---:|---:|
| **`qwen/qwen3-vl-32b-instruct`** | **100%** | **100%** | **0.65** | 10.4 |
| `google/gemini-3.1-flash-lite` | 100% | 100% | 1.79 | 5.6 |
| `qwen/qwen3-vl-235b-a22b-instruct` | 100% | 100% | 2.06 | 14.8 |
| `google/gemini-3.7-flash` | 100% | 100% | 4.24 | 13.4 |
| `anthropic/claude-sonnet-5` | 100% | 100% | 24.19 | 10.7 |

**All five tied at 100%** — 96/96 fields and 12/12 routing decisions each.

Read that as a fact about the eval set, not a licence to trust any model. Twelve
clean documents from one generator do not separate current vision models, so this
benchmark could only select on **cost and latency**, where the spread is 38x. It
eliminated nobody. The way to make it discriminate is more documents and harder
ones — skewed phone photos, stapled multi-invoice scans, unfamiliar layouts.

Given the tie, the default is the cheapest, and it is a document/CJK-specialised
VLM rather than a general model. Two things worth carrying forward:

- `gemini-3.1-flash-lite` is **2.4x faster** (5.6 s vs 13.3 s). If latency matters
  more than unit cost, that is the swap, at ~3x the price.
- `gemini-3.7-flash` spent **17,834 output tokens against ~6,900** for the others.
  It is a reasoning model and bills thinking as output — that is the entirety of
  its 6.6x cost premium here, and it bought no measurable accuracy. Published
  $/M prices understate reasoning models; the only way to price one is to run it.

`anthropic/claude-sonnet-5` stays on the list as the escalation target for a
low-confidence second-opinion pass, not for bulk.

---

## All commands

| Command | What it does |
|---|---|
| `python run.py demo` | Everything: API + process + summary + review UI |
| `python run.py run` | Process invoices (API must already be running) |
| `python run.py run --reset` | Clear registered invoices and the ledger first |
| `python run.py run --only invoice_03.pdf` | Process specific files |
| `python run.py run --no-post` | Extract and verify, register nothing |
| `python run.py api` | Run only the mock accounting API |
| `python run.py review` | Open only the review screen |
| `python run.py check` | Config sanity check, no model call |
| `python run.py evaluate` | Score the last run against `ground_truth.json` |
| `python compare_models.py` | Benchmark several models on accuracy **and** cost |
| `uv run pytest` | 73 unit tests (normalisation, review-screen guards, write path) |
| `python selftest.py` | Offline pipeline test, no LLM needed |

Prefix any of the above with `uv run` to use the locked environment.

### Code quality

```bash
uv run ruff check .          # lint + import order
uv run ruff check . --fix    # apply the safe fixes
uv run mypy                  # type check
```

Both are clean, and CI fails on either. `pyproject.toml` explains the two
non-obvious configuration choices: the `RUF001`/`RUF002`/`RUF003`
ambiguous-unicode rules are **off**, because in a codebase about Japanese
invoices `（税込）` is the correct character sequence and not a lookalike for
ASCII; and `accounting_api.py` is excluded from both tools, because
`TAKE_HOME.md` §8 says its behaviour may not be changed and reporting findings
you are not allowed to act on is just noise.

### CI

`.github/workflows/ci.yml` runs on every push to `main` and every pull request:

| Job | What it proves |
|---|---|
| `quality` | ruff and mypy are clean |
| `test` | 73 tests pass on Python 3.11 and 3.12 |
| `pipeline` | **the whole system works end to end** — starts the mock accounting API, runs `selftest.py`, processes all 12 invoices from fixtures, and scores the result against `ground_truth.json` |

The third job is the one worth having. Unit tests can all pass while the
pipeline is broken, so CI drives the real thing — ingest, normalise, verify,
resolve the supplier, detect duplicates, route, POST — with the vision model
replaced by hand-written transcriptions. No API key, no network, no cost, and it
fails if any extracted field or routing decision drifts.

---

## How it works

```
invoices/
  │
  ├─ 1. Classify + render     PyMuPDF. Text-layer PDFs, image-only PDFs and JPGs
  │                           all become page PNGs; a recovered text layer is
  │                           passed to the model as a spelling hint.
  │
  ├─ 2. Extract               One vision call per document, all pages together.
  │                           Returns a VERBATIM transcription - "△30,000",
  │                           "令和8年2月5日" - never interpreted numbers.
  │
  ├─ 3. Normalise             Deterministic Python: era dates, △ negatives,
  │                           全角 digits, ¥ and commas, 税率 -> T08/T10.
  │
  ├─ 4. Verify                L1 arithmetic (primary) · L2 cross-field
  │                           redundancy · L3 business rules.
  │
  ├─ 5. Resolve supplier      登録番号 -> alias -> name -> fuzzy -> UNRESOLVED
  │
  ├─ 6. Duplicate gate        Exact and near-duplicate, checked before POST
  │
  ├─ 7. Route                 AUTO_POST | REVIEW | BLOCKED
  │
  └─ 8. Register + audit      POST /invoices, then a JSONL audit line with
                              model, tokens, cost and every decision made.
```

### The verification check, and why it is that one

The primary check recalculates `subtotal`, per-tax-code `floor()` tax, and `total`
from the extracted line items and compares them against the figures **printed on the
page**. It was chosen because:

- It compares two *independently printed regions* — the line table against the
  summary block. It is not the model marking its own homework.
- One wrong digit anywhere in the money path breaks the identity.
- Every sample invoice is internally consistent (verified by hand), so a mismatch is
  unambiguously *our* extraction error — zero false positives.
- It is byte-identical to `_check_business_rules` in `accounting_api.py`, including
  the per-code `math.floor`. Passing locally therefore **guarantees** no
  `AMOUNT_MISMATCH` on POST, turning an opaque remote 422 into a local, explainable
  pre-flight failure.
- It costs nothing — no second model call.

Its blind spot is anything without an arithmetic invariant: invoice number, dates,
supplier. Those are covered by L2 (the invoice number is printed **twice** on every
sample — header and footer — and both must agree) and L3.

### Routing policy

| Decision | Meaning |
|---|---|
| **AUTO_POST** | Every check passed, supplier resolved by hard evidence (登録番号 or exact name/alias), no actionable annotation, below the materiality ceiling. Registered with no human. |
| **REVIEW** | A human can inspect, correct and approve it from the review screen. |
| **BLOCKED** | Nothing in this tool can make it registerable — a duplicate, or a supplier absent from the master. Needs a decision elsewhere. |

A benign 受領 receipt stamp does **not** force review. Routing every annotated page
to a human makes the queue noisy, and a noisy queue trains staff to rubber-stamp it.

---

## What it reports

The run summary is printed in the metrics an AP team is actually measured on,
next to published industry benchmarks:

```
OPERATIONS (standard AP metrics)
  straight-through processing      58.3%   industry avg 25% / best-in-class 35%
  exception rate                   41.7%   industry avg 14% / best-in-class 9%
  model cost per invoice         $0.0007   manual $10.89 / automated $2.78 (not comparable)
```

The caveats print with the numbers, not underneath them. The exception rate is
high because the sample set is deliberately adversarial, and the cost row is
model spend against a fully-loaded benchmark — so it is deliberately left
uncoloured and unranked rather than presented as a win.

### Two policy dials

| Variable | Default | Effect |
|---|---|---|
| `AUTO_POST_MAX_TOTAL` | `1000000` | Invoices at or above this go to a human regardless of confidence. |
| `TOTAL_TOLERANCE_JPY` | `0` | Yen of *supplier* rounding accepted without a human. Setting `1` books `invoice_09` and moves straight-through processing to 67%. |

Both default to the cautious setting. `TOTAL_TOLERANCE_JPY` applies **only**
where the lines already reconcile to the printed 小計 and the tax already
matches the printed 消費税 — where rounding is the only remaining explanation.
A 小計 or 消費税 mismatch is never tolerated at any setting, because there a
one-yen difference is indistinguishable from a digit the model misread.

---

## Output

| Path | Contents |
|---|---|
| `output/results.json` | Full result per invoice — the review UI reads this |
| `output/ledger.jsonl` | What has been registered, for duplicate detection |
| `output/audit.jsonl` | One line per document: model, tokens, cost, decisions |
| `output/pages/` | Rendered page images |

---

## Layout

```
run.py                  single entry point
pyproject.toml          dependencies, ruff, mypy, pytest config
uv.lock                 locked dependency versions (committed on purpose)
.github/workflows/      CI: lint, type check, tests, end-to-end pipeline
tests/                  unit tests: normalisation, review guards, write path
selftest.py             offline pipeline test (no LLM)
evaluate.py             field-level accuracy vs ground_truth.json
review_app.py           Streamlit human review screen
ground_truth.json       hand-transcribed expected values for all 12 invoices
accounting_api.py       the mock accounting system (unmodified, from TAKE_HOME.md)

invoice_intake/
  config.py             env-driven settings
  models.py             Pydantic schemas (raw transcription + normalised invoice)
  ingest.py             PDF/scan classification, page rendering, text-layer recovery
  extract.py            OpenAI-compatible vision client + structured-output ladder
  normalize.py          era dates, △ negatives, 全角, tax codes  (pure, testable)
  assemble.py           raw transcription -> typed, API-ready invoice
  partners.py           supplier -> partner_code resolution ladder
  verify.py             L1/L2/L3 checks
  ledger.py             duplicate detection + audit trail
  metrics.py            straight-through rate etc. vs published AP benchmarks
  register.py           accounting API client, error-code -> action mapping
  pipeline.py           orchestration and routing policy
```

---

## Notes and known limits

- **PyMuPDF is not interchangeable here.** The three "text layer" PDFs use
  non-embedded Adobe-Japan1 CID fonts. `pdftotext` (poppler) fails on them with
  *"Unknown character collection 'Adobe-Japan1'"*, and `pypdf` is unreliable for the
  same reason. PyMuPDF reads them cleanly.
- **Multi-page grouping is per file.** `invoice_02.pdf` is two pages of one invoice
  and is handled correctly. One invoice split across two *separate files* is not
  detected — see `SUBMISSION.md` §3.
- **The ledger is a JSONL file, not a database.** Fine for this scale; it is the
  first thing to replace at volume.
- **Processing is sequential.** Twelve invoices take about a minute. Parallelism was
  deliberately cut.
- **A negative marked only by red ink is invisible here.** Japanese invoices may
  indicate a negative with colour alone (弥生, freee). Nothing in a text
  transcription carries that, so such a line would be read as positive — and
  caught by the arithmetic check rather than the parser. Detecting it needs
  colour analysis of the rendered page, which is not implemented.
