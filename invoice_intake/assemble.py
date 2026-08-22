"""Raw transcription -> typed, API-ready invoice.

A subtlety that matters: the accounting API recalculates subtotal/tax/total from
the lines and rejects anything that disagrees. So we could trivially guarantee a
2xx by always sending our own recalculated figures.

That would be a trap. If the model misread a line amount, the recalculated
figures would be internally consistent and WRONG, and the API would cheerfully
register a bad invoice.

So: we send the recalculated values (which the API demands), but only after
checking them against the values PRINTED on the page. The printed 小計 / 消費税 /
合計 are independent evidence and are carried through to verify.py, which blocks
the invoice if they disagree. The API's own validation is the last line of
defence, not the first.
"""

from __future__ import annotations

from .models import Issue, NormalisedInvoice, NormalisedLine, RawInvoice
from .normalize import (
    AmountParseError,
    DateParseError,
    clean_text,
    compute_tax,
    infer_codes_from_tax_bases,
    parse_amount,
    parse_amount_or_none,
    parse_date,
    parse_rate_percent,
    rate_to_code,
    subtotal_by_code,
)
from .partners import PartnerMatch


def assemble(
    raw: RawInvoice,
    source_files: list[str],
    partner: PartnerMatch | None = None,
) -> tuple[NormalisedInvoice | None, list[Issue]]:
    issues: list[Issue] = []

    # -- dates ---------------------------------------------------------------
    try:
        issue_date = parse_date(raw.issue_date_raw)
    except DateParseError as exc:
        issues.append(
            Issue(code="ISSUE_DATE_UNPARSEABLE", severity="blocker", message=str(exc))
        )
        issue_date = ""
    try:
        due_date = parse_date(raw.due_date_raw)
    except DateParseError as exc:
        issues.append(
            Issue(code="DUE_DATE_UNPARSEABLE", severity="blocker", message=str(exc))
        )
        due_date = ""

    # -- line amounts --------------------------------------------------------
    amounts: list[int] = []
    for index, line in enumerate(raw.lines):
        try:
            value = parse_amount(line.amount_raw)
        except AmountParseError as exc:
            issues.append(
                Issue(
                    code="LINE_AMOUNT_UNPARSEABLE",
                    severity="blocker",
                    message=f"Line {index + 1}: {exc}",
                    detail={"line_index": index, "raw": line.amount_raw},
                )
            )
            value = None
        if value is None:
            issues.append(
                Issue(
                    code="LINE_AMOUNT_MISSING",
                    severity="blocker",
                    message=f"Line {index + 1} ('{line.description}') has no readable 金額",
                    detail={"line_index": index, "raw": line.amount_raw},
                )
            )
            value = 0
        amounts.append(value)

    # -- tax codes -----------------------------------------------------------
    tax_codes, tax_issues = _resolve_tax_codes(raw, amounts)
    issues += tax_issues

    lines = [
        NormalisedLine(
            description=clean_text(line.description) or f"明細 {index + 1}",
            quantity=parse_amount_or_none(line.quantity_raw),
            unit=clean_text(line.unit) or "式",
            unit_price=parse_amount_or_none(line.unit_price_raw),
            amount=amounts[index],
            tax_code=tax_codes[index],
        )
        for index, line in enumerate(raw.lines)
    ]

    if not lines:
        issues.append(
            Issue(code="NO_LINES", severity="blocker", message="No line items extracted")
        )
        return None, issues

    # -- totals we will actually send ---------------------------------------
    subtotal = sum(line.amount for line in lines)
    _, tax_amount = compute_tax(subtotal_by_code([(line.amount, line.tax_code) for line in lines]))
    total_amount = subtotal + tax_amount

    invoice_number = clean_text(raw.invoice_number_header)
    if not invoice_number:
        issues.append(
            Issue(
                code="INVOICE_NO_MISSING",
                severity="blocker",
                message="No 請求書番号 found in the header",
            )
        )

    invoice = NormalisedInvoice(
        source_files=source_files,
        invoice_number=invoice_number,
        issue_date=issue_date,
        due_date=due_date,
        supplier_name=clean_text(raw.supplier_name),
        supplier_registration_no=clean_text(raw.supplier_registration_no) or None,
        partner_code=partner.partner_code if partner else None,
        partner_match_method=partner.method if partner else None,
        partner_match_score=partner.score if partner else None,
        lines=lines,
        subtotal=subtotal,
        tax_amount=tax_amount,
        total_amount=total_amount,
        # independent evidence, used by verify.py - never sent to the API
        printed_subtotal=parse_amount_or_none(raw.subtotal_raw),
        printed_tax=_sum_printed_tax(raw),
        printed_total=parse_amount_or_none(raw.total_raw),
        total_box=parse_amount_or_none(raw.total_box_raw),
        invoice_number_footer=clean_text(raw.invoice_number_footer) or None,
        annotations=list(raw.annotations),
        has_handwriting=bool(raw.has_handwriting or raw.annotations),
    )
    return invoice, issues


