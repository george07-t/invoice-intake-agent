"""Human review screen.

The queue is deliberately small. Everything that reconciles and resolves cleanly
was already posted without a human; what lands here is only what the pipeline
could not vouch for. A noisy queue trains staff to rubber-stamp it, which would
recreate the exact failure the client hired us to prevent.

For each item the operator sees the page image and the extracted fields side by
side, every field is editable, and the checks re-run live as they type - so
approving is a positive act on verified data, not a click-through.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import streamlit as st

from invoice_intake.config import RESULTS_PATH, SETTINGS
from invoice_intake.ledger import Ledger, LedgerEntry
from invoice_intake.models import NormalisedInvoice, NormalisedLine
from invoice_intake.pipeline import check_duplicates
from invoice_intake.register import AccountingClient
from invoice_intake.verify import verify

st.set_page_config(page_title="Invoice review", page_icon="🧾", layout="wide")

SEVERITY_ICON = {"blocker": "🛑", "warning": "⚠️", "info": "ℹ️"}
DECISION_BADGE = {
    "AUTO_POST": ("✅", "Auto-posted"),
    "REVIEW": ("⚠️", "Needs review"),
    "BLOCKED": ("🛑", "Blocked"),
}


@st.cache_resource
def get_client() -> AccountingClient:
    return AccountingClient(SETTINGS)


def load_results() -> list[dict]:
    if not RESULTS_PATH.exists():
        return []
    return json.loads(RESULTS_PATH.read_text(encoding="utf-8"))


def save_results(results: list[dict]) -> None:
    RESULTS_PATH.write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def to_invoice(data: dict) -> NormalisedInvoice:
    return NormalisedInvoice.model_validate(data)


# ---------------------------------------------------------------------------

results = load_results()

st.title("🧾 Invoice review queue")

if not results:
    st.warning("No results yet. Run `python run.py demo` first.")
    st.stop()

client = get_client()

# -- summary strip ----------------------------------------------------------
posted = [r for r in results if r.get("registered")]
review = [r for r in results if r["decision"] == "REVIEW" and not r.get("registered")]
blocked = [r for r in results if r["decision"] == "BLOCKED"]

c1, c2, c3, c4 = st.columns(4)
c1.metric("Processed", len(results))
c2.metric("Registered", len(posted))
c3.metric("Awaiting review", len(review))
c4.metric("Blocked", len(blocked))

st.caption(
    f"Model: `{SETTINGS.llm_model or 'not set'}` · "
    f"Total estimated cost: ${sum(r.get('cost_usd', 0) for r in results):.4f} · "
    f"Auto-post ceiling: ¥{SETTINGS.auto_post_max_total:,} · "
    f"Rounding tolerance: ¥{SETTINGS.total_tolerance_jpy:,}"
)

# -- queue ------------------------------------------------------------------
with st.sidebar:
    st.header("Queue")
    show = st.radio(
        "Show",
        ["Needs attention", "All", "Registered only"],
        label_visibility="collapsed",
    )
    if show == "Needs attention":
        visible = [r for r in results if not r.get("registered")]
    elif show == "Registered only":
        visible = posted
    else:
        visible = results

    if not visible:
        st.success("Nothing in this view.")
        st.stop()

    labels = []
    for r in visible:
        icon, _ = DECISION_BADGE.get(r["decision"], ("•", ""))
        if r.get("registered"):
            icon = "✅"
        labels.append(f"{icon} {r['source_file']}")

    choice = st.radio("Invoice", labels, label_visibility="collapsed")
    selected = visible[labels.index(choice)]

index = results.index(selected)
invoice_data = selected.get("invoice")

icon, label = DECISION_BADGE.get(selected["decision"], ("•", selected["decision"]))
st.subheader(f"{icon} {selected['source_file']} — {label}")

if selected.get("registered"):
    st.success(f"Registered as **{selected['accounting_id']}** — no further action needed.")

if invoice_data is None:
    st.error(f"Extraction failed: {selected.get('error')}")
    for issue in selected.get("issues", []):
        st.write(f"{SEVERITY_ICON.get(issue['severity'], '•')} **{issue['code']}** — {issue['message']}")
    st.stop()

left, right = st.columns([5, 6], gap="large")

# -- the document -----------------------------------------------------------
with left:
    st.markdown("##### Source document")
    for page in selected.get("page_images", []):
        path = Path(page)
        if path.exists():
            st.image(str(path), use_container_width=True)
        else:
            st.info(f"Page image missing: {page}")

# -- the extraction ---------------------------------------------------------
with right:
    st.markdown("##### Extracted data")
    st.caption("Every field is editable. Checks re-run as you type.")

    h1, h2 = st.columns(2)
    invoice_number = h1.text_input("請求書番号 / Invoice no.", invoice_data["invoice_number"])
    partner_code = h2.text_input("Partner code", invoice_data.get("partner_code") or "")

    d1, d2 = st.columns(2)
    issue_date = d1.text_input("発行日 / Issue date", invoice_data["issue_date"])
    due_date = d2.text_input("お支払期日 / Due date", invoice_data["due_date"])

    st.text_input("Supplier", invoice_data["supplier_name"], disabled=True)
    st.caption(
        f"登録番号 {invoice_data.get('supplier_registration_no') or '—'} · "
        f"matched by `{invoice_data.get('partner_match_method')}`"
    )

    st.markdown("###### 品名・摘要")
    edited_lines = st.data_editor(
        [
            {
                "description": line["description"],
                "quantity": line["quantity"],
                "unit": line["unit"],
                "unit_price": line["unit_price"],
                "amount": line["amount"],
                "tax_code": line["tax_code"],
            }
            for line in invoice_data["lines"]
        ],
        num_rows="dynamic",
        use_container_width=True,
        column_config={
            "amount": st.column_config.NumberColumn("金額", format="%d"),
            "unit_price": st.column_config.NumberColumn("単価", format="%d"),
            "quantity": st.column_config.NumberColumn("数量", format="%d"),
            "tax_code": st.column_config.SelectboxColumn("税", options=["T10", "T08"]),
        },
        key=f"lines_{selected['source_file']}",
    )

def _editor_rows(edited) -> list[dict]:
    """Normalise st.data_editor output to a list of plain dicts.

    It returns a DataFrame for DataFrame input and a list for list input,
    depending on Streamlit version. Handle both rather than betting on one.
    """
    if hasattr(edited, "to_dict"):
        return edited.to_dict(orient="records")
    return list(edited)


# -- live re-verification ---------------------------------------------------
candidate = to_invoice(invoice_data)
candidate.invoice_number = invoice_number.strip()
candidate.partner_code = partner_code.strip() or None
candidate.issue_date = issue_date.strip()
candidate.due_date = due_date.strip()


def _opt_int(value) -> int | None:
    """Editor cell -> int or None.

    st.data_editor hands numeric columns back through pandas, which has no
    integer NaN: a blank 数量 / 単価 arrives as float('nan'), NOT as None.
    Feeding that to an `int | None` field raises a pydantic finite_number
    error, so the 式 rows that legitimately leave those cells empty - exactly
    the invoices most likely to be sitting in this queue - would crash the
    screen on open.
    """
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return int(number)


candidate.lines = [
    NormalisedLine(
        description=str(row.get("description") or "").strip() or "明細",
        quantity=_opt_int(row.get("quantity")),
        unit=str(row.get("unit") or "式"),
        unit_price=_opt_int(row.get("unit_price")),
        amount=_opt_int(row.get("amount")) or 0,
        tax_code=str(row.get("tax_code") or "T10"),
    )
    for row in _editor_rows(edited_lines)
]

from invoice_intake.normalize import compute_tax, subtotal_by_code  # noqa: E402

candidate.subtotal = sum(line.amount for line in candidate.lines)
_per_code, candidate.tax_amount = compute_tax(
    subtotal_by_code([(line.amount, line.tax_code) for line in candidate.lines])
)
candidate.total_amount = candidate.subtotal + candidate.tax_amount

live_issues = verify(candidate, SETTINGS.total_tolerance_jpy)

# verify() has no view of what is already registered, so duplicate detection
# must be re-run here against the ledger - using the SAME function the pipeline
# uses, not a copy of it. Without this the screen tells the operator a known
# duplicate "passes all checks" and offers to register it, which is the exact
# double payment this system exists to prevent.
dup_issues, dup_of = check_duplicates(
    Ledger(), candidate, exclude_source=selected["source_file"]
)
live_issues += dup_issues

blockers = [i for i in live_issues if i.severity == "blocker"]

st.divider()
m1, m2, m3 = st.columns(3)
m1.metric("小計 Subtotal", f"¥{candidate.subtotal:,}",
          delta=None if candidate.subtotal == (candidate.printed_subtotal or candidate.subtotal)
          else f"printed ¥{candidate.printed_subtotal:,}")
m2.metric("消費税 Tax", f"¥{candidate.tax_amount:,}")
m3.metric("合計 Total", f"¥{candidate.total_amount:,}",
          delta=None if candidate.total_amount == (candidate.printed_total or candidate.total_amount)
          else f"printed ¥{candidate.printed_total:,}")

st.markdown("##### Checks")
if not live_issues:
    st.success("All checks pass.")
for issue in live_issues:
    text = f"{SEVERITY_ICON[issue.severity]} **{issue.code}** — {issue.message}"
    if issue.severity == "blocker":
        st.error(text)
    elif issue.severity == "warning":
        st.warning(text)
    else:
        st.info(text)

# -- action -----------------------------------------------------------------
st.divider()
a1, a2 = st.columns([1, 3])

already = bool(selected.get("registered"))
disabled = already or bool(blockers) or not candidate.partner_code

if a1.button(
    "✅ Approve and register",
    type="primary",
    disabled=disabled,
    use_container_width=True,
):
    registration = client.register(candidate.to_payload())
    if registration.ok:
        Ledger().record(
            LedgerEntry(
                source_file=selected["source_file"],
                partner_code=candidate.partner_code or "",
                invoice_number=candidate.invoice_number,
                issue_date=candidate.issue_date,
                total_amount=candidate.total_amount,
                accounting_id=registration.accounting_id,
            )
        )
        results[index]["registered"] = True
        results[index]["accounting_id"] = registration.accounting_id
        results[index]["decision"] = "AUTO_POST"
        results[index]["invoice"] = candidate.model_dump()
        save_results(results)
        st.success(f"Registered as {registration.accounting_id}")
        st.rerun()
    else:
        st.error(f"**{registration.error_code}** — {registration.error_message}")
        st.caption(registration.action or "")
        if registration.error_details:
            st.json(registration.error_details)

with a2:
    if already:
        st.caption("Already registered.")
    elif blockers:
        st.caption(
            f"Blocked by {len(blockers)} unresolved check(s). "
            "Correct the data above, or resolve the issue outside this tool "
            "(for example, ask accounting to add the supplier)."
        )
    elif not candidate.partner_code:
        st.caption("No partner code. A supplier must exist in the master before registering.")
    else:
        st.caption("All checks pass — approving will register this invoice.")

with st.expander("Audit detail"):
    st.json(
        {
            "source": selected["source_file"],
            "kind": selected["kind"],
            "model": SETTINGS.llm_model,
            "confidence": selected.get("confidence"),
            "prompt_tokens": selected.get("prompt_tokens"),
            "completion_tokens": selected.get("completion_tokens"),
            "cost_usd": selected.get("cost_usd"),
            "seconds": selected.get("seconds"),
            "duplicate_of": selected.get("duplicate_of"),
            "payload_that_would_be_sent": candidate.to_payload(),
        }
    )
