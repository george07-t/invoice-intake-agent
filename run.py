#!/usr/bin/env python
"""Single entry point.

    python run.py demo        start the accounting API, process every invoice,
                              print the summary, then open the review screen
    python run.py run         process invoices (assumes the API is running)
    python run.py api         run only the mock accounting API
    python run.py review      open only the review screen
    python run.py evaluate    score the last run against ground truth
    python run.py check       verify configuration without calling the model
"""

from __future__ import annotations

import argparse
import atexit
import io
import json
import subprocess
import sys
import time
from pathlib import Path

# Windows consoles default to cp932/cp1252 and raise on Japanese output.
# reconfigure() retargets the existing stream; rebinding sys.stdout to a new
# TextIOWrapper lets the original be garbage-collected, which closes the
# underlying buffer and breaks any redirect to a file.
#
# The isinstance guard is not decoration: under pytest capture, or when the
# stream has been replaced by a wrapper, reconfigure() does not exist.
if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if isinstance(sys.stderr, io.TextIOWrapper):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from invoice_intake import metrics
from invoice_intake.config import (
    INVOICE_DIR,
    RESULTS_PATH,
    SETTINGS,
    ensure_dirs,
)
from invoice_intake.ingest import discover
from invoice_intake.ledger import Ledger
from invoice_intake.register import AccountingClient

ROOT = Path(__file__).resolve().parent

DIM, BOLD, RESET = "\033[2m", "\033[1m", "\033[0m"
GREEN, YELLOW, RED, CYAN = "\033[32m", "\033[33m", "\033[31m", "\033[36m"

DECISION_STYLE = {
    "AUTO_POST": (GREEN, "AUTO-POSTED"),
    "REVIEW": (YELLOW, "NEEDS REVIEW"),
    "BLOCKED": (RED, "BLOCKED"),
}


def rule(title: str = "") -> None:
    print(f"\n{DIM}{'-' * 74}{RESET}")
    if title:
        print(f"{BOLD}{title}{RESET}")


# ---------------------------------------------------------------------------
# Mock accounting API lifecycle
# ---------------------------------------------------------------------------


def start_accounting_api() -> subprocess.Popen | None:
    """Start accounting_api.py unless something is already answering /health."""
    client = AccountingClient(SETTINGS)
    if client.health() is not None:
        print(f"{DIM}Accounting API already running at {SETTINGS.accounting_url}{RESET}")
        return None

    print(f"{DIM}Starting mock accounting API...{RESET}")
    process = subprocess.Popen(
        [sys.executable, str(ROOT / "accounting_api.py")],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(ROOT),
    )
    atexit.register(process.terminate)

    if not client.wait_until_healthy(timeout=20):
        process.terminate()
        sys.exit(f"{RED}Accounting API did not come up on {SETTINGS.accounting_url}{RESET}")
    print(f"{GREEN}Accounting API ready{RESET} at {SETTINGS.accounting_url}")
    return process


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def print_result(index: int, total: int, result) -> None:
    colour, label = DECISION_STYLE.get(result.decision, (RED, result.decision))
    header = f"[{index}/{total}] {result.source_file}"
    print(f"\n{BOLD}{header}{RESET}  {DIM}({result.kind}, {result.seconds:.1f}s){RESET}")

    if result.error and not result.invoice:
        print(f"  {RED}EXTRACTION FAILED{RESET}: {result.error}")
        return

    invoice = result.invoice
    if invoice:
        partner = invoice.partner_code or "UNRESOLVED"
        print(
            f"  {invoice.invoice_number}  {invoice.supplier_name}  "
            f"[{partner} via {invoice.partner_match_method}]"
        )
        print(
            f"  {invoice.issue_date} -> {invoice.due_date}   "
            f"{len(invoice.lines)} lines   "
            f"subtotal {invoice.subtotal:,}  tax {invoice.tax_amount:,}  "
            f"{BOLD}total {invoice.total_amount:,} JPY{RESET}"
        )

    for issue in result.issues:
        mark = {"blocker": f"{RED}x{RESET}", "warning": f"{YELLOW}!{RESET}", "info": f"{DIM}i{RESET}"}[
            issue.severity
        ]
        print(f"    {mark} {issue.code}: {issue.message}")

    if result.registration and result.registration.ok:
        print(f"  {colour}{label}{RESET} -> {result.registration.accounting_id}")
    else:
        print(f"  {colour}{label}{RESET}")


