"""Environment-driven configuration.

Everything provider-specific lives here. Swapping LLM vendor is three env vars.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # dotenv is convenience, not a hard requirement
    pass

ROOT = Path(__file__).resolve().parent.parent
INVOICE_DIR = ROOT / "invoices"
OUTPUT_DIR = ROOT / "output"
PAGE_DIR = OUTPUT_DIR / "pages"
LEDGER_PATH = OUTPUT_DIR / "ledger.jsonl"
AUDIT_PATH = OUTPUT_DIR / "audit.jsonl"
RESULTS_PATH = OUTPUT_DIR / "results.json"


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    # --- LLM (any OpenAI-compatible endpoint) ---
    llm_api_key: str
    llm_base_url: str
    llm_model: str

    # --- Accounting system ---
    accounting_url: str
    accounting_key: str

    # --- Pipeline ---
    render_dpi: int
    auto_post_max_total: int
    total_tolerance_jpy: int
    partner_fuzzy_threshold: float
    cost_input_per_mtok: float
    cost_output_per_mtok: float

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_api_key and self.llm_base_url and self.llm_model)


def load_settings() -> Settings:
    return Settings(
        llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
        llm_base_url=os.getenv("LLM_BASE_URL", "").strip(),
        llm_model=os.getenv("LLM_MODEL", "").strip(),
        accounting_url=os.getenv("ACCOUNTING_API_URL", "http://localhost:8080").rstrip("/"),
        accounting_key=os.getenv("ACCOUNTING_API_KEY", "demo-key-1234"),
        render_dpi=_int("RENDER_DPI", 200),
        auto_post_max_total=_int("AUTO_POST_MAX_TOTAL", 1_000_000),
        # Rounding tolerance on the supplier's OWN total (see verify.py).
        # Deliberately 0 by default: the shipped policy never accepts a
        # discrepancy the client did not ask us to accept. Setting it to 1
        # absorbs per-line-vs-per-subtotal tax rounding, which is the single
        # most common benign mismatch in Japanese invoicing.
        total_tolerance_jpy=_int("TOTAL_TOLERANCE_JPY", 0),
        partner_fuzzy_threshold=_float("PARTNER_FUZZY_THRESHOLD", 0.82),
        # Defaults track the model shipped in .env.example
        # (qwen/qwen3-vl-32b-instruct). Keep the two in step, or a run without a
        # .env reports a cost that is wrong by several multiples.
        cost_input_per_mtok=_float("COST_INPUT_PER_MTOK", 0.104),
        cost_output_per_mtok=_float("COST_OUTPUT_PER_MTOK", 0.416),
    )


def ensure_dirs() -> None:
    OUTPUT_DIR.mkdir(exist_ok=True)
    PAGE_DIR.mkdir(exist_ok=True)


SETTINGS = load_settings()
