"""Tests for the production-behaviour layer.

Three things are pinned here, all of which are about not guessing:

1. RECONCILIATION - a POST whose outcome is unknown must never be assumed
   either way. This is the one genuine correctness bug in the original code:
   a timeout after the server had committed left no ledger row, so the next
   run would post the same invoice again. For a client whose stated fear is
   paying twice, that is the failure arriving through a different door.

2. TOLERANCE - a rounding allowance must apply to the supplier's own
   arithmetic and to nothing else. Extending it to a subtotal or tax mismatch
   would mean silently accepting a digit we may have misread.

3. METRICS - the "what if tolerance were on" counterfactual must not count
   invoices that are held for some other reason.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
import requests  # noqa: E402

from invoice_intake import metrics  # noqa: E402
from invoice_intake.models import Issue, NormalisedInvoice, NormalisedLine  # noqa: E402
from invoice_intake.register import AccountingClient  # noqa: E402
from invoice_intake.verify import verify  # noqa: E402

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status_code: int, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.text = "" if payload is None else str(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


REGISTERED = {
    "accounting_id": "ACC-0009",
    "partner_code": "P-1004",
    "invoice_number": "OSK-26-0128",
    "total_amount": 147_496,
}

PAYLOAD = {"partner_code": "P-1004", "invoice_number": "OSK-26-0128"}


def client_with(monkeypatch, *, post, invoices):
    client = AccountingClient()
    monkeypatch.setattr(client.session, "post", post)
    monkeypatch.setattr(client, "invoices", invoices)
    return client


def _timeout(*a, **k):
    raise requests.Timeout("read timed out")


def _unreachable(*a, **k):
    raise requests.ConnectionError("accounting system down")


def _invoice(
    *,
    line_amount: int = 134_088,
    printed_subtotal: int | None = 134_088,
    printed_tax: int | None = 13_408,
    printed_total: int | None = 147_497,
) -> NormalisedInvoice:
    """invoice_09's shape: internally consistent lines, 合計 off by +1."""
    return NormalisedInvoice(
        source_files=["invoice_09.pdf"],
        invoice_number="OSK-26-0128",
        issue_date="2026-01-28",
        due_date="2026-02-20",
        supplier_name="大阪機械工業株式会社",
        partner_code="P-1004",
        partner_match_method="registration_no",
        lines=[
            NormalisedLine(
                description="部品", unit="個", amount=line_amount, tax_code="T10"
            )
        ],
        subtotal=line_amount,
        tax_amount=13_408,
        total_amount=147_496,
        printed_subtotal=printed_subtotal,
        printed_tax=printed_tax,
        printed_total=printed_total,
    )


def codes(issues) -> set[str]:
    return {i.code for i in issues}


# ---------------------------------------------------------------------------
# 1. the ambiguous POST
# ---------------------------------------------------------------------------


def test_timeout_after_the_server_committed_is_recovered_not_resent(monkeypatch):
    """The dangerous case: the row exists, our reply was lost.

    Retrying would double-post. Reporting failure would lose the ledger row and
    let the NEXT run double-post. The only correct move is to ask the
    accounting system what it holds.
    """
    calls = []

    def post(*a, **k):
        calls.append(1)
        _timeout()

    client = client_with(monkeypatch, post=post, invoices=lambda: [REGISTERED])
    result = client.register(PAYLOAD)

    assert result.ok is True
    assert result.recovered is True
    assert result.accounting_id == "ACC-0009"
    assert len(calls) == 1, "must not resend after discovering it was committed"


def test_timeout_before_the_server_committed_is_safe_to_retry(monkeypatch):
    client = client_with(monkeypatch, post=_timeout, invoices=lambda: [])
    result = client.register(PAYLOAD)

    assert result.ok is False
    assert result.error_code == "POST_NOT_COMMITTED"
    assert "safe to retry" in (result.action or "").lower()
    assert result.recovered is False


