#!/usr/bin/env python
"""Offline integration test - runs the whole pipeline with NO LLM call.

The vision model is replaced by `invoice_intake/fixtures.py`, hand-written
transcriptions of the sample documents. That isolates every part of the system
that is deterministic and therefore actually testable:

    normalisation -> assembly -> partner resolution -> verification
    -> duplicate detection -> routing -> registration

What the assertions prove:

    invoice_01  baseline; becomes the ledger entry invoice_07 collides with
    invoice_03  mixed 8%/10% per line, tax floored per code (6,067.2 -> 6,067)
    invoice_07  cross-format DUPLICATE of invoice_01 -> blocked
    invoice_09  the supplier's own arithmetic is off by 1 yen -> not our error
    invoice_10  supplier absent from the partner master -> blocked
    invoice_11  令和8年 -> 2026
    invoice_12  △30,000 subtracts rather than adds

    invoice_12 with the △ dropped  - the mistake a vision model actually makes.
    Proves the arithmetic check catches it locally, so it never reaches the
    accounting API.

    invoice_08 - a handwritten bank-account change is raised as a blocker and is
    never booked as a line item.

Run:  python selftest.py        (needs the accounting API running)
"""

from __future__ import annotations

import io
import sys

# Windows consoles default to cp932/cp1252 and raise on Japanese output.
# reconfigure() retargets the existing stream; rebinding sys.stdout to a new
# TextIOWrapper lets the original be garbage-collected, which closes the
# underlying buffer and breaks any redirect to a file. The isinstance guard
# matters under pytest capture, where reconfigure() is not present at all.
if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from invoice_intake.assemble import assemble
from invoice_intake.config import SETTINGS, ensure_dirs
from invoice_intake.fixtures import FIXTURES
from invoice_intake.ledger import Ledger, LedgerEntry
from invoice_intake.models import Issue
from invoice_intake.partners import PartnerMaster
from invoice_intake.register import AccountingClient
from invoice_intake.verify import confidence, verify

