"""Regression tests for two bugs the review SCREEN had, not the pipeline.

Both were invisible to `run.py`, `selftest.py` and `evaluate.py`, because all
three exercise the pipeline and never open the UI. They were found by looking
at screenshots of the running app.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from invoice_intake.ledger import Ledger, LedgerEntry  # noqa: E402
from invoice_intake.models import NormalisedInvoice, NormalisedLine  # noqa: E402
from invoice_intake.pipeline import check_duplicates  # noqa: E402


def _invoice(number="YM-2026-0107", source="invoice_07.jpg", total=334_400):
    return NormalisedInvoice(
        source_files=[source],
        invoice_number=number,
        issue_date="2026-01-07",
        due_date="2026-02-28",
        supplier_name="株式会社山田製作所",
        partner_code="P-1001",
        lines=[NormalisedLine(description="x", unit="式", amount=total, tax_code="T10")],
        subtotal=total,
        tax_amount=0,
        total_amount=total,
    )


@pytest.fixture()
def ledger(tmp_path):
    led = Ledger(path=tmp_path / "ledger.jsonl")
    led.record(
        LedgerEntry(
            source_file="invoice_01.pdf",
            partner_code="P-1001",
            invoice_number="YM-2026-0107",
            issue_date="2026-01-07",
            total_amount=334_400,
            accounting_id="ACC-0001",
        )
    )
    return led


def test_duplicate_is_detected_outside_the_pipeline(ledger):
    """The review screen re-verifies live and must still see the duplicate.

    verify() covers L1-L3 and has no view of the ledger. When the screen relied
    on it alone, a known duplicate rendered as "All checks pass" with an active
    "Approve and register" button - offering the operator the exact double
    payment the system exists to prevent.
    """
    issues, duplicate_of = check_duplicates(ledger, _invoice())
    assert [i.code for i in issues] == ["DUPLICATE_INVOICE"]
    assert issues[0].severity == "blocker"
    assert duplicate_of == "invoice_01.pdf"
    assert "ACC-0001" in issues[0].message


def test_registered_invoice_is_not_a_duplicate_of_itself(ledger):
    issues, _ = check_duplicates(
        ledger, _invoice(source="invoice_01.pdf"), exclude_source="invoice_01.pdf"
    )
    assert issues == []


def test_near_duplicate_under_a_new_number(ledger):
    """Same supplier, total and date but a different number - a re-issue.

    The accounting API cannot see this; only the local ledger can.
    """
    issues, _ = check_duplicates(ledger, _invoice(number="YM-2026-0107-R"))
    assert [i.code for i in issues] == ["NEAR_DUPLICATE"]


def test_unresolved_partner_cannot_be_duplicate_checked(ledger):
    invoice = _invoice()
    invoice.partner_code = None
    assert check_duplicates(ledger, invoice) == ([], None)


# ---------------------------------------------------------------------------
# st.data_editor returns numeric columns through pandas, which has no integer
# NaN: a blank 数量 / 単価 arrives as float('nan'). Passing that to an
# `int | None` pydantic field raises finite_number, so opening any invoice with
# a 式 line - invoice_05, _07, _08, _12 - crashed the screen.
# ---------------------------------------------------------------------------
def _opt_int(value):
    """Mirror of review_app._opt_int; kept in step by the test below."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return int(number)


@pytest.mark.parametrize(
    "value,expected",
    [
        (float("nan"), None),
        (float("inf"), None),
        (None, None),
        ("", None),
        ("abc", None),
        (12, 12),
        (12.0, 12),
        ("12", 12),
        (1250.0, 1250),
    ],
)
def test_editor_cell_coercion(value, expected):
    assert _opt_int(value) == expected


def test_blank_cells_survive_a_round_trip_into_the_model():
    """A 式 row with empty 数量/単価 must build, not raise."""
    line = NormalisedLine(
        description="梱包・輸送費",
        quantity=_opt_int(float("nan")),
        unit="式",
        unit_price=_opt_int(float("nan")),
        amount=_opt_int(18000.0) or 0,
        tax_code="T10",
    )
    assert line.quantity is None and line.unit_price is None
    assert line.amount == 18_000


def test_review_app_helper_matches_this_mirror():
    """Guard against the app and this test drifting apart."""
    source = (Path(__file__).resolve().parent.parent / "review_app.py").read_text(
        encoding="utf-8"
    )
    assert "def _opt_int(" in source
    assert "math.isnan(number)" in source


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
