"""Human review screen.

The queue is deliberately small. Everything that reconciles and resolves cleanly
was already posted without a human; what lands here is only what the pipeline
could not vouch for. A noisy queue trains staff to rubber-stamp it, which would
recreate the exact failure the client hired us to prevent.

WRITTEN FOR AN AP CLERK, NOT FOR ME
-----------------------------------
The person using this screen books invoices for a living and has never read this
codebase. Three consequences run through the whole file:

1. Every check is shown as a sentence with an action, not as an issue code.
   "SUPPLIER_TOTAL_INCONSISTENT" tells the operator nothing they can act on;
   "the invoice does not add up on its own terms - accept the ¥147,496 or query
   the supplier" tells them exactly what to do. The code is still there, in
   small type, because the audit trail needs it.

2. Registering is irreversible and moves money, so it asks first, and the
   confirmation states what will happen rather than "are you sure?".

3. Nothing is ever greyed out silently. If the button is disabled, the reason
   is directly underneath it, in the same glance.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import streamlit as st

from invoice_intake.config import RESULTS_PATH, SETTINGS
from invoice_intake.ledger import Ledger, LedgerEntry
from invoice_intake.models import NormalisedInvoice, NormalisedLine
from invoice_intake.normalize import compute_tax, subtotal_by_code
from invoice_intake.pipeline import check_duplicates
from invoice_intake.register import AccountingClient
from invoice_intake.verify import verify

st.set_page_config(page_title="Invoice review", page_icon="🧾", layout="wide")

# Japanese supplier names and yen amounts do not fit Streamlit's default 244px
# sidebar, and every queue row was wrapping onto a second line - which made the
# list ragged and impossible to scan down.
st.markdown(
    """
    <style>
      section[data-testid="stSidebar"] { width: 330px !important; }
      section[data-testid="stSidebar"] > div { width: 330px !important; }

      /* Queue rows read as a list, not a wall of buttons. Streamlit wraps the
         label in button > div > span > span > [stMarkdownContainer] > p, and
         that wrapper is a centred flex item - so left-aligning the <p> alone
         does nothing. Every level has to be told. */
      section[data-testid="stSidebar"] .stButton > button {
          border: none !important;
          background: transparent !important;
          padding: 0.3rem 0.55rem !important;
          border-left: 3px solid transparent !important;
          border-radius: 4px !important;
          justify-content: flex-start !important;
          text-align: left !important;
      }
      /* Both of these are display:flex with justify-content:center. Setting
         width alone leaves the label centred inside a full-width box. */
      section[data-testid="stSidebar"] .stButton > button > div,
      section[data-testid="stSidebar"] .stButton > button > div > span,
      section[data-testid="stSidebar"] .stButton > button [data-testid="stMarkdownContainer"] {
          width: 100% !important;
          justify-content: flex-start !important;
          text-align: left !important;
      }
      section[data-testid="stSidebar"] .stButton > button p {
          text-align: left !important;
          margin: 0 !important;
          font-size: 0.86rem !important;
          font-weight: 400 !important;
          font-variant-numeric: tabular-nums;
      }
      section[data-testid="stSidebar"] .stButton > button:hover {
          background: rgba(128,128,128,0.10) !important;
      }

      /* Group heading: one compact block instead of a heading plus a caption,
         which cost four lines per group in a column only 330px wide. */
      .queue-group { margin: 0.9rem 0 0.2rem; }
      .queue-group .g-title {
          font-size: 0.72rem; letter-spacing: 0.07em; text-transform: uppercase;
          opacity: 0.75; font-weight: 600;
      }
      .queue-group .g-note { font-size: 0.72rem; opacity: 0.5; }
    </style>
    """,
    unsafe_allow_html=True,
)

SEVERITY_ICON = {"blocker": "🛑", "warning": "⚠️", "info": "ℹ️"}

DECISION_BADGE = {
    "AUTO_POST": ("✅", "Registered automatically"),
    "REVIEW": ("⚠️", "Needs your decision"),
    "BLOCKED": ("🛑", "Cannot be registered here"),
}

# ---------------------------------------------------------------------------
# Issue codes -> language an accounts-payable clerk can act on.
#
# (short title, what to do about it). The message from verify.py carries the
# specifics - amounts, file names - and is shown underneath.
# ---------------------------------------------------------------------------
ISSUE_GUIDE: dict[str, tuple[str, str]] = {
    "DUPLICATE_INVOICE": (
        "This invoice has already been paid",
        "Do not register it again. If you believe the earlier one was wrong, "
        "fix it in the accounting system rather than posting a second copy.",
    ),
    "NEAR_DUPLICATE": (
        "Looks like an invoice you already have, under a new number",
        "Same supplier, same amount, same date. Confirm with the supplier that "
        "this is a re-issue and not a second charge before paying.",
    ),
    "PARTNER_UNRESOLVED": (
        "This supplier is not in the partner master",
        "Only accounting can add a supplier. Send this to them to onboard, then "
        "run the invoice again.",
    ),
    "PARTNER_FUZZY_MATCH": (
        "Supplier matched by name only, not by 登録番号",
        "Check the supplier name against the partner code below before approving.",
    ),
    "PAYMENT_DETAIL_CHANGE": (
        "Someone changed the bank details by hand",
        "Treat as suspected fraud until proven otherwise. Call the supplier on "
        "the number you already hold - not one written on this invoice - and get "
        "a second person to approve the change.",
    ),
    "AMOUNT_CORRECTION": (
        "An amount has been altered by hand",
        "Confirm the correct figure with the supplier before booking anything.",
    ),
    "ANNOTATION_PRESENT": (
        "There is a handwritten note on the page",
        "Recorded for the audit trail only. It does not change what gets booked.",
    ),
    "SUPPLIER_TOTAL_INCONSISTENT": (
        "The invoice does not add up on its own terms",
        "The lines and the tax were read correctly - the supplier's own total is "
        "different. Either accept the figure below, or query it with them.",
    ),
    "SUPPLIER_TOTAL_WITHIN_TOLERANCE": (
        "Rounded to the nearest yen",
        "Within the agreed rounding tolerance, so no action is needed. Noted here "
        "and in the audit trail.",
    ),
    "SUBTOTAL_MISMATCH": (
        "The line items do not add up to the printed 小計",
        "Usually a misread digit. Compare the lines against the image and correct "
        "the wrong one.",
    ),
    "TAX_MISMATCH": (
        "The recalculated 消費税 differs from the printed one",
        "Check the 税率 column on each line - a line on the wrong rate is the "
        "usual cause.",
    ),
    "TOTAL_MISMATCH": (
        "The recalculated total differs from the printed 合計",
        "Compare the amounts against the image and correct whichever is wrong.",
    ),
    "LINE_MATH_MISMATCH": (
        "A line's 数量 × 単価 does not equal its 金額",
        "Check that row against the image. The 金額 is what gets booked.",
    ),
    "INVOICE_NO_FOOTER_MISMATCH": (
        "The invoice number differs between the header and the footer",
        "Read both off the image and enter the correct one.",
    ),
    "INVOICE_NO_FOOTER_MISSING": (
        "No footer invoice number to cross-check against",
        "Confirm the invoice number against the image before approving.",
    ),
    "TOTAL_BOX_MISMATCH": (
        "The two printed totals on the page disagree",
        "御請求金額（税込）and 合計 do not match. Check the image.",
    ),
    "DUE_BEFORE_ISSUE": (
        "The due date is before the issue date",
        "Almost always a misread date. Correct it above.",
    ),
    "DATE_RANGE_IMPLAUSIBLE": (
        "The gap between issue and due date looks wrong",
        "Check both dates against the image.",
    ),
    "DATE_UNPARSEABLE": (
        "A date could not be understood",
        "Enter it above as YYYY-MM-DD.",
    ),
    "REDUCED_RATE_UNEXPECTED": (
        "A line is at 8% but does not look like food or drink",
        "軽減税率 applies to food and drink. Confirm the rate on that line.",
    ),
    "NEGATIVE_LINE": (
        "This invoice contains a negative line",
        "Usually a 値引き discount. Nothing to do - shown so it is not a surprise.",
    ),
    "NO_LINES": (
        "No line items were found",
        "The page could not be read. Enter the lines by hand, or re-scan it.",
    ),
    "ABOVE_MATERIALITY_THRESHOLD": (
        "Above the automatic posting limit",
        "Everything checks out. It is here only because of its size, so it needs "
        "a person to sign it off.",
    ),
    "EXTRACTION_FAILED": (
        "The document could not be read",
        "Check the file opens and is a supplier invoice, then run it again.",
    ),
    "REGISTRATION_RECOVERED": (
        "Already committed - recovered after a connection problem",
        "The invoice reached the accounting system even though the reply was "
        "lost. It was not sent twice. No action needed.",
    ),
}


def explain(code: str, message: str) -> tuple[str, str, str]:
    """(title, detail, what to do) for one issue."""
    if code in ISSUE_GUIDE:
        title, action = ISSUE_GUIDE[code]
        return title, message, action
    if code.startswith("API_"):
        return (
            "The accounting system rejected this invoice",
            message,
            "The reason is above. If it mentions a bug on our side, send this to "
            "whoever maintains the intake tool.",
        )
    return code.replace("_", " ").capitalize(), message, ""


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


def yen(amount: int | None) -> str:
    return "—" if amount is None else f"¥{amount:,}"


def _editor_rows(edited) -> list[dict]:
    """Normalise st.data_editor output to a list of plain dicts.

    It returns a DataFrame for DataFrame input and a list for list input,
    depending on Streamlit version. Handle both rather than betting on one.
    """
    if hasattr(edited, "to_dict"):
        return edited.to_dict(orient="records")
    return list(edited)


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


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------

results = load_results()

st.title("🧾 Invoice review")

if not results:
    st.info(
        "**Nothing to review yet.**\n\n"
        "Process the invoices first, then this page fills up:\n\n"
        "```\nuv run python run.py demo\n```\n\n"
        "That starts the accounting system, reads every invoice in `invoices/`, "
        "and sends back here anything a person needs to look at."
    )
    st.stop()

client = get_client()

posted = [r for r in results if r.get("registered")]
review = [r for r in results if r["decision"] == "REVIEW" and not r.get("registered")]
blocked = [r for r in results if r["decision"] == "BLOCKED"]
outstanding = [r for r in results if not r.get("registered")]

# -- what the operator is actually here to know -----------------------------
if outstanding:
    st.markdown(
        f"### {len(outstanding)} of {len(results)} invoices need you"
        f"  ·  <span style='color:#6c757d;font-weight:400;font-size:0.85em'>"
        f"the other {len(posted)} were registered automatically</span>",
        unsafe_allow_html=True,
    )
else:
    st.success(f"All {len(results)} invoices are registered. Nothing left to review.")

c1, c2, c3, c4 = st.columns(4)
c1.metric("Processed", len(results))
c2.metric("Registered", len(posted), help="Booked into the accounting system.")
c3.metric(
    "Needs a decision",
    len(review),
    help="A person has to approve or correct these before they can be booked.",
)
c4.metric(
    "Blocked",
    len(blocked),
    help="Nothing you can do on this screen will make these registerable - "
    "they need something to change elsewhere, like a supplier being onboarded.",
)

st.caption(
    f"Model `{SETTINGS.llm_model or 'not set'}` · "
    f"total cost of this run ${sum(r.get('cost_usd', 0) for r in results):.4f} · "
    f"auto-post limit ¥{SETTINGS.auto_post_max_total:,} · "
    f"rounding tolerance ¥{SETTINGS.total_tolerance_jpy:,}"
)

# -- queue ------------------------------------------------------------------
# Grouped under status headings rather than shown as one flat radio list. The
# heading carries the status, so each row only has to carry what distinguishes
# it from its neighbours - the file and the amount - and fits on one line.
GROUPS = [
    ("🛑", "Blocked", "Need something to change elsewhere"),
    ("⚠️", "Needs a decision", "Waiting on you"),
    ("✅", "Registered", "Done - no action needed"),
]


def group_of(record: dict) -> str:
    if record.get("registered"):
        return "Registered"
    return "Blocked" if record["decision"] == "BLOCKED" else "Needs a decision"


with st.sidebar:
    st.markdown("## Queue")
    show = st.radio(
        "Show",
        ["Needs attention", "All", "Registered only"],
        label_visibility="collapsed",
    )
    if show == "Needs attention":
        visible = list(outstanding)
    elif show == "Registered only":
        visible = list(posted)
    else:
        visible = list(results)

    if not visible:
        st.success("Nothing in this view. Try **All**.")
        st.stop()

    st.divider()

    # Selection lives in session state so the rows can be buttons. A radio wraps
    # long labels and gives no room for grouping.
    files = [r["source_file"] for r in visible]
    if st.session_state.get("selected_file") not in files:
        st.session_state["selected_file"] = files[0]

    # The selected row is marked by a rule targeting its own key, rather than
    # by type="primary". Primary paints the label white, which on a tinted
    # background is unreadable - the exact bug this replaced.
    sel_stem = st.session_state["selected_file"].rsplit(".", 1)[0]
    st.markdown(
        "<style>"
        f'section[data-testid="stSidebar"] .st-key-pick_{sel_stem} .stButton > button {{'
        "  background: rgba(255,75,75,0.12) !important;"
        "  border-left: 3px solid #ff4b4b !important; }"
        f'section[data-testid="stSidebar"] .st-key-pick_{sel_stem} .stButton > button p {{'
        "  font-weight: 600 !important; }"
        "</style>",
        unsafe_allow_html=True,
    )

    for icon, group, blurb in GROUPS:
        members = [r for r in visible if group_of(r) == group]
        if not members:
            continue
        st.markdown(
            f"<div class='queue-group'>"
            f"<div class='g-title'>{icon} {group} ({len(members)})</div>"
            f"<div class='g-note'>{blurb}</div></div>",
            unsafe_allow_html=True,
        )
        for record in sorted(members, key=lambda r: r["source_file"]):
            data = record.get("invoice") or {}
            stem = record["source_file"].rsplit(".", 1)[0]
            if st.button(
                f"{stem}  ·  {yen(data.get('total_amount'))}",
                key=f"pick_{stem}",
                use_container_width=True,
            ):
                st.session_state["selected_file"] = record["source_file"]
                st.rerun()

    selected = next(
        r for r in visible if r["source_file"] == st.session_state["selected_file"]
    )

index = results.index(selected)
invoice_data = selected.get("invoice")

icon, label = DECISION_BADGE.get(selected["decision"], ("•", selected["decision"]))
if selected.get("registered"):
    icon, label = "✅", "Registered"

st.divider()
_supplier = (selected.get("invoice") or {}).get("supplier_name") or "Unreadable supplier"
st.subheader(f"{icon}  {_supplier}")
st.caption(f"**{label}** · {selected['source_file']} · {selected['kind']}")

if invoice_data is None:
    st.error(f"**This document could not be read.** {selected.get('error') or ''}")
    for issue in selected.get("issues", []):
        title, detail, action = explain(issue["code"], issue["message"])
        st.error(f"**{title}**\n\n{detail}")
        if action:
            st.caption(f"👉 {action}")
    st.stop()

candidate = to_invoice(invoice_data)

# -- the document and the data, side by side --------------------------------
left, right = st.columns([5, 6], gap="large")

with left:
    st.markdown("##### The invoice")
    st.caption("Check anything on the right against this image.")
    for page in selected.get("page_images", []):
        path = Path(page)
        if path.exists():
            st.image(str(path), use_container_width=True)
        else:
            st.info(f"Page image missing: {page}")

with right:
    st.markdown("##### What we read from it")
    st.caption("Anything here can be corrected. The checks re-run as you type.")

    h1, h2 = st.columns(2)
    invoice_number = h1.text_input(
        "請求書番号 / Invoice number",
        invoice_data["invoice_number"],
        help="As printed on the invoice.",
    )
    partner_code = h2.text_input(
        "Partner code",
        invoice_data.get("partner_code") or "",
        help="The supplier's code in the accounting system. Nothing can be "
        "registered without one.",
    )

    d1, d2 = st.columns(2)
    issue_date = d1.text_input(
        "発行日 / Issue date", invoice_data["issue_date"], help="Format: YYYY-MM-DD"
    )
    due_date = d2.text_input(
        "お支払期日 / Due date", invoice_data["due_date"], help="Format: YYYY-MM-DD"
    )

    st.text_input("Supplier", invoice_data["supplier_name"], disabled=True)
    st.caption(
        f"登録番号 {invoice_data.get('supplier_registration_no') or '—'} · "
        f"matched by `{invoice_data.get('partner_match_method')}` "
        "(supplier names come from the partner master and cannot be edited here)"
    )

    st.markdown("###### 品名・摘要 / Line items")
    st.caption(
        "Blank 数量 / 単価 is normal on a 式 line - it means the invoice did not "
        "print them, and we did not invent them."
    )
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
            "description": st.column_config.TextColumn("品名 / Description"),
            "quantity": st.column_config.NumberColumn("数量 / Qty", format="%d"),
            "unit": st.column_config.TextColumn("単位 / Unit"),
            "unit_price": st.column_config.NumberColumn("単価 / Unit price", format="%d"),
            "amount": st.column_config.NumberColumn("金額 / Amount", format="%d"),
            "tax_code": st.column_config.SelectboxColumn(
                "税率 / Tax", options=["T10", "T08"], help="T10 = 10%, T08 = 軽減税率 8%"
            ),
        },
        key=f"lines_{selected['source_file']}",
    )

# -- live re-verification ---------------------------------------------------
candidate.invoice_number = invoice_number.strip()
candidate.partner_code = partner_code.strip() or None
candidate.issue_date = issue_date.strip()
candidate.due_date = due_date.strip()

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
already = bool(selected.get("registered"))

# -- money ------------------------------------------------------------------
st.divider()
st.markdown("##### What will be booked")

m1, m2, m3 = st.columns(3)
m1.metric("小計 Subtotal", yen(candidate.subtotal))
m2.metric("消費税 Tax", yen(candidate.tax_amount))
m3.metric("合計 Total", yen(candidate.total_amount))

# Printed-vs-computed is shown as a sentence rather than a metric delta: a red
# down-arrow next to a total reads as "the amount fell", which is not what a
# ¥1 rounding difference means.
if (
    candidate.printed_total is not None
    and candidate.printed_total != candidate.total_amount
):
    st.caption(
        f"The invoice prints 合計 {yen(candidate.printed_total)}; "
        f"{yen(candidate.total_amount)} is what the accounting system will book "
        f"(difference {candidate.total_amount - candidate.printed_total:+,})."
    )

# -- checks -----------------------------------------------------------------
st.markdown("##### Checks")

if already:
    st.success(
        f"**Registered as {selected['accounting_id']}.** Nothing further to do."
    )
elif not live_issues:
    st.success(
        "**Everything checks out.** The arithmetic reconciles, the supplier is "
        "known, and this is not a duplicate."
    )

for issue in live_issues:
    title, detail, action = explain(issue.code, issue.message)
    body = f"**{title}**\n\n{detail}"
    if issue.severity == "blocker":
        st.error(body)
    elif issue.severity == "warning":
        st.warning(body)
    else:
        st.info(body)
    if action:
        st.caption(f"👉 &nbsp;{action} &nbsp;·&nbsp; `{issue.code}`", unsafe_allow_html=True)
    else:
        st.caption(f"`{issue.code}`")

# -- action -----------------------------------------------------------------
st.divider()

confirm_key = f"confirm_{selected['source_file']}"
blocked_reason = ""
if already:
    blocked_reason = "This invoice is already registered."
elif not candidate.partner_code:
    blocked_reason = (
        "There is no partner code. A supplier has to exist in the partner master "
        "before anything can be booked against it — accounting adds those."
    )
elif blockers:
    first = explain(blockers[0].code, blockers[0].message)[0]
    blocked_reason = (
        f"{len(blockers)} check{'s' if len(blockers) > 1 else ''} still "
        f"unresolved — starting with: {first}. Correct the data above, or "
        "resolve it outside this tool."
    )

disabled = bool(blocked_reason)

if st.session_state.get(confirm_key) and not disabled:
    # Registering moves money and cannot be undone from here, so it states
    # exactly what is about to happen instead of asking "are you sure?".
    st.warning(
        f"**Register {yen(candidate.total_amount)} to "
        f"{candidate.partner_code} as invoice {candidate.invoice_number}?**\n\n"
        f"This posts to the accounting system and cannot be undone from this "
        f"screen."
    )
    y, n = st.columns([1, 1])
    go = y.button("Yes, register it", type="primary", use_container_width=True)
    if n.button("Cancel", use_container_width=True):
        st.session_state[confirm_key] = False
        st.rerun()
else:
    go = False
    if st.button(
        "✅ Approve and register",
        type="primary",
        disabled=disabled,
        use_container_width=False,
    ):
        st.session_state[confirm_key] = True
        st.rerun()

    # Never grey a button out silently.
    if blocked_reason:
        st.caption(f"⛔ &nbsp;**Why is this greyed out?** {blocked_reason}",
                   unsafe_allow_html=True)
    else:
        st.caption("You will be asked to confirm before anything is sent.")

if go:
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
        st.session_state[confirm_key] = False
        st.success(f"Registered as {registration.accounting_id}.")
        st.rerun()
    else:
        st.session_state[confirm_key] = False
        title, detail, action = explain(
            f"API_{registration.error_code}", registration.error_message or ""
        )
        st.error(f"**Not registered — {title.lower()}**\n\n{detail}")
        st.caption(f"👉 {registration.action or action}")
        if registration.error_details:
            with st.expander("Technical detail"):
                st.json(registration.error_details)

with st.expander("Audit detail — where this reading came from"):
    st.caption(
        "Every booked invoice can be traced back to the file, the page image, "
        "the model that read it and what that cost."
    )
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
            "duplicate_of": selected.get("duplicate_of") or dup_of,
            "payload_that_would_be_sent": candidate.to_payload(),
        }
    )