GREEN, RED, YELLOW, DIM, BOLD, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[1m", "\033[0m",
)

# file -> (total we would SEND, partner_code, expected blocker count)
EXPECTED = {
    "invoice_01.pdf": (334_400, "P-1001", 0),
    "invoice_03.pdf": (125_357, "P-1003", 0),
    "invoice_07.jpg": (334_400, "P-1001", 1),   # duplicate of _01
    "invoice_09.pdf": (147_496, "P-1004", 1),   # supplier arithmetic off by +1
    "invoice_10.jpg": (214_280, None, 1),       # not in partner master
    "invoice_11.jpg": (125_070, "P-1002", 0),
    "invoice_12.jpg": (594_000, "P-1005", 0),
}
ORDER = list(EXPECTED)


def check(label: str, ok: bool, detail: str = "") -> bool:
    mark = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
    print(f"  {mark}  {label}{(' - ' + detail) if detail else ''}")
    return ok


def main() -> int:
    ensure_dirs()
    client = AccountingClient(SETTINGS)
    if client.health() is None:
        print(f"{RED}Accounting API not reachable at {SETTINGS.accounting_url}.{RESET}")
        print("Start it first:  python accounting_api.py")
        return 1

    client.delete_all()
    ledger = Ledger()
    ledger.reset()
    master = PartnerMaster(client.partners(), SETTINGS)

    passed = failed = 0
    print(f"\n{BOLD}Offline pipeline test (no LLM call){RESET}")
    print(f"{DIM}{'-' * 74}{RESET}")

    for name in ORDER:
        raw = FIXTURES[name]
        want_total, want_partner, want_blockers = EXPECTED[name]
        print(f"\n{BOLD}{name}{RESET}")

        partner = master.resolve(raw.supplier_name, raw.supplier_registration_no)
        invoice, issues = assemble(raw, [name], partner)
        assert invoice is not None
        issues += verify(invoice)

        entry = LedgerEntry(
            source_file=name,
            partner_code=invoice.partner_code or "",
            invoice_number=invoice.invoice_number,
            issue_date=invoice.issue_date,
            total_amount=invoice.total_amount,
        )
        if invoice.partner_code:
            duplicate = ledger.find_duplicate(entry)
            if duplicate:
                issues.append(
                    Issue(
                        code="DUPLICATE_INVOICE",
                        severity="blocker",
                        message=f"already registered from {duplicate.source_file}",
                    )
                )

        blockers = [i for i in issues if i.severity == "blocker"]
        results = [
            check(f"total = {want_total:,}", invoice.total_amount == want_total,
                  f"got {invoice.total_amount:,}"),
            check(f"partner = {want_partner}", invoice.partner_code == want_partner,
                  f"got {invoice.partner_code} via {invoice.partner_match_method}"),
            check(f"{want_blockers} blocker(s)", len(blockers) == want_blockers,
                  ", ".join(i.code for i in blockers) or "none"),
        ]

        if name == "invoice_03.pdf":
            codes = [line.tax_code for line in invoice.lines]
            results += [
                check("per-line codes T08/T10/T08/T10",
                      codes == ["T08", "T10", "T08", "T10"], str(codes)),
                check("tax = 3,950 + 6,067 = 10,017",
                      invoice.tax_amount == 10_017, f"got {invoice.tax_amount:,}"),
            ]
        if name == "invoice_09.pdf":
            results.append(
                check("blamed on the supplier, not on our reading",
                      any(i.code == "SUPPLIER_TOTAL_INCONSISTENT" for i in blockers),
                      ", ".join(i.code for i in blockers))
            )
        if name == "invoice_11.jpg":
            results.append(
                check("令和8年 -> 2026-02-05", invoice.issue_date == "2026-02-05",
                      f"got {invoice.issue_date}")
            )
        if name == "invoice_12.jpg":
            results.append(
                check("△30,000 parsed as -30,000", invoice.lines[2].amount == -30_000,
                      f"got {invoice.lines[2].amount:,}")
            )

        if not blockers:
            registration = client.register(invoice.to_payload())
            results.append(
                check("accepted by accounting API", registration.ok,
                      registration.accounting_id
                      or f"{registration.error_code}: {registration.error_message}")
            )
            if registration.ok:
                entry.accounting_id = registration.accounting_id
                ledger.record(entry)
        else:
            print(f"  {YELLOW}SKIP{RESET}  not sent to the accounting API (blocked)")

        passed += sum(results)
        failed += len(results) - sum(results)

    # -- the check catching a real model error ------------------------------
    print(f"\n{BOLD}invoice_12 with the △ sign dropped (a real vision-model failure){RESET}")
    broken_raw = FIXTURES["invoice_12.jpg"].model_copy(deep=True)
    broken_raw.lines[2].amount_raw = "30,000"
    partner = master.resolve(broken_raw.supplier_name, broken_raw.supplier_registration_no)
    broken, issues = assemble(broken_raw, ["invoice_12.jpg"], partner)
    assert broken is not None
    issues += verify(broken)
    fired = [i for i in issues if i.code in {"SUBTOTAL_MISMATCH", "TAX_MISMATCH"}]
    results = [
        check("lines now sum to 600,000 (wrong)", broken.subtotal == 600_000,
              f"got {broken.subtotal:,}"),
        check("arithmetic check FIRES", len(fired) >= 1,
              ", ".join(i.code for i in fired) or "no issue raised"),
        check("confidence drops below 0.5", confidence(issues) < 0.5, str(confidence(issues))),
        check("NOT attributed to the supplier",
              not any(i.code == "SUPPLIER_TOTAL_INCONSISTENT" for i in issues)),
    ]
    if fired:
        print(f"  {DIM}-> {fired[0].message}{RESET}")
    passed += sum(results)
    failed += len(results) - sum(results)

    # -- handwritten bank-account change ------------------------------------
    print(f"\n{BOLD}invoice_08 - handwritten bank-account change{RESET}")
    raw = FIXTURES["invoice_08.jpg"]
    partner = master.resolve(raw.supplier_name, raw.supplier_registration_no)
    annotated, issues = assemble(raw, ["invoice_08.jpg"], partner)
    assert annotated is not None
    issues += verify(annotated)
    annotation_codes = {i.code for i in issues}
    results = [
        check("arithmetic still reconciles", annotated.total_amount == 118_936,
              f"{annotated.total_amount:,}"),
        check("PAYMENT_DETAIL_CHANGE raised as a blocker",
              "PAYMENT_DETAIL_CHANGE" in annotation_codes,
              str(sorted(annotation_codes))),
        check("bank change NOT booked as a line item", len(annotated.lines) == 2,
              f"{len(annotated.lines)} lines"),
    ]
    passed += sum(results)
    failed += len(results) - sum(results)

    print(f"\n{DIM}{'-' * 74}{RESET}")
    registered = client.invoices()
    print(f"Accounting system holds {len(registered)} invoice(s): "
          f"{', '.join(r['invoice_number'] for r in registered)}")
    colour = GREEN if failed == 0 else RED
    print(f"{colour}{BOLD}{passed} passed, {failed} failed{RESET}\n")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
