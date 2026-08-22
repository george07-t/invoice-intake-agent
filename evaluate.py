#!/usr/bin/env python
"""Score a pipeline run against the hand-built ground truth.

Turns "it works" into "here is the field-level accuracy across all 12 invoices,
and here is every miss". Run `python run.py run` first.

`score()` is also used by compare_models.py to benchmark several models.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

# Windows consoles default to cp932/cp1252 and raise on Japanese output.
# reconfigure() retargets the existing stream; rebinding sys.stdout to a new
# TextIOWrapper lets the original be garbage-collected, which closes the
# underlying buffer and breaks any redirect to a file. The isinstance guard
# matters under pytest capture, where reconfigure() is not present at all.
if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent
GROUND_TRUTH = ROOT / "ground_truth.json"
RESULTS = ROOT / "output" / "results.json"

GREEN, RED, YELLOW, DIM, BOLD, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[1m", "\033[0m",
)

# Fields compared, and how to read each from a result's `invoice` object.
FIELDS = [
    ("invoice_number", lambda inv: inv.get("invoice_number")),
    ("issue_date", lambda inv: inv.get("issue_date")),
    ("due_date", lambda inv: inv.get("due_date")),
    ("partner_code", lambda inv: inv.get("partner_code")),
    ("line_count", lambda inv: len(inv.get("lines") or [])),
    ("subtotal", lambda inv: inv.get("subtotal")),
    ("tax_amount", lambda inv: inv.get("tax_amount")),
    ("total_amount", lambda inv: inv.get("total_amount")),
]


def load_truth() -> dict[str, dict]:
    data = json.loads(GROUND_TRUTH.read_text(encoding="utf-8"))
    return {row["file"]: row for row in data["invoices"]}


def score(results: list[dict]) -> dict:
    """Compare a list of result records against ground truth.

    Returns per-field hits, routing accuracy, every miss, and cost/time totals.
    """
    truth = load_truth()
    by_file = {row["source_file"]: row for row in results}

    field_hits = {name: 0 for name, _ in FIELDS}
    field_total = {name: 0 for name, _ in FIELDS}
    per_file: dict[str, dict] = {}
    misses: list[str] = []
    decision_hits = 0
    extracted = 0

    for filename, expected in truth.items():
        result = by_file.get(filename)
        marks: dict[str, bool | None] = {}

        if result is None or result.get("invoice") is None:
            for name, _ in FIELDS:
                field_total[name] += 1
                marks[name] = None
            reason = (
                "not processed" if result is None
                else f"extraction failed - {result.get('error')}"
            )
            misses.append(f"{filename}: {reason}")
            per_file[filename] = {"marks": marks, "decision": None, "failed": reason}
            continue

        extracted += 1
        invoice = result["invoice"]
        for name, getter in FIELDS:
            field_total[name] += 1
            got, want = getter(invoice), expected.get(name)
            ok = got == want
            marks[name] = ok
            field_hits[name] += int(ok)
            if not ok:
                misses.append(f"{filename}.{name}: expected {want!r}, got {got!r}")

        decision_ok = result["decision"] == expected["expected_decision"]
        decision_hits += int(decision_ok)
        if not decision_ok:
            misses.append(
                f"{filename}.decision: expected {expected['expected_decision']}, "
                f"got {result['decision']}"
            )
        per_file[filename] = {
            "marks": marks,
            "decision": result["decision"],
            "decision_ok": decision_ok,
            "failed": None,
        }

    all_hits = sum(field_hits.values())
    all_total = sum(field_total.values())
    return {
        "field_hits": field_hits,
        "field_total": field_total,
        "per_file": per_file,
        "misses": misses,
        "decision_hits": decision_hits,
        "documents": len(truth),
        "extracted": extracted,
        "field_accuracy": (100 * all_hits / all_total) if all_total else 0.0,
        "decision_accuracy": (100 * decision_hits / len(truth)) if truth else 0.0,
        "hits": all_hits,
        "total": all_total,
        "cost_usd": sum(r.get("cost_usd") or 0 for r in results),
        "seconds": sum(r.get("seconds") or 0 for r in results),
        "prompt_tokens": sum(r.get("prompt_tokens") or 0 for r in results),
        "completion_tokens": sum(r.get("completion_tokens") or 0 for r in results),
    }


def main() -> int:
    if not RESULTS.exists():
        print(f"{RED}No results found at {RESULTS}.{RESET} Run `python run.py run` first.")
        return 1

    results = json.loads(RESULTS.read_text(encoding="utf-8"))
    s = score(results)

    print(f"\n{BOLD}FIELD ACCURACY vs GROUND TRUTH{RESET}")
    print(f"{DIM}{'-' * 92}{RESET}")
    header = f"{'file':<18}" + "".join(f"{n[:9]:>11}" for n, _ in FIELDS) + f"{'decision':>13}"
    print(f"{DIM}{header}{RESET}")

    for filename, info in s["per_file"].items():
        row = f"{filename:<18}"
        if info["failed"]:
            print(row + f"  {RED}{info['failed']}{RESET}")
            continue
        for name, _ in FIELDS:
            ok = info["marks"][name]
            row += f"{(GREEN + 'ok' + RESET) if ok else (RED + 'X' + RESET):>20}"
        decision = info["decision"] or "-"
        colour = GREEN if info.get("decision_ok") else YELLOW
        row += f"{colour + decision[:11] + RESET:>22}"
        print(row)

    print(f"{DIM}{'-' * 92}{RESET}")
    print(f"\n{BOLD}PER-FIELD{RESET}")
    for name, _ in FIELDS:
        hits, total = s["field_hits"][name], s["field_total"][name]
        pct = 100 * hits / total if total else 0
        colour = GREEN if hits == total else (YELLOW if pct >= 80 else RED)
        print(f"  {name:<16} {colour}{hits:>2}/{total:<3} {pct:5.1f}%{RESET}")

    print(f"\n{BOLD}OVERALL{RESET}")
    print(f"  documents extracted   {s['extracted']}/{s['documents']}")
    print(f"  field accuracy        {s['hits']}/{s['total']}  ({s['field_accuracy']:.1f}%)")
    print(f"  routing decisions     {s['decision_hits']}/{s['documents']}  ({s['decision_accuracy']:.1f}%)")
    if s["cost_usd"]:
        per = s["cost_usd"] / max(1, s["extracted"])
        print(f"  cost                  ${s['cost_usd']:.4f} total, ${per:.5f}/invoice "
              f"(${per * 1000:.2f} per 1,000)")
    if s["seconds"]:
        print(f"  time                  {s['seconds']:.1f}s total, "
              f"{s['seconds'] / max(1, s['extracted']):.1f}s/invoice")

    if s["misses"]:
        print(f"\n{BOLD}MISSES{RESET}  {DIM}(every one, no sampling){RESET}")
        for miss in s["misses"]:
            print(f"  {RED}-{RESET} {miss}")
    else:
        print(f"\n{GREEN}{BOLD}Exact match on every field of every invoice.{RESET}")

    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