def test_unreachable_accounting_system_refuses_to_guess(monkeypatch):
    """Cannot-check is not the same as not-found, and must not invite a retry."""
    client = client_with(monkeypatch, post=_timeout, invoices=_unreachable)
    result = client.register(PAYLOAD)

    assert result.ok is False
    assert result.error_code == "OUTCOME_UNKNOWN"
    assert "do not retry" in (result.action or "").lower()


def test_server_error_is_treated_as_ambiguous_not_as_failure(monkeypatch):
    """A 5xx may still have committed the row before failing on the way out."""
    client = client_with(
        monkeypatch,
        post=lambda *a, **k: FakeResponse(503),
        invoices=lambda: [REGISTERED],
    )
    result = client.register(PAYLOAD)

    assert result.ok is True and result.recovered is True


def test_client_error_is_not_ambiguous(monkeypatch):
    """A documented 4xx is a real answer; reconciliation must not fire."""
    probed = []

    def invoices():
        probed.append(1)
        return []

    client = client_with(
        monkeypatch,
        post=lambda *a, **k: FakeResponse(
            422,
            {
                "success": False,
                "error": {"code": "AMOUNT_MISMATCH", "message": "totals differ"},
            },
        ),
        invoices=invoices,
    )
    result = client.register(PAYLOAD)

    assert result.ok is False
    assert result.error_code == "AMOUNT_MISMATCH"
    assert result.our_bug is True
    assert not probed, "a 422 is unambiguous; do not go looking"


@pytest.mark.parametrize(
    "stored, wanted, expected",
    [
        ("OSK-26-0128", "OSK-26-0128", True),
        ("osk-26-0128", "OSK-26-0128", True),
        ("OSK 26 0128", "OSK-26-0128", False),  # spaces stripped, hyphens are data
        ("OSK-26-0129", "OSK-26-0128", False),
    ],
)
def test_reconciliation_matches_on_the_same_key_the_api_enforces(
    monkeypatch, stored, wanted, expected
):
    record = dict(REGISTERED, invoice_number=stored)
    client = client_with(monkeypatch, post=_timeout, invoices=lambda: [record])
    found, hit = client.find_registered("P-1004", wanted)

    assert found is True
    assert (hit is not None) is expected


def test_find_registered_distinguishes_absent_from_unknowable(monkeypatch):
    absent = client_with(monkeypatch, post=_timeout, invoices=lambda: [])
    assert absent.find_registered("P-1004", "X") == (True, None)

    unknowable = client_with(monkeypatch, post=_timeout, invoices=_unreachable)
    assert unknowable.find_registered("P-1004", "X") == (False, None)


# ---------------------------------------------------------------------------
# 2. tolerance
# ---------------------------------------------------------------------------


def test_supplier_rounding_blocks_by_default():
    """The shipped default accepts nothing the client did not ask us to accept."""
    issues = verify(_invoice(), tolerance_jpy=0)
    assert "SUPPLIER_TOTAL_INCONSISTENT" in codes(issues)


def test_supplier_rounding_within_tolerance_is_recorded_not_blocked():
    issues = verify(_invoice(), tolerance_jpy=1)
    assert "SUPPLIER_TOTAL_WITHIN_TOLERANCE" in codes(issues)
    assert "SUPPLIER_TOTAL_INCONSISTENT" not in codes(issues)

    note = next(i for i in issues if i.code == "SUPPLIER_TOTAL_WITHIN_TOLERANCE")
    assert note.severity == "info"
    # The booked figure must be stated: an operator has to be able to see that
    # 147,496 went to the ledger while the page said 147,497.
    assert note.detail["booked"] == 147_496
    assert note.detail["difference"] == 1


def test_tolerance_does_not_stretch_past_its_setting():
    issues = verify(_invoice(printed_total=147_499), tolerance_jpy=1)
    assert "SUPPLIER_TOTAL_INCONSISTENT" in codes(issues)


