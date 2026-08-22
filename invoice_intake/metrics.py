"""Operational metrics, in the vocabulary AP teams already use.

WHY THIS FILE EXISTS
--------------------
"7 auto-posted" is a number about this program. "58% straight-through
processing" is a number about the client's accounts-payable function, and it is
the metric every AP automation vendor is sold and measured on. The second one
tells a finance reviewer whether this is worth deploying; the first one does
not.

The published benchmarks below let the result be read against the market rather
than against itself. They are industry-wide figures, not a claim about this
implementation - see the caveats in `caveats()`, which are printed alongside the
numbers because a metric shipped without its caveat is a marketing claim.

Sources:
  - Corpay, "AP Team Productivity: Benchmarks" (all-buyer average vs
    top-performer STP, exception rate, cost per invoice)
  - Ardent Partners / everworker.ai touchless-processing benchmarks
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

# Issue codes that mean "a human was needed", used for the counterfactual below.
_TOLERABLE_CODE = "SUPPLIER_TOTAL_INCONSISTENT"


@dataclass(frozen=True)
class Benchmark:
    """A published industry figure to read our own number against."""

    average: float
    best_in_class: float
    lower_is_better: bool = False
    unit: str = "pct"

    def rank(self, value: float) -> str:
        if self.lower_is_better:
            if value <= self.best_in_class:
                return "best-in-class"
            return "above average" if value <= self.average else "below average"
        if value >= self.best_in_class:
            return "best-in-class"
        return "above average" if value >= self.average else "below average"


BENCHMARKS: dict[str, Benchmark] = {
    # Share of invoices that reach the ledger with no human touch.
    "straight_through_rate": Benchmark(average=0.25, best_in_class=0.35),
    # Share needing any human intervention. Lower is better.
    "exception_rate": Benchmark(average=0.14, best_in_class=0.09, lower_is_better=True),
    # Fully loaded cost per invoice in the industry figures; ours is model spend
    # only, which is why it is reported separately and not celebrated.
    "cost_per_invoice_usd": Benchmark(
        average=10.89, best_in_class=2.78, lower_is_better=True, unit="usd"
    ),
}


@dataclass(frozen=True)
class OperationalMetrics:
    total: int
    auto_posted: int
    review: int
    blocked: int
    failed: int
    straight_through_rate: float
    exception_rate: float
    model_cost_per_invoice_usd: float
    seconds_per_invoice: float
    # How many of the review items exist only because tolerance is switched off.
    recoverable_by_tolerance: int
    tolerance_jpy: int

    @property
    def straight_through_rate_at_tolerance(self) -> float:
        """STP if the rounding tolerance were enabled - the policy counterfactual."""
        if not self.total:
            return 0.0
        return (self.auto_posted + self.recoverable_by_tolerance) / self.total


def _issue_codes(result) -> set[str]:
    return {i.code for i in getattr(result, "issues", [])}


def recoverable_by_tolerance(results: Iterable, tolerance_jpy: int = 1) -> int:
    """Count review items that a rounding tolerance would have auto-posted.

    Only counts an invoice whose *sole* obstacle is the supplier's own rounding
    within `tolerance_jpy`. An invoice held for anything else - a bank-detail
    change, a materiality ceiling, a warning - is not recoverable by a tolerance
    setting and must not be counted as if it were.
    """
    if tolerance_jpy <= 0:
        return 0

    count = 0
    for result in results:
        if getattr(result, "decision", None) != "REVIEW":
            continue
        blocking = [
            i
            for i in getattr(result, "issues", [])
            if i.severity in {"blocker", "warning"}
        ]
        if len(blocking) != 1 or blocking[0].code != _TOLERABLE_CODE:
            continue
        difference = (blocking[0].detail or {}).get("difference")
        if difference is None or abs(difference) > tolerance_jpy:
            continue
        # An invoice over the materiality ceiling still needs a human.
        if "ABOVE_MATERIALITY_THRESHOLD" in _issue_codes(result):
            continue
        count += 1
    return count


def summarise(results: list, tolerance_probe_jpy: int = 1, tolerance_jpy: int = 0):
    """Reduce a batch of InvoiceResults to the operational picture."""
    total = len(results)
    auto_posted = sum(1 for r in results if r.registered)
    review = sum(1 for r in results if r.decision == "REVIEW")
    blocked = sum(1 for r in results if r.decision == "BLOCKED")
    failed = sum(1 for r in results if getattr(r, "error", None))

    cost = sum(getattr(r, "cost_usd", 0.0) for r in results)
    seconds = sum(getattr(r, "seconds", 0.0) for r in results)
    touched = total - auto_posted

    return OperationalMetrics(
        total=total,
        auto_posted=auto_posted,
        review=review,
        blocked=blocked,
        failed=failed,
        straight_through_rate=(auto_posted / total) if total else 0.0,
        exception_rate=(touched / total) if total else 0.0,
        model_cost_per_invoice_usd=(cost / total) if total else 0.0,
        seconds_per_invoice=(seconds / total) if total else 0.0,
        recoverable_by_tolerance=recoverable_by_tolerance(results, tolerance_probe_jpy),
        tolerance_jpy=tolerance_jpy,
    )


def caveats(metrics: OperationalMetrics) -> list[str]:
    """The honest reading. Printed with the numbers, not hidden in a footnote."""
    notes = [
        f"Measured on {metrics.total} deliberately adversarial samples, not a "
        "representative month. The sample set contains a planted duplicate, an "
        "unknown supplier and a bank-detail change, so the exception rate here is "
        "far above what a real invoice mix would produce.",
        "Cost per invoice above is MODEL SPEND ONLY. The industry benchmark is "
        "fully loaded - staff time, software, exception handling - so the two are "
        "not like for like. The comparable figure would add the cost of a human "
        f"touching {metrics.total - metrics.auto_posted} of {metrics.total}.",
    ]
    if metrics.recoverable_by_tolerance:
        notes.append(
            f"{metrics.recoverable_by_tolerance} review item(s) are held only "
            "because the rounding tolerance is 0. Setting TOTAL_TOLERANCE_JPY=1 "
            f"would take straight-through processing to "
            f"{metrics.straight_through_rate_at_tolerance:.0%}. That is the "
            "client's policy decision about their own money, not ours, so the "
            "shipped default accepts nothing."
        )
    return notes


def format_pct(value: float) -> str:
    return f"{value * 100:.1f}%"