def print_summary(results: list, client: AccountingClient) -> None:
    rule("SUMMARY")
    posted = [r for r in results if r.registered]
    review = [r for r in results if r.decision == "REVIEW"]
    blocked = [r for r in results if r.decision == "BLOCKED"]

    print(f"  {GREEN}{len(posted):>2} auto-posted{RESET}")
    print(f"  {YELLOW}{len(review):>2} awaiting human review{RESET}")
    for r in review:
        reason = (r.blockers + r.warnings + r.issues)[0].code if r.issues else "n/a"
        print(f"     {DIM}- {r.source_file}: {reason}{RESET}")
    print(f"  {RED}{len(blocked):>2} blocked{RESET}")
    for r in blocked:
        reason = r.blockers[0].code if r.blockers else "n/a"
        print(f"     {DIM}- {r.source_file}: {reason}{RESET}")

    # -- operational metrics, read against published AP benchmarks -----------
    m = metrics.summarise(results, tolerance_jpy=SETTINGS.total_tolerance_jpy)
    rule("OPERATIONS (standard AP metrics)")

    def line(label: str, value: str, bench, ours: float) -> None:
        if bench.unit == "usd":
            # Deliberately NOT ranked or coloured. Ours is model spend; the
            # benchmark is fully loaded cost including staff time. Painting this
            # green would be claiming a win in a race we did not run.
            colour = ""
            reference = f"manual ${bench.average:,.2f} / automated ${bench.best_in_class:,.2f} (fully loaded, not comparable)"
        else:
            rank = bench.rank(ours)
            colour = GREEN if rank == "best-in-class" else (YELLOW if rank == "above average" else RED)
            reference = (
                f"industry avg {bench.average:.0%} / best-in-class {bench.best_in_class:.0%}"
            )
        print(f"  {label:<28} {colour}{value:>9}{RESET}   {DIM}{reference}{RESET}")

    line(
        "straight-through processing",
        metrics.format_pct(m.straight_through_rate),
        metrics.BENCHMARKS["straight_through_rate"],
        m.straight_through_rate,
    )
    line(
        "exception rate",
        metrics.format_pct(m.exception_rate),
        metrics.BENCHMARKS["exception_rate"],
        m.exception_rate,
    )
    line(
        "model cost per invoice",
        f"${m.model_cost_per_invoice_usd:.4f}",
        metrics.BENCHMARKS["cost_per_invoice_usd"],
        m.model_cost_per_invoice_usd,
    )
    for note in metrics.caveats(m):
        print(f"  {DIM}note: {note}{RESET}")

    tokens_in = sum(r.prompt_tokens for r in results)
    tokens_out = sum(r.completion_tokens for r in results)
    cost = sum(r.cost_usd for r in results)
    seconds = sum(r.seconds for r in results)

    rule("COST AND TIME")
    print(f"  model            {SETTINGS.llm_model}")
    print(f"  tokens           {tokens_in:,} in / {tokens_out:,} out")
    print(f"  estimated cost   ${cost:.4f} total, ${cost / max(1, len(results)):.4f} per invoice")
    print(f"  wall clock       {seconds:.1f}s total, {seconds / max(1, len(results)):.1f}s per invoice")
    if cost:
        print(f"  {DIM}at 1,000 invoices/month ~ ${cost / max(1, len(results)) * 1000:.2f}{RESET}")

    registered = client.invoices()
    rule("ACCOUNTING SYSTEM (GET /invoices)")
    print(f"  {len(registered)} invoice(s) registered")
    for record in registered:
        print(
            f"    {record['accounting_id']}  {record['partner_code']}  "
            f"{record['invoice_number']:<16} {record['total_amount']:>12,} JPY"
        )


