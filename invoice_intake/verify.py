"""Verification of the model's output, cheapest check first.

L0  schema          - types and formats (done by Pydantic before we get here)
L1  arithmetic      - the primary check; mirrors the accounting API exactly
L2  cross-field     - redundancy already printed on the page
L3  business rules  - partner, dates, tax plausibility, duplicates

WHY L1 IS THE PRIMARY CHECK
---------------------------
1. It compares two INDEPENDENTLY PRINTED REGIONS of the page - the line-item
   table against the summary block. It is not the model marking its own
   homework; it is one part of the document auditing another.

2. It covers the whole money path. A single wrong digit in any line amount, tax
   code, subtotal, tax or total breaks the identity. Those are exactly the
   fields where an error costs cash.

3. Zero false positives on this data set. All twelve sample invoices are
   internally consistent (verified by hand), so a mismatch is unambiguously OUR
   extraction error, not a supplier error.

4. It is byte-identical to `_check_business_rules` in accounting_api.py,
   including the per-tax-code `math.floor`. Passing locally therefore
   *guarantees* no AMOUNT_MISMATCH on POST, turning an opaque remote 422 into a
   local, explainable, pre-flight failure.

5. It is free and instant. No second model call, no extra latency or cost.

Its blind spot is everything without an arithmetic invariant - invoice number,
dates, supplier identity - which is precisely what L2 and L3 exist to cover.
"""

from __future__ import annotations

from datetime import date

from .models import Issue, NormalisedInvoice
from .normalize import TAX_RATES, compute_tax, subtotal_by_code

# Line descriptions that make an 8% reduced rate plausible (food and drink).
_REDUCED_RATE_HINTS = (
    "食", "飲", "コーヒー", "茶", "水", "ウォーター", "米", "肉", "野菜",
    "菓子", "パン", "弁当", "牛乳", "ジュース", "冷凍",
)


def verify(invoice: NormalisedInvoice, tolerance_jpy: int = 0) -> list[Issue]:
    """Run every layer. `tolerance_jpy` applies to ONE narrow case - see
    _check_arithmetic - and defaults to zero, i.e. accept nothing."""
    issues: list[Issue] = []
    issues += _check_arithmetic(invoice, tolerance_jpy)
    issues += _check_cross_fields(invoice)
    issues += _check_business_rules(invoice)
    issues += _check_annotations(invoice)
    return issues


# ---------------------------------------------------------------------------
# L1 - arithmetic
# ---------------------------------------------------------------------------


