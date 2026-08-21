"""Client for the mock accounting system.

The API spec cannot be changed, so the integration work is all on this side:
every documented error code is mapped to an explicit action. Nothing is
blind-retried - a 422 from AMOUNT_MISMATCH means our own pre-flight check has a
bug, and quietly retrying it would hide that.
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

    # -- write ---------------------------------------------------------------

    def register(self, payload: dict[str, Any]) -> RegistrationResult:
        try:
            response = self.session.post(
                f"{self.base}/invoices", json=payload, timeout=30
            )
        except requests.RequestException as exc:
            return RegistrationResult(
                ok=False,
                status=0,
                error_code="CONNECTION_ERROR",
                error_message=str(exc),
                action="Accounting system unreachable. Check it is running.",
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