def save_results(results: list) -> None:
    RESULTS_PATH.write_text(
        json.dumps([r.to_dict() for r in results], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n{DIM}Results written to {RESULTS_PATH}{RESET}")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_check() -> int:
    rule("CONFIGURATION")
    print(f"  LLM_BASE_URL        {SETTINGS.llm_base_url or RED + 'NOT SET' + RESET}")
    print(f"  LLM_MODEL           {SETTINGS.llm_model or RED + 'NOT SET' + RESET}")
    key = SETTINGS.llm_api_key
    print(f"  LLM_API_KEY         {(key[:6] + '...' + key[-4:]) if key else RED + 'NOT SET' + RESET}")
    print(f"  ACCOUNTING_API_URL  {SETTINGS.accounting_url}")
    print(f"  RENDER_DPI          {SETTINGS.render_dpi}")
    print(f"  AUTO_POST_MAX_TOTAL {SETTINGS.auto_post_max_total:,} JPY")
    print(f"  TOTAL_TOLERANCE_JPY {SETTINGS.total_tolerance_jpy:,} JPY"
          f"{DIM} (0 = accept no discrepancy){RESET}")

    rule("INPUT")
    files = discover(INVOICE_DIR) if INVOICE_DIR.exists() else []
    print(f"  {len(files)} invoice file(s) in {INVOICE_DIR}")

    rule("ACCOUNTING API")
    client = AccountingClient(SETTINGS)
    health = client.health()
    if health:
        print(f"  {GREEN}reachable{RESET} - {health['registered_invoices']} invoice(s) registered")
        print(f"  {len(client.partners())} partners in the master")
    else:
        print(f"  {YELLOW}not running{RESET} (run.py demo will start it)")

    if not SETTINGS.llm_configured:
        print(f"\n{RED}LLM is not configured.{RESET} Copy .env.example to .env and fill it in.")
        return 1
    print(f"\n{GREEN}Configuration looks good.{RESET}")
    return 0


def cmd_run(args) -> int:
    from invoice_intake.pipeline import Pipeline

    ensure_dirs()
    mock = getattr(args, "mock", False)

    if not mock and not SETTINGS.llm_configured:
        print(f"{RED}LLM is not configured.{RESET} Copy .env.example to .env and fill it in.")
        print(f"{DIM}Or run with --mock to exercise the pipeline using the built-in{RESET}")
        print(f"{DIM}hand-transcribed fixtures instead of a live model.{RESET}")
        return 1

    client = AccountingClient(SETTINGS)
    if client.health() is None:
        print(f"{RED}Accounting API is not reachable at {SETTINGS.accounting_url}.{RESET}")
        print("Run `python run.py demo`, or start it with `python accounting_api.py`.")
        return 1

    if args.reset:
        removed = client.delete_all()
        Ledger().reset()
        print(f"{DIM}Cleared {removed} previously registered invoice(s) and the local ledger.{RESET}")

    files = discover(INVOICE_DIR)
    if args.only:
        wanted = {name.lower() for name in args.only}
        files = [f for f in files if f.name.lower() in wanted or f.stem.lower() in wanted]
    if not files:
        print(f"{RED}No invoice files found in {INVOICE_DIR}{RESET}")
        return 1

    extractor = None
    if mock:
        from invoice_intake.fixtures import MockExtractor

        extractor = MockExtractor(SETTINGS)
        print(f"{YELLOW}MOCK MODE{RESET} {DIM}- replaying hand-transcribed fixtures, no model call{RESET}")

    rule(f"PROCESSING {len(files)} INVOICE(S)")
    pipeline = Pipeline(SETTINGS, client=client, extractor=extractor)
    results = []
    for index, path in enumerate(files, start=1):
        result = pipeline.process(path, auto_post=not args.no_post)
        results.append(result)
        print_result(index, len(files), result)

    print_summary(results, client)
    save_results(results)
    return 0


def cmd_review() -> int:
    app = ROOT / "review_app.py"
    print(f"{CYAN}Opening the review screen...{RESET}")
    try:
        subprocess.run(
            [sys.executable, "-m", "streamlit", "run", str(app),
             "--server.headless", "false", "--browser.gatherUsageStats", "false"],
            cwd=str(ROOT),
            check=False,
        )
    except FileNotFoundError:
        print(f"{RED}Streamlit is not installed.{RESET} pip install streamlit")
        return 1
    return 0


def cmd_demo(args) -> int:
    print(f"{BOLD}Invoice intake - end to end demo{RESET}")
    start_accounting_api()
    args.reset = True
    code = cmd_run(args)
    if code != 0:
        return code
    if not args.no_review:
        rule("REVIEW QUEUE")
        print("Opening the review screen. Close it (Ctrl+C) when finished.\n")
        time.sleep(1)
        cmd_review()
    return 0


def cmd_evaluate() -> int:
    from evaluate import main as evaluate_main

    return evaluate_main()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")

    for name in ("run", "demo"):
        p = sub.add_parser(name)
        p.add_argument("--only", nargs="+", help="process only these files")
        p.add_argument("--no-post", action="store_true", help="extract and verify but never register")
        p.add_argument("--reset", action="store_true", help="clear registered invoices and ledger first")
        p.add_argument("--mock", action="store_true",
                       help="use built-in hand-transcribed fixtures instead of a live model")
        if name == "demo":
            p.add_argument("--no-review", action="store_true", help="skip opening the review UI")

    sub.add_parser("api")
    sub.add_parser("review")
    sub.add_parser("check")
    sub.add_parser("evaluate")

    args = parser.parse_args()
    command = args.command or "demo"

    if command == "check":
        return cmd_check()
    if command == "api":
        import accounting_api

        accounting_api.main()
        return 0
    if command == "review":
        return cmd_review()
    if command == "evaluate":
        return cmd_evaluate()
    if command == "run":
        return cmd_run(args)

    if not hasattr(args, "only"):  # bare `python run.py`
        args = parser.parse_args(["demo"])
    return cmd_demo(args)


if __name__ == "__main__":
    sys.exit(main())