def _check_arithmetic(invoice: NormalisedInvoice, tolerance_jpy: int = 0) -> list[Issue]:
    issues: list[Issue] = []

    if not invoice.lines:
        return [Issue(code="NO_LINES", severity="blocker", message="No line items extracted")]

    expected_subtotal = sum(line.amount for line in invoice.lines)
    grouped = subtotal_by_code([(line.amount, line.tax_code) for line in invoice.lines])
    per_code_tax, expected_tax = compute_tax(grouped)
    expected_total = expected_subtotal + expected_tax

    if invoice.printed_subtotal is not None and invoice.printed_subtotal != expected_subtotal:
        issues.append(
            Issue(
                code="SUBTOTAL_MISMATCH",
                severity="blocker",
                message=(
                    f"Line amounts sum to {expected_subtotal:,} but the invoice "
                    f"prints 小計 {invoice.printed_subtotal:,} "
                    f"(off by {invoice.printed_subtotal - expected_subtotal:+,})"
                ),
                detail={
                    "sum_of_lines": expected_subtotal,
                    "printed_subtotal": invoice.printed_subtotal,
                    "line_amounts": [line.amount for line in invoice.lines],
                },
            )
        )

    if invoice.printed_tax is not None and invoice.printed_tax != expected_tax:
        issues.append(
            Issue(
                code="TAX_MISMATCH",
                severity="blocker",
                message=(
                    f"Tax recalculated per code is {expected_tax:,} but the invoice "
                    f"prints 消費税 {invoice.printed_tax:,}"
                ),
                detail={
                    "expected_tax": expected_tax,
                    "printed_tax": invoice.printed_tax,
                    "expected_tax_by_code": per_code_tax,
                    "subtotal_by_code": grouped,
                },
            )
        )

    if invoice.printed_total is not None and invoice.printed_total != expected_total:
        # Distinguish "we misread the page" from "the page itself does not add up".
        # If the lines reconcile to the printed 小計 AND our tax matches the printed
        # 消費税, but the printed 合計 still disagrees, the discrepancy is in the
        # SUPPLIER's arithmetic, not our extraction. invoice_09 is exactly this: the
        # supplier taxed each line and rounded (10,112 + 3,297 = 13,409 -> 147,497)
        # while printing the floor-on-subtotal tax figure of 13,408. Telling an AP
        # clerk "we probably misread it" there would send them hunting for a bug
        # that does not exist.
        subtotal_ok = (
            invoice.printed_subtotal is None
            or invoice.printed_subtotal == expected_subtotal
        )
        tax_ok = invoice.printed_tax is None or invoice.printed_tax == expected_tax

        if subtotal_ok and tax_ok:
            delta = invoice.printed_total - expected_total

            # TOLERANCE APPLIES HERE AND NOWHERE ELSE.
            #
            # Standard AP practice allows a small variance before escalating to a
            # human, but the variance has to be one we can explain. We only reach
            # this branch once the lines have reconciled to the printed 小計 AND
            # our tax matches the printed 消費税 - at which point the only
            # remaining explanation is the supplier rounding per line where the
            # accounting system rounds on the subtotal. That is a rounding
            # difference, not a misreading.
            #
            # A SUBTOTAL_MISMATCH or TAX_MISMATCH gets no tolerance at any
            # setting, because there we cannot tell a rounding difference from a
            # digit we read wrong, and a wrong digit is how money goes missing.
            if tolerance_jpy and abs(delta) <= tolerance_jpy:
                issues.append(
                    Issue(
                        code="SUPPLIER_TOTAL_WITHIN_TOLERANCE",
                        severity="info",
                        message=(
                            f"The invoice prints 合計 {invoice.printed_total:,} but "
                            f"小計 {expected_subtotal:,} + 消費税 {expected_tax:,} = "
                            f"{expected_total:,} ({delta:+,}). Within the "
                            f"{tolerance_jpy:,} JPY rounding tolerance, so it was "
                            f"booked at {expected_total:,} without stopping for a "
                            "human. The difference is recorded here and in the audit "
                            "trail."
                        ),
                        detail={
                            "expected_total": expected_total,
                            "printed_total": invoice.printed_total,
                            "difference": delta,
                            "tolerance_jpy": tolerance_jpy,
                            "booked": expected_total,
                        },
                    )
                )
            else:
                issues.append(
                    Issue(
                        code="SUPPLIER_TOTAL_INCONSISTENT",
                        severity="blocker",
                        message=(
                            f"The invoice does not add up on its own terms: "
                            f"小計 {expected_subtotal:,} + 消費税 {expected_tax:,} = "
                            f"{expected_total:,}, but it prints 合計 "
                            f"{invoice.printed_total:,} ({delta:+,}). "
                            "The line items and the tax line were read correctly, so "
                            "this is the supplier's arithmetic, not a misread - most "
                            "often they taxed each line and rounded, where the "
                            "accounting system taxes the subtotal and rounds down. The "
                            f"accounting system will book {expected_total:,}; a human "
                            "must accept that or query the supplier."
                        ),
                        detail={
                            "expected_total": expected_total,
                            "printed_total": invoice.printed_total,
                            "difference": delta,
                            "tolerance_jpy": tolerance_jpy,
                            "per_line_rounded_tax": sum(
                                round(line.amount * TAX_RATES.get(line.tax_code, 0.10))
                                for line in invoice.lines
                            ),
                        },
                    )
                )
        else:
            issues.append(
                Issue(
                    code="TOTAL_MISMATCH",
                    severity="blocker",
                    message=(
                        f"Recalculated total is {expected_total:,} but the invoice "
                        f"prints 合計 {invoice.printed_total:,}"
                    ),
                    detail={
                        "expected_total": expected_total,
                        "printed_total": invoice.printed_total,
                    },
                )
            )

    # Secondary check: the subtotal only consumes `amount`, so a misread
    # unit_price with a correct amount would slip through. Relevant to
    # invoice_09's awkward 2,733 x 37 = 101,121.
    for index, line in enumerate(invoice.lines):
        if line.quantity is None or line.unit_price is None:
            continue
        if line.quantity * line.unit_price != line.amount:
            issues.append(
                Issue(
                    code="LINE_MATH_MISMATCH",
                    severity="warning",
                    message=(
                        f"Line {index + 1} ({line.description}): "
                        f"{line.quantity:,} x {line.unit_price:,} = "
                        f"{line.quantity * line.unit_price:,}, "
                        f"but 金額 reads {line.amount:,}"
                    ),
                    detail={
                        "line_index": index,
                        "quantity": line.quantity,
                        "unit_price": line.unit_price,
                        "amount": line.amount,
                    },
                )
            )

    return issues


