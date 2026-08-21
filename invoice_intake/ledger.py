"""Local ledger + audit trail.

Two jobs:

1. DUPLICATE DETECTION BEFORE POST.
   The accounting API rejects a repeated (partner_code, invoice_number) with 409,
   which is a fine backstop but a poor user experience - and it cannot see the
   case the client actually described. invoice_07.jpg is a rotated scan of the
   same invoice as invoice_01.pdf: same supplier, same number, same 334,400 yen.
   Catching it here means the operator is told "this is a duplicate of
   invoice_01.pdf, already registered as ACC-0001" instead of getting an opaque
   409 from a remote system.

   A near-duplicate check on (partner, total, issue_date) additionally catches a
   re-issued invoice under a NEW number - which the API's own check would miss
   entirely, and which is exactly how a double payment happens in practice.

2. TRACEABILITY.
   Every registered record can be traced back to its source file, page image,
   model, prompt version and token cost. Without that you cannot answer the
   question "how would you find out if something was registered incorrectly?".
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

from .config import AUDIT_PATH, LEDGER_PATH


@dataclass
class LedgerEntry:
    source_file: str
    partner_code: str
    invoice_number: str
    issue_date: str
    total_amount: int
    accounting_id: Optional[str] = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.partner_code, self.invoice_number.replace(" ", "").upper())

    @property
    def near_key(self) -> tuple[str, int, str]:
        return (self.partner_code, self.total_amount, self.issue_date)


class Ledger:
    def __init__(self, path: Path = LEDGER_PATH):
        self.path = path
        self.entries: list[LedgerEntry] = list(self._read())

    def _read(self) -> Iterator[LedgerEntry]:
        if not self.path.exists():
            return
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                yield LedgerEntry(**json.loads(line))

    def find_duplicate(self, entry: LedgerEntry) -> Optional[LedgerEntry]:
        """Exact match on (partner, invoice number) - what the API also enforces."""
        return next((e for e in self.entries if e.key == entry.key), None)

    def find_near_duplicate(self, entry: LedgerEntry) -> Optional[LedgerEntry]:
        """Same supplier, same amount, same issue date, DIFFERENT number.

        The API cannot detect this. It is the shape a re-issued or re-sent
        invoice takes, and the most likely route to paying twice.
        """
        return next(
            (
                e
                for e in self.entries
                if e.near_key == entry.near_key and e.key != entry.key
            ),
            None,
        )

    def record(self, entry: LedgerEntry) -> None:
        self.entries.append(entry)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry.__dict__, ensure_ascii=False) + "\n")

    def reset(self) -> None:
        self.entries = []
        if self.path.exists():
            self.path.unlink()


def audit(record: dict, path: Path = AUDIT_PATH) -> None:
    """Append one JSONL audit line. Never raises - auditing must not break a run."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass
