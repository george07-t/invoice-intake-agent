# Screenshots

Deliverable 3 ("something that shows it running"). Captured from a live run —
`qwen/qwen3-vl-32b-instruct` via OpenRouter, all 12 invoices, $0.0078, 96/96
fields and 12/12 routing decisions against `ground_truth.json`.

| File | What it shows |
|---|---|
| `01-queue-overview.png` | The result of one `python run.py demo`: 12 processed, 7 registered with no human, 3 awaiting review, 2 blocked — with the model and total cost stated on screen. |
| `02-duplicate-blocked.png` | **The client's actual problem.** `invoice_07.jpg` is a rotated scan of the same invoice already registered as a PDF. Caught *before* POST, so the operator is told which file it duplicates and its `ACC-` id. Approve is disabled. |
| `03-bank-change-flagged.png` | `invoice_08.jpg` reconciles perfectly and is still held, because of the handwritten red change to the お振込先 bank account — the classic invoice-fraud vector. Note the 式 line correctly carrying `None` quantity and unit price rather than an invented `1`. |

The two blocked cases are the point. Any pipeline can show green ticks; what
matters is that the invoices which should *not* be paid are stopped, with the
reason stated in terms an AP clerk can act on.
