"""Client for the mock accounting system.

The API spec cannot be changed, so the integration work is all on this side:
every documented error code is mapped to an explicit action. Nothing is
blind-retried - a 422 from AMOUNT_MISMATCH means our own pre-flight check has a
bug, and quietly retrying it would hide that.

THE AMBIGUOUS POST
------------------
The dangerous failure here is not an error, it is silence. If the connection
drops or the server returns 5xx after a POST, we do not know whether the
invoice was committed. Treating that as a failure and retrying is how a system
built to prevent double payment causes one; treating it as a success loses the
invoice. Neither guess is acceptable, so we do not guess: we ask the accounting
system what it actually holds (`GET /invoices`) and reconcile against the same
(partner_code, invoice_number) key it enforces uniqueness on.

That leaves three honest outcomes - committed, definitely not committed, and
"cannot tell" - and only the middle one is safe to retry. The API spec is fixed
so an Idempotency-Key header is not available; reconciliation gets the same
guarantee using only documented endpoints.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Optional

import requests

from .config import SETTINGS, Settings

# code -> (operator-facing action, is this a bug in OUR pipeline?)
ERROR_ACTIONS: dict[str, tuple[str, bool]] = {
    "PARTNER_NOT_FOUND": (
        "Supplier is not in the partner master. Accounting must add the supplier "
        "before this invoice can be registered.",
        False,
    ),
    "DUPLICATE_INVOICE": (
        "Already registered for this supplier. No action needed - but our "
        "pre-flight duplicate check should have caught this first.",
        True,
    ),
    "AMOUNT_MISMATCH": (
        "The accounting system recalculated different totals. This should be "
        "impossible after our local arithmetic check passed - treat as a bug.",
        True,
    ),
    "UNKNOWN_TAX_CODE": (
        "A line carries a tax code the system does not know. Check the 税率 column.",
        True,
    ),
    "DUE_DATE_BEFORE_ISSUE_DATE": (
        "Due date precedes issue date - almost certainly a date-parsing error.",
        True,
    ),
    "VALIDATION_ERROR": (
        "Malformed payload. This is a bug in our normaliser, not a data problem.",
        True,
    ),
    "UNAUTHORIZED": ("Bad or missing API key. Check ACCOUNTING_API_KEY.", True),
}


@dataclass
class RegistrationResult:
    ok: bool
    status: int
    accounting_id: Optional[str] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    error_details: Optional[dict] = None
    action: Optional[str] = None
    our_bug: bool = False
    # True when the POST outcome was unknown and GET /invoices showed it had
    # in fact been committed. The caller must still record it in the ledger.
    recovered: bool = False
    raw: Optional[dict] = None


class AccountingClient:
    def __init__(self, settings: Settings = SETTINGS):
        self.settings = settings
        self.session = requests.Session()
        self.session.headers.update(
            {
                "X-API-Key": settings.accounting_key,
                "Content-Type": "application/json",
            }
        )

    @property
    def base(self) -> str:
        return self.settings.accounting_url

    # -- reads ---------------------------------------------------------------

    def health(self) -> Optional[dict]:
        try:
            response = self.session.get(f"{self.base}/health", timeout=5)
            body = response.json()
            return body.get("data") if body.get("success") else None
        except (requests.RequestException, ValueError):
            return None

    def wait_until_healthy(self, timeout: float = 20.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.health() is not None:
                return True
            time.sleep(0.4)
        return False

    def partners(self) -> list[dict]:
        response = self.session.get(f"{self.base}/partners", timeout=15)
        response.raise_for_status()
        return response.json()["data"]["partners"]

    def tax_codes(self) -> list[dict]:
        response = self.session.get(f"{self.base}/tax-codes", timeout=15)
        response.raise_for_status()
        return response.json()["data"]["tax_codes"]

    def invoices(self) -> list[dict]:
        response = self.session.get(f"{self.base}/invoices", timeout=15)
        response.raise_for_status()
        return response.json()["data"]["invoices"]

    def delete_all(self) -> int:
        response = self.session.delete(f"{self.base}/invoices", timeout=15)
        response.raise_for_status()
        return response.json()["data"]["removed"]

    # -- reconciliation ------------------------------------------------------

    def find_registered(
        self, partner_code: str, invoice_number: str
    ) -> tuple[bool, Optional[dict]]:
        """Ask the accounting system whether it already holds this invoice.

        Returns (could_check, record):
          (True, record) - it is there
          (True, None)   - it is definitively not there
          (False, None)  - we could not find out, which is NOT the same thing

        Collapsing the last two into a single None is the bug this signature
        exists to prevent: "not found" invites a retry, "could not check" must
        not.
        """
        wanted = (partner_code, invoice_number.replace(" ", "").upper())
        try:
            records = self.invoices()
        except (requests.RequestException, ValueError, KeyError):
            return False, None

        for record in records:
            key = (
                record.get("partner_code", ""),
                str(record.get("invoice_number", "")).replace(" ", "").upper(),
            )
            if key == wanted:
                return True, record
        return True, None

    def _resolve_ambiguous_post(
        self, payload: dict[str, Any], reason: str
    ) -> RegistrationResult:
        """Decide what a POST of unknown outcome actually did."""
        partner = str(payload.get("partner_code", ""))
        number = str(payload.get("invoice_number", ""))
        could_check, record = self.find_registered(partner, number)

        if could_check and record is not None:
            accounting_id = record.get("accounting_id")
            return RegistrationResult(
                ok=True,
                status=0,
                accounting_id=accounting_id,
                recovered=True,
                action=(
                    f"{reason}. GET /invoices shows it was committed as "
                    f"{accounting_id}, so it was NOT sent again. Recorded in the "
                    "ledger from the reconciled record."
                ),
                raw={"reconciled": record},
            )

        if could_check:
            return RegistrationResult(
                ok=False,
                status=0,
                error_code="POST_NOT_COMMITTED",
                error_message=reason,
                action=(
                    f"{reason}. GET /invoices does not contain this invoice, so the "
                    "POST did not land. Safe to retry."
                ),
            )

        return RegistrationResult(
            ok=False,
            status=0,
            error_code="OUTCOME_UNKNOWN",
            error_message=reason,
            action=(
                f"{reason}, and the accounting system could not be reached to "
                "confirm whether the invoice was committed. Do NOT retry: check "
                "the accounting system by hand first. Retrying blind is how the "
                "same invoice gets paid twice."
            ),
        )

    # -- write ---------------------------------------------------------------

    def register(self, payload: dict[str, Any]) -> RegistrationResult:
        try:
            response = self.session.post(
                f"{self.base}/invoices", json=payload, timeout=30
            )
        except requests.RequestException as exc:
            # Could be "never arrived" or "arrived, committed, reply lost".
            return self._resolve_ambiguous_post(payload, f"connection error: {exc}")

        # A 5xx is equally ambiguous: the server may have committed the row and
        # then failed on the way out.
        if response.status_code >= 500:
            return self._resolve_ambiguous_post(
                payload, f"accounting system returned HTTP {response.status_code}"
            )

        try:
            body = response.json()
        except ValueError:
            return RegistrationResult(
                ok=False,
                status=response.status_code,
                error_code="BAD_RESPONSE",
                error_message=response.text[:400],
                action="Accounting system returned a non-JSON response.",
            )

        if body.get("success"):
            return RegistrationResult(
                ok=True,
                status=response.status_code,
                accounting_id=body["data"]["accounting_id"],
                raw=body,
            )

        error = body.get("error") or {}
        code = error.get("code", "UNKNOWN")
        action, our_bug = ERROR_ACTIONS.get(
            code, ("Unrecognised error code - investigate manually.", True)
        )
        return RegistrationResult(
            ok=False,
            status=response.status_code,
            error_code=code,
            error_message=error.get("message"),
            error_details=error.get("details"),
            action=action,
            our_bug=our_bug,
            raw=body,
        )
