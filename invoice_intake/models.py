"""Schemas.

Design decision worth stating explicitly:

    The model TRANSCRIBES. Python INTERPRETS.

Every number and date comes back from the LLM as the literal string printed on
the page ("△30,000", "令和8年2月5日", "1,419,080").  Converting those into
signed integers and ISO dates is done by deterministic, unit-testable Python in
`normalize.py` - never by the model.

That single choice is what makes the two nastiest samples reliable:
  * invoice_12  △30,000  ->  -30000   (a model asked for an int usually says +30000)
  * invoice_11  令和8年   ->  2026     (a model asked for a date often says 0008 or 2008)
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Stage 1 - what the vision model returns (raw transcription)
# ---------------------------------------------------------------------------


class RawLine(BaseModel):
    """One row of the 品名・摘要 table, exactly as printed."""

    description: str = Field(description="品名・摘要 - the item description, verbatim")
    quantity_raw: Optional[str] = Field(
        None, description="数量 column, verbatim. null if the cell is blank."
    )
    unit: Optional[str] = Field(
        None, description="単位 column, verbatim (個/箱/式/時間/件/本/セット/袋...)"
    )
    unit_price_raw: Optional[str] = Field(
        None, description="単価 column, verbatim. null if the cell is blank."
    )
    amount_raw: str = Field(
        description="金額 column, verbatim INCLUDING any △ ▲ or minus sign, e.g. '△30,000'"
    )
    tax_rate_raw: Optional[str] = Field(
        None,
        description="税率 column for THIS line, verbatim ('8%' or '10%'). "
        "null when the invoice has no per-line 税率 column.",
    )


class RawTaxLine(BaseModel):
    """One 消費税 summary row, e.g. 消費税 8%（対象 75,840）6,067."""

    rate_raw: str = Field(description="the rate as printed, e.g. '8%'")
    taxable_base_raw: Optional[str] = Field(
        None, description="the 対象 amount in parentheses, verbatim"
    )
    tax_amount_raw: str = Field(description="the tax amount for this rate, verbatim")


class RawAnnotation(BaseModel):
    """Anything handwritten, stamped, or added after printing.

    Kept STRICTLY separate from invoice fields. A handwritten note is never a
    line item, and a handwritten correction never silently overwrites print.
    """

    text: str = Field(description="the annotation text as best you can read it")
    kind: Literal[
        "receipt_stamp",
        "payment_detail_change",
        "urgency",
        "amount_correction",
        "other",
    ] = Field(description="what the annotation is doing")
    colour: Optional[str] = Field(None, description="ink colour if distinguishable")
    concerns: Optional[str] = Field(
        None, description="which printed field it refers to, if any"
    )


class RawInvoice(BaseModel):
    """Verbatim transcription of one invoice document."""

    invoice_number_header: str = Field(description="請求書番号 from the header block")
    invoice_number_footer: Optional[str] = Field(
        None,
        description="the invoice number repeated in the bottom-right footer. "
        "null only if genuinely absent.",
    )
    issue_date_raw: str = Field(
        description="発行日, verbatim. Keep 令和/平成 era text exactly as printed."
    )
    due_date_raw: str = Field(description="お支払期日, verbatim, era text preserved")

    supplier_name: str = Field(
        description="the SUPPLIER (the company issuing this invoice, top-right block) "
        "- NOT 株式会社サンプル商事, who is the recipient"
    )
    supplier_registration_no: Optional[str] = Field(
        None, description="登録番号, e.g. 'T1010001000101'"
    )
    billed_to: Optional[str] = Field(None, description="the 御中 recipient")

    lines: list[RawLine] = Field(description="every row of the item table, in order")
    subtotal_raw: str = Field(description="小計, verbatim")
    tax_lines: list[RawTaxLine] = Field(
        default_factory=list, description="each 消費税 summary row"
    )
    total_raw: str = Field(description="合計, verbatim")
    total_box_raw: Optional[str] = Field(
        None, description="the 御請求金額（税込） headline box, verbatim"
    )

    annotations: list[RawAnnotation] = Field(
        default_factory=list,
        description="handwriting / stamps / anything not machine-printed. "
        "Empty list if the page is clean.",
    )
    has_handwriting: bool = Field(
        False, description="true if ANY handwriting is visible anywhere on the page"
    )
    page_indicator_raw: Optional[str] = Field(
        None, description="page marker such as '1/2' or '（明細つづき）' if present"
    )


# ---------------------------------------------------------------------------
# Stage 2 - normalised, typed, ready for the accounting API
# ---------------------------------------------------------------------------


class NormalisedLine(BaseModel):
    description: str
    quantity: Optional[int] = None
    unit: str = "式"
    unit_price: Optional[int] = None
    amount: int
    tax_code: str = "T10"

    def to_payload(self) -> dict:
        return {
            "description": self.description,
            "quantity": self.quantity,
            "unit": self.unit,
            "unit_price": self.unit_price,
            "amount": self.amount,
            "tax_code": self.tax_code,
        }


class NormalisedInvoice(BaseModel):
    source_files: list[str]
    invoice_number: str
    issue_date: str
    due_date: str
    supplier_name: str
    supplier_registration_no: Optional[str] = None
    partner_code: Optional[str] = None
    partner_match_method: Optional[str] = None
    partner_match_score: Optional[float] = None
    lines: list[NormalisedLine]
    subtotal: int
    tax_amount: int
    total_amount: int
    currency: str = "JPY"

    # carried through for verification / review, not sent to the API
    printed_subtotal: Optional[int] = None
    printed_tax: Optional[int] = None
    printed_total: Optional[int] = None
    total_box: Optional[int] = None
    invoice_number_footer: Optional[str] = None
    annotations: list[RawAnnotation] = Field(default_factory=list)
    has_handwriting: bool = False

    def to_payload(self) -> dict:
        return {
            "partner_code": self.partner_code,
            "invoice_number": self.invoice_number,
            "issue_date": self.issue_date,
            "due_date": self.due_date,
            "currency": self.currency,
            "lines": [line.to_payload() for line in self.lines],
            "subtotal": self.subtotal,
            "tax_amount": self.tax_amount,
            "total_amount": self.total_amount,
        }


# ---------------------------------------------------------------------------
# Verification + routing
# ---------------------------------------------------------------------------

Severity = Literal["blocker", "warning", "info"]


class Issue(BaseModel):
    code: str
    severity: Severity
    message: str
    detail: Optional[dict] = None

    def __str__(self) -> str:  # pragma: no cover - display only
        return f"[{self.severity}] {self.code}: {self.message}"


Decision = Literal["AUTO_POST", "REVIEW", "BLOCKED"]