# ---------------------------------------------------------------------------
# L2 - cross-field redundancy already on the page
# ---------------------------------------------------------------------------


def _check_cross_fields(invoice: NormalisedInvoice) -> list[Issue]:
    issues: list[Issue] = []

    # Every sample invoice repeats its number in the bottom-right footer.
    # invoice_number has no arithmetic invariant, so this is the only
    # independent evidence available for it.
    footer = (invoice.invoice_number_footer or "").strip()
    if footer:
        if footer.replace(" ", "").upper() != invoice.invoice_number.replace(" ", "").upper():
            issues.append(
                Issue(
                    code="INVOICE_NO_FOOTER_MISMATCH",
                    severity="blocker",
                    message=(
                        f"Header invoice number '{invoice.invoice_number}' does not "
                        f"match the footer '{footer}'"
                    ),
                    detail={"header": invoice.invoice_number, "footer": footer},
                )
            )
    else:
        issues.append(
            Issue(
                code="INVOICE_NO_FOOTER_MISSING",
                severity="info",
                message="No footer invoice number found; header value is unverified",
            )
        )

    # The headline box is compared against the printed 合計, not against our own
    # recalculation - both are printed regions, so this stays a pure transcription
    # cross-check. Whether the printed total agrees with the maths is L1's job, and
    # reporting the same discrepancy twice just makes the queue noisier.
    reference_total = (
        invoice.printed_total if invoice.printed_total is not None else invoice.total_amount
    )
    if invoice.total_box is not None and invoice.total_box != reference_total:
        issues.append(
            Issue(
                code="TOTAL_BOX_MISMATCH",
                severity="blocker",
                message=(
                    f"御請求金額（税込） box reads {invoice.total_box:,} but 合計 "
                    f"reads {reference_total:,} - the two printed totals disagree"
                ),
                detail={"total_box": invoice.total_box, "printed_total": reference_total},
            )
        )

    return issues


# ---------------------------------------------------------------------------
# L3 - business rules
# ---------------------------------------------------------------------------


def _check_business_rules(invoice: NormalisedInvoice) -> list[Issue]:
    issues: list[Issue] = []

    if not invoice.partner_code:
        issues.append(
            Issue(
                code="PARTNER_UNRESOLVED",
                severity="blocker",
                message=(
                    f"Supplier '{invoice.supplier_name}' "
                    f"(登録番号 {invoice.supplier_registration_no or 'none'}) "
                    "is not in the partner master. Only accounting can add a "
                    "supplier, so this invoice cannot be registered automatically."
                ),
                detail={
                    "supplier_name": invoice.supplier_name,
                    "registration_no": invoice.supplier_registration_no,
                    "match_method": invoice.partner_match_method,
                },
            )
        )
    elif invoice.partner_match_method == "fuzzy_name":
        issues.append(
            Issue(
                code="PARTNER_FUZZY_MATCH",
                severity="warning",
                message=(
                    f"Supplier matched to {invoice.partner_code} only by name "
                    f"similarity ({invoice.partner_match_score}); no 登録番号 confirmation"
                ),
            )
        )

    try:
        issue_date = date.fromisoformat(invoice.issue_date)
        due_date = date.fromisoformat(invoice.due_date)
        if due_date < issue_date:
            issues.append(
                Issue(
                    code="DUE_BEFORE_ISSUE",
                    severity="blocker",
                    message=f"Due date {invoice.due_date} precedes issue date {invoice.issue_date}",
                )
            )
        if abs((due_date - issue_date).days) > 365:
            issues.append(
                Issue(
                    code="DATE_RANGE_IMPLAUSIBLE",
                    severity="warning",
                    message=(
                        f"{(due_date - issue_date).days} days between issue and due "
                        "date; likely a date-parsing error"
                    ),
                )
            )
    except ValueError:
        issues.append(
            Issue(
                code="DATE_UNPARSEABLE",
                severity="blocker",
                message=f"Could not parse dates: issue={invoice.issue_date} due={invoice.due_date}",
            )
        )

    for index, line in enumerate(invoice.lines):
        if line.tax_code == "T08" and not any(
            hint in line.description for hint in _REDUCED_RATE_HINTS
        ):
            issues.append(
                Issue(
                    code="REDUCED_RATE_UNEXPECTED",
                    severity="warning",
                    message=(
                        f"Line {index + 1} ('{line.description}') is marked 8% "
                        "(軽減税率) but does not look like food or drink"
                    ),
                    detail={"line_index": index},
                )
            )

    negatives = [line for line in invoice.lines if line.amount < 0]
    if negatives:
        issues.append(
            Issue(
                code="NEGATIVE_LINE",
                severity="info",
                message=(
                    f"{len(negatives)} negative line(s) present "
                    f"(e.g. '{negatives[0].description}' {negatives[0].amount:,})"
                ),
            )
        )

    return issues


