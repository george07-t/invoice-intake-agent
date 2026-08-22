# Screenshots

Deliverable 3 ("something that shows it running"), captured from the review
screen against a full 12-invoice run.

| File | What it shows |
|---|---|
| `01-queue-overview.png` | The result of one `run.py demo`: **5 of 12 invoices need you — the other 7 were registered automatically.** The queue on the left is grouped by what the operator has to do about each item, not by filename. |
| `02-duplicate-blocked.png` | **The client's actual problem.** `invoice_07.jpg` is a rotated scan of an invoice already registered as a PDF. Caught *before* the POST. The check reads "This invoice has already been paid" rather than `DUPLICATE_INVOICE`, names the file it duplicates and its `ACC-` id, and Approve is disabled — with the reason printed directly under the greyed-out button. |
| `03-bank-change-flagged.png` | `invoice_08.jpg` reconciles perfectly and is held anyway. The scan shows the handwritten red `→ 3471 5 に変更` against the お振込先 bank account and a red 至急. The warning names the control an AP team is expected to run — call back on a number held *before* the request arrived, second-person approval, immutable log — because "confirm with the supplier" is not something a clerk can act on. Note the 式 line correctly carrying `None` for 数量 and 単価 rather than an invented `1`. |

The two held cases are the point. Any pipeline can show green ticks; what
matters is that the invoices which should *not* be paid are stopped, with the
reason stated in language an accounts-payable clerk can act on.

Everything the operator can do is one of three things — approve, correct, or
send it elsewhere — and every check says which of those it needs.
