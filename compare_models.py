#!/usr/bin/env python
"""Benchmark several models on the same 12 invoices, on accuracy AND cost.

"Which model should we use?" is a measurable question when you have a ground
truth set, so this measures it instead of arguing about it. Each model gets a
clean accounting system and ledger, processes all 12 documents, and is scored
against `ground_truth.json`.

    python compare_models.py                    # the default shortlist
    python compare_models.py --models a b c     # specific OpenRouter model ids
    python compare_models.py --budget 0.50      # stop before exceeding $0.50

Results are written to output/model_comparison.json and printed as a table.

NOTE ON COST: the per-invoice cost column is computed from OpenRouter's live
published prices for the model being tested, fetched at startup - not from the
COST_* values in .env, which are only a rough default for the audit log.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import time
from pathlib import Path

if hasattr(sys.stdout, "buffer"):
    # Windows consoles default to cp932/cp1252 and raise on Japanese output.
    # reconfigure() retargets the existing stream; rebinding sys.stdout to a new
    # TextIOWrapper lets the original be garbage-collected, which closes the
    # underlying buffer and breaks any redirect to a file.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import requests  # noqa: E402

from evaluate import score  # noqa: E402
from invoice_intake.config import INVOICE_DIR, OUTPUT_DIR, SETTINGS, ensure_dirs  # noqa: E402
from invoice_intake.extract import Extractor  # noqa: E402
from invoice_intake.ingest import discover  # noqa: E402
from invoice_intake.ledger import Ledger  # noqa: E402
from invoice_intake.partners import PartnerMaster  # noqa: E402
from invoice_intake.pipeline import Pipeline  # noqa: E402
from invoice_intake.register import AccountingClient  # noqa: E402

GREEN, RED, YELLOW, CYAN, DIM, BOLD, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[36m", "\033[2m", "\033[1m", "\033[0m",
)

# A deliberately spread shortlist: two strong document models, a budget option,
# a wildcard, and one frontier model as the accuracy ceiling to measure against.
DEFAULT_MODELS = [
    "google/gemini-3.7-flash",             # current-gen Flash; strong JP documents
    "qwen/qwen3-vl-235b-a22b-instruct",    # purpose-built doc/CJK VLM, flagship
    "qwen/qwen3-vl-32b-instruct",          # same family, ~4x cheaper
    "google/gemini-3.1-flash-lite",        # cheapest Gemini with vision
    "anthropic/claude-sonnet-5",           # accuracy ceiling / escalation target
]

PRICES_URL = "https://openrouter.ai/api/v1/models"

# Per-invoice token estimate, used ONLY for the pre-flight budget guard.
# Measured against gemini-3.7-flash on these 12 documents. Reasoning models
# bill their thinking as output tokens, so keep EST_OUT pessimistic.
EST_IN, EST_OUT = 4_000, 1_100


def fetch_prices() -> dict[str, tuple[float, float]]:
    """model id -> (usd per input token, usd per output token)."""
    try:
        data = requests.get(PRICES_URL, timeout=30).json()["data"]
    except Exception as exc:  # noqa: BLE001
        print(f"{YELLOW}Could not fetch OpenRouter prices ({exc}); "
              f"falling back to .env COST_* values.{RESET}")
        return {}
    prices = {}
    for m in data:
        p = m.get("pricing") or {}
        try:
            prices[m["id"]] = (float(p.get("prompt") or 0), float(p.get("completion") or 0))
        except (TypeError, ValueError):
            continue
    return prices


def run_one(model: str, prices: dict, files: list[Path]) -> dict:
    settings = dataclasses.replace(SETTINGS, llm_model=model)
    client = AccountingClient(settings)
    client.delete_all()
    Ledger().reset()

    pipeline = Pipeline(
        settings,
        client=client,
        master=PartnerMaster(client.partners(), settings),
        extractor=Extractor(settings),
    )

    started = time.time()
    records = []
    for index, path in enumerate(files, start=1):
        result = pipeline.process(path, auto_post=True)
        records.append(result.to_dict())
        mark = {"AUTO_POST": f"{GREEN}o{RESET}", "REVIEW": f"{YELLOW}!{RESET}",
                "BLOCKED": f"{RED}x{RESET}"}.get(result.decision, "?")
        if result.error:
            mark = f"{RED}E{RESET}"
        print(f"  {mark}", end="", flush=True)
        if index % 12 == 0:
            print()
    elapsed = time.time() - started

    summary = score(records)

    # Recompute cost from live OpenRouter prices for this specific model.
    if model in prices:
        pin, pout = prices[model]
        summary["cost_usd"] = (
            summary["prompt_tokens"] * pin + summary["completion_tokens"] * pout
        )
    summary["seconds"] = elapsed
    summary["model"] = model
    summary["records"] = records
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--models", nargs="+", default=DEFAULT_MODELS)
    parser.add_argument("--budget", type=float, default=2.0,
                        help="stop before total spend exceeds this many USD")
    args = parser.parse_args()

    ensure_dirs()
    if not SETTINGS.llm_configured:
        print(f"{RED}LLM is not configured.{RESET} Set LLM_API_KEY / LLM_BASE_URL in .env.")
        return 1

    if AccountingClient(SETTINGS).health() is None:
        print(f"{RED}Accounting API not reachable at {SETTINGS.accounting_url}.{RESET}")
        print("Start it first:  python accounting_api.py")
        return 1

    files = discover(INVOICE_DIR)
    prices = fetch_prices()

    print(f"\n{BOLD}Benchmarking {len(args.models)} model(s) on {len(files)} invoices{RESET}")
    print(f"{DIM}legend: o auto-post   ! review   x blocked   E extraction error{RESET}")
    print(f"{DIM}budget cap: ${args.budget:.2f}{RESET}\n")

    summaries, spent = [], 0.0
    for model in args.models:
        est = 0.0
        if model in prices:
            pin, pout = prices[model]
            est = (EST_IN * pin + EST_OUT * pout) * len(files)
        if spent + est > args.budget:
            print(f"{YELLOW}Skipping {model} - would exceed the ${args.budget:.2f} "
                  f"budget (est. ${est:.4f}, spent ${spent:.4f}){RESET}")
            continue

        print(f"{CYAN}{model}{RESET}")
        try:
            summary = run_one(model, prices, files)
        except Exception as exc:  # noqa: BLE001
            print(f"  {RED}FAILED: {type(exc).__name__}: {exc}{RESET}\n")
            continue
        spent += summary["cost_usd"]
        summaries.append(summary)
        print(f"  fields {summary['field_accuracy']:.1f}%   "
              f"routing {summary['decision_accuracy']:.1f}%   "
              f"${summary['cost_usd']:.4f}   {summary['seconds']:.0f}s\n")

    if not summaries:
        print(f"{RED}No model completed.{RESET}")
        return 1

    # -- table -------------------------------------------------------------
    print(f"\n{BOLD}RESULTS{RESET}  {DIM}(sorted by field accuracy, then cost){RESET}")
    print(f"{DIM}{'-' * 104}{RESET}")
    print(f"{DIM}{'model':<42}{'fields':>9}{'routing':>9}{'extracted':>11}"
          f"{'$/invoice':>12}{'$/1000':>10}{'s/inv':>8}{RESET}")

    summaries.sort(key=lambda s: (-s["field_accuracy"], s["cost_usd"]))
    for s in summaries:
        n = max(1, s["extracted"])
        per = s["cost_usd"] / n
        fcol = GREEN if s["field_accuracy"] == 100 else (
            YELLOW if s["field_accuracy"] >= 95 else RED)
        print(f"{s['model']:<42}{fcol}{s['field_accuracy']:>8.1f}%{RESET}"
              f"{s['decision_accuracy']:>8.1f}%{s['extracted']:>7}/{s['documents']:<3}"
              f"{per:>12.5f}{per * 1000:>10.2f}{s['seconds'] / n:>8.1f}")
    print(f"{DIM}{'-' * 104}{RESET}")

    best = summaries[0]
    print(f"\n{BOLD}Most accurate:{RESET} {best['model']} "
          f"({best['field_accuracy']:.1f}% fields, "
          f"${best['cost_usd'] / max(1, best['extracted']) * 1000:.2f} per 1,000)")

    good = [s for s in summaries if s["field_accuracy"] >= 99]
    if good:
        cheapest = min(good, key=lambda s: s["cost_usd"])
        if cheapest["model"] != best["model"]:
            print(f"{BOLD}Best value  :{RESET} {cheapest['model']} "
                  f"({cheapest['field_accuracy']:.1f}% fields, "
                  f"${cheapest['cost_usd'] / max(1, cheapest['extracted']) * 1000:.2f} per 1,000)")

    for s in summaries:
        if s["misses"]:
            print(f"\n{BOLD}{s['model']}{RESET} {DIM}- {len(s['misses'])} miss(es){RESET}")
            for miss in s["misses"][:12]:
                print(f"  {RED}-{RESET} {miss}")
            if len(s["misses"]) > 12:
                print(f"  {DIM}... and {len(s['misses']) - 12} more{RESET}")

    out = OUTPUT_DIR / "model_comparison.json"
    out.write_text(
        json.dumps(
            [{k: v for k, v in s.items() if k not in {"records", "per_file"}}
             for s in summaries],
            ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print(f"\n{DIM}Total spent: ${spent:.4f}   Detail: {out}{RESET}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