def test_tolerance_never_applies_to_a_subtotal_mismatch():
    """The line that keeps this feature honest.

    A subtotal that is off by 1 could be the supplier rounding, or it could be a
    digit we misread. We cannot tell the two apart, so no setting may wave it
    through.
    """
    issues = verify(_invoice(printed_subtotal=134_089), tolerance_jpy=1)
    assert "SUBTOTAL_MISMATCH" in codes(issues)
    assert "SUPPLIER_TOTAL_WITHIN_TOLERANCE" not in codes(issues)


def test_tolerance_never_applies_to_a_tax_mismatch():
    issues = verify(_invoice(printed_tax=13_409), tolerance_jpy=1)
    assert "TAX_MISMATCH" in codes(issues)
    assert "SUPPLIER_TOTAL_WITHIN_TOLERANCE" not in codes(issues)


def test_a_consistent_invoice_raises_nothing_either_way():
    clean = _invoice(printed_total=147_496)
    assert not codes(verify(clean, tolerance_jpy=0)) & {
        "SUPPLIER_TOTAL_INCONSISTENT",
        "SUPPLIER_TOTAL_WITHIN_TOLERANCE",
    }


# ---------------------------------------------------------------------------
# 3. metrics
# ---------------------------------------------------------------------------


class FakeResult:
    def __init__(self, decision, issues=(), registered=False, cost=0.0, seconds=0.0):
        self.decision = decision
        self.issues = list(issues)
        self.registered = registered
        self.cost_usd = cost
        self.seconds = seconds
        self.error = None


def _rounding_issue(difference=1):
    return Issue(
        code="SUPPLIER_TOTAL_INCONSISTENT",
        severity="blocker",
        message="off by one",
        detail={"difference": difference},
    )


def test_straight_through_rate_counts_only_untouched_invoices():
    results = [
        FakeResult("AUTO_POST", registered=True),
        FakeResult("AUTO_POST", registered=True),
        FakeResult("REVIEW"),
        FakeResult("BLOCKED"),
    ]
    m = metrics.summarise(results)
    assert m.straight_through_rate == 0.5
    assert m.exception_rate == 0.5


def test_counterfactual_counts_a_pure_rounding_hold():
    results = [
        FakeResult("AUTO_POST", registered=True),
        FakeResult("REVIEW", issues=[_rounding_issue(1)]),
    ]
    m = metrics.summarise(results)
    assert m.recoverable_by_tolerance == 1
    assert m.straight_through_rate_at_tolerance == 1.0


def test_counterfactual_ignores_an_invoice_held_for_anything_else():
    """Over-claiming here would sell the client a policy change that buys nothing."""
    bank_change = Issue(
        code="PAYMENT_DETAIL_CHANGE", severity="blocker", message="bank change"
    )
    results = [
        FakeResult("REVIEW", issues=[_rounding_issue(1), bank_change]),
        FakeResult(
            "REVIEW",
            issues=[
                _rounding_issue(1),
                Issue(
                    code="ABOVE_MATERIALITY_THRESHOLD",
                    severity="info",
                    message="big",
                ),
            ],
        ),
    ]
    assert metrics.summarise(results).recoverable_by_tolerance == 0


def test_counterfactual_ignores_a_difference_larger_than_the_probe():
    results = [FakeResult("REVIEW", issues=[_rounding_issue(50)])]
    assert metrics.summarise(results).recoverable_by_tolerance == 0


def test_benchmark_ranking_respects_direction():
    stp = metrics.BENCHMARKS["straight_through_rate"]
    assert stp.rank(0.58) == "best-in-class"
    assert stp.rank(0.30) == "above average"
    assert stp.rank(0.10) == "below average"

    exceptions = metrics.BENCHMARKS["exception_rate"]
    assert exceptions.rank(0.05) == "best-in-class"
    assert exceptions.rank(0.42) == "below average"


def test_caveats_always_state_the_cost_is_not_comparable():
    m = metrics.summarise([FakeResult("AUTO_POST", registered=True)])
    joined = " ".join(metrics.caveats(m))
    assert "MODEL SPEND ONLY" in joined
    assert "adversarial" in joined