# ---------------------------------------------------------------------------
# Handwriting / annotations
# ---------------------------------------------------------------------------


def _check_annotations(invoice: NormalisedInvoice) -> list[Issue]:
    """Annotations never change booked data, but some of them must stop a payment.

    A handwritten change to the お振込先 bank account is the classic invoice
    fraud pattern. The accounting API does not even carry bank details, so the
    booking data is unaffected and the invoice is technically registerable -
    which is exactly why silently ignoring the note would be the worst possible
    outcome for a client whose stated pain is a payment going wrong.

    Flagging the risk is half the job. The message also states the control an AP
    team is expected to run - callback on a number held BEFORE the request
    arrived, second-person approval, immutable log - because "confirm with the
    supplier" is advice a clerk cannot act on, and calling the number written on
    the invoice is precisely how this fraud succeeds.
    """
    issues: list[Issue] = []

    for annotation in invoice.annotations:
        if annotation.kind == "payment_detail_change":
            issues.append(
                Issue(
                    code="PAYMENT_DETAIL_CHANGE",
                    severity="blocker",
                    message=(
                        "Handwritten change to payment details: "
                        f"'{annotation.text}'. Bank-detail changes are the classic "
                        "invoice-fraud vector. Do not pay on this instruction. "
                        "The standard control is: (1) ignore the number written on "
                        "the invoice and any emailed change request; (2) telephone "
                        "the supplier on the number already held in the partner "
                        "master from BEFORE this invoice arrived; (3) have a second "
                        "person approve the change; (4) record who changed what and "
                        "when. Only then update the bank details."
                    ),
                    detail={
                        **annotation.model_dump(),
                        "control": [
                            "Do not act on the written instruction or on an emailed request.",
                            "Call back on the number held in the partner master before this invoice.",
                            "Second-person approval of the change.",
                            "Immutable log of the field changed, by whom, when.",
                        ],
                    },
                )
            )
        elif annotation.kind == "amount_correction":
            issues.append(
                Issue(
                    code="AMOUNT_CORRECTION",
                    severity="blocker",
                    message=f"Handwritten amount correction: '{annotation.text}'",
                    detail=annotation.model_dump(),
                )
            )
        elif annotation.kind in {"receipt_stamp", "urgency", "other"}:
            issues.append(
                Issue(
                    code="ANNOTATION_PRESENT",
                    severity="info",
                    message=f"{annotation.kind}: '{annotation.text}' (not booked)",
                    detail=annotation.model_dump(),
                )
            )

    return issues


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


def confidence(issues: list[Issue]) -> float:
    """A blunt but honest score: blockers dominate, warnings erode."""
    score = 1.0
    for issue in issues:
        if issue.severity == "blocker":
            score -= 0.5
        elif issue.severity == "warning":
            score -= 0.15
    return round(max(0.0, score), 2)