def _sum_printed_tax(raw: RawInvoice) -> int | None:
    """Total the 消費税 rows as printed (invoice_03 prints one per rate)."""
    parsed = [parse_amount_or_none(t.tax_amount_raw) for t in raw.tax_lines]
    values = [v for v in parsed if v is not None]
    if not values:
        return None
    return sum(values)


def _resolve_tax_codes(raw: RawInvoice, amounts: list[int]) -> tuple[list[str], list[Issue]]:
    """Decide a tax code per line. Never document-level when a 税率 column exists."""
    issues: list[Issue] = []
    count = len(raw.lines)

    # 1. Per-line 税率 column (invoice_03, invoice_08)
    per_line = [rate_to_code(parse_rate_percent(line.tax_rate_raw)) for line in raw.lines]
    if all(code is not None for code in per_line) and per_line:
        return [code for code in per_line if code], issues

    # 2. A single rate across the whole document
    printed_rates = {
        code
        for code in (rate_to_code(parse_rate_percent(t.rate_raw)) for t in raw.tax_lines)
        if code is not None
    }

    if len(printed_rates) == 1:
        only = printed_rates.pop()
        codes = [code or only for code in per_line]
        return codes, issues

    # 3. Multiple rates but an incomplete 税率 column - try to solve which lines
    #    make up each printed 対象 base rather than guessing.
    if len(printed_rates) > 1:
        bases: dict[str, int] = {}
        for tax_line in raw.tax_lines:
            code = rate_to_code(parse_rate_percent(tax_line.rate_raw))
            base = parse_amount_or_none(tax_line.taxable_base_raw)
            if code and base is not None:
                bases[code] = base
        inferred = infer_codes_from_tax_bases(amounts, bases)
        if inferred:
            issues.append(
                Issue(
                    code="TAX_CODE_INFERRED",
                    severity="warning",
                    message=(
                        "Per-line 税率 was incomplete; codes were derived from the "
                        "printed 対象 bases. Please confirm."
                    ),
                    detail={"inferred": inferred},
                )
            )
            return inferred, issues

        issues.append(
            Issue(
                code="TAX_CODE_AMBIGUOUS",
                severity="blocker",
                message=(
                    "This invoice mixes tax rates but the per-line 税率 column could "
                    "not be read, and the lines cannot be assigned unambiguously."
                ),
                detail={"printed_rates": sorted(r for r in printed_rates if r)},
            )
        )
        return [code or "T10" for code in per_line], issues

    # 4. Nothing printed at all - assume the standard rate but say so.
    if any(code is None for code in per_line):
        issues.append(
            Issue(
                code="TAX_CODE_DEFAULTED",
                severity="warning",
                message="No 税率 information found; defaulted every line to T10 (10%)",
            )
        )
    return [code or "T10" for code in per_line] or ["T10"] * count, issues
