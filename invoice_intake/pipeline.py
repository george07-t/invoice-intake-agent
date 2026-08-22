"""Orchestration: folder in, registered invoices and a review queue out.

ROUTING POLICY - the actual product decision
--------------------------------------------
AUTO_POST  every check passed, the supplier was resolved by hard evidence
           (登録番号 or an exact name/alias hit), no actionable annotation, and
           the total is below the materiality threshold.

REVIEW     a human can inspect, correct and approve it from the review screen.
           Warnings, materiality, and handwritten payment-detail changes land
           here. The invoice is NOT posted until someone approves it.

BLOCKED    no action inside this tool can make it registerable. A duplicate, or
           a supplier that is not in the partner master. These need a decision
           somewhere else - accounting adds the supplier, or the duplicate is
           confirmed as already paid.

Note what deliberately does NOT force review: a benign 受領 receipt stamp or a
至急 scribble. Routing every annotated page to a human would make the queue
noisy, and a noisy queue trains staff to rubber-stamp it - which would recreate
the exact failure the client hired us to prevent.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .assemble import assemble
from .config import SETTINGS, Settings
from .extract import ExtractionResult, Extractor
from .ingest import Document, load_document
from .ledger import Ledger, LedgerEntry, audit
from .models import Decision, Issue, NormalisedInvoice, RawInvoice
from .partners import PartnerMaster
from .register import AccountingClient, RegistrationResult
from .verify import confidence, verify


class SupportsExtraction(Protocol):
    """Everything Pipeline needs from an extractor - and nothing more.

    Declared here, at the consumer, rather than in extract.py. That is what lets
    fixtures.MockExtractor stand in for the real client without inheriting from
    it or dragging the openai package into an offline test run, which is the
    whole reason `run.py run --mock` and selftest.py work with no API key.
    """

    def extract(self, document: Document) -> ExtractionResult: ...

    def estimate_cost(self, prompt_tokens: int, completion_tokens: int) -> float: ...


# Annotation issues that must never be auto-posted past a human.
ACTIONABLE_ANNOTATIONS = {"PAYMENT_DETAIL_CHANGE", "AMOUNT_CORRECTION"}

# Blockers that no amount of human editing in this tool can resolve.
STRUCTURAL_BLOCKERS = {"PARTNER_UNRESOLVED", "DUPLICATE_INVOICE", "NEAR_DUPLICATE"}


@dataclass
class InvoiceResult:
    source_file: str
    kind: str = "unknown"
    page_images: list[str] = field(default_factory=list)
    decision: Decision = "BLOCKED"
    invoice: NormalisedInvoice | None = None
    raw: RawInvoice | None = None
    issues: list[Issue] = field(default_factory=list)
    confidence: float = 0.0
    registration: RegistrationResult | None = None
    duplicate_of: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0
    error: str | None = None

    @property
    def registered(self) -> bool:
        return bool(self.registration and self.registration.ok)

    @property
    def blockers(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "blocker"]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "warning"]

    def to_dict(self) -> dict:
        return {
            "source_file": self.source_file,
            "kind": self.kind,
            "page_images": self.page_images,
            "decision": self.decision,
            "confidence": self.confidence,
            "registered": self.registered,
            "accounting_id": self.registration.accounting_id if self.registration else None,
            "duplicate_of": self.duplicate_of,
            "invoice": self.invoice.model_dump() if self.invoice else None,
            "issues": [i.model_dump() for i in self.issues],
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cost_usd": round(self.cost_usd, 6),
            "seconds": round(self.seconds, 2),
            "error": self.error,
            "registration_error": (
                {
                    "code": self.registration.error_code,
                    "message": self.registration.error_message,
                    "action": self.registration.action,
                }
                if self.registration and not self.registration.ok
                else None
            ),
        }


def check_duplicates(
    ledger: Ledger, invoice: NormalisedInvoice, exclude_source: str | None = None
) -> tuple[list[Issue], str | None]:
    """Duplicate detection against the local ledger.

    Module-level and reusable on purpose. The review screen MUST run this too:
    it re-verifies an invoice live as the operator edits it, and verify() covers
    L1-L3 but has no view of what has already been registered. Without this the
    screen would tell a human that a known duplicate "passes all checks" and
    offer to register it - which is the exact double payment this system exists
    to prevent, committed through the UI built to prevent it.

    `exclude_source` skips the invoice's own ledger row, so re-opening something
    already registered does not report it as a duplicate of itself.
    """
    if not invoice.partner_code:
        return [], None

    entry = LedgerEntry(
        source_file=invoice.source_files[0] if invoice.source_files else "",
        partner_code=invoice.partner_code,
        invoice_number=invoice.invoice_number,
        issue_date=invoice.issue_date,
        total_amount=invoice.total_amount,
    )

    def _other(candidate: LedgerEntry | None) -> LedgerEntry | None:
        if candidate is None:
            return None
        if exclude_source and candidate.source_file == exclude_source:
            return None
        return candidate

    exact = _other(ledger.find_duplicate(entry))
    if exact:
        return (
            [
                Issue(
                    code="DUPLICATE_INVOICE",
                    severity="blocker",
                    message=(
                        f"Already registered from {exact.source_file} "
                        f"as {exact.accounting_id or 'pending'} - same supplier and "
                        f"invoice number {invoice.invoice_number}. "
                        "This is the double-payment case; not registering again."
                    ),
                    detail={
                        "duplicate_of": exact.source_file,
                        "accounting_id": exact.accounting_id,
                    },
                )
            ],
            exact.source_file,
        )

    near = _other(ledger.find_near_duplicate(entry))
    if near:
        return (
            [
                Issue(
                    code="NEAR_DUPLICATE",
                    severity="blocker",
                    message=(
                        f"Same supplier, same total ({invoice.total_amount:,}) and same "
                        f"issue date as {near.source_file} ({near.invoice_number}), but a "
                        "different invoice number. Possible re-issue - confirm before paying."
                    ),
                    detail={"near_duplicate_of": near.source_file},
                )
            ],
            near.source_file,
        )
    return [], None


class Pipeline:
    def __init__(
        self,
        settings: Settings = SETTINGS,
        client: AccountingClient | None = None,
        master: PartnerMaster | None = None,
        extractor: SupportsExtraction | None = None,
        ledger: Ledger | None = None,
    ):
        self.settings = settings
        self.client = client or AccountingClient(settings)
        self.master = master or PartnerMaster(self.client.partners(), settings)
        self.extractor = extractor or Extractor(settings)
        self.ledger = ledger or Ledger()

    # -- one document --------------------------------------------------------

    def process(self, path: Path, auto_post: bool = True) -> InvoiceResult:
        started = time.time()
        result = InvoiceResult(source_file=path.name)

        try:
            document: Document = load_document(path, dpi=self.settings.render_dpi)
        except Exception as exc:
            result.error = f"could not read file: {exc}"
            result.seconds = time.time() - started
            return result

        result.kind = document.kind
        result.page_images = [str(p.png_path) for p in document.pages]

        extraction = self.extractor.extract(document)
        result.prompt_tokens = extraction.prompt_tokens
        result.completion_tokens = extraction.completion_tokens
        result.cost_usd = self.extractor.estimate_cost(
            extraction.prompt_tokens, extraction.completion_tokens
        )

        # `or invoice is None` is not defensive padding: an extraction that
        # reports ok with nothing attached would otherwise crash on the next
        # line instead of routing to a blocker.
        if not extraction.ok or extraction.invoice is None:
            result.error = extraction.error
            result.issues.append(
                Issue(
                    code="EXTRACTION_FAILED",
                    severity="blocker",
                    message=extraction.error or "extraction failed",
                )
            )
            result.seconds = time.time() - started
            self._audit(result, extraction.json_mode)
            return result

        result.raw = extraction.invoice
        partner = self.master.resolve(
            extraction.invoice.supplier_name,
            extraction.invoice.supplier_registration_no,
        )
        invoice, assemble_issues = assemble(
            extraction.invoice, [path.name], partner
        )
        result.issues += assemble_issues

        if invoice is None:
            result.seconds = time.time() - started
            self._audit(result, extraction.json_mode)
            return result

        result.invoice = invoice
        result.issues += verify(invoice, self.settings.total_tolerance_jpy)
        result.issues += self._check_duplicates(invoice, result)
        result.confidence = confidence(result.issues)
        result.decision = self._route(result)

        if result.decision == "AUTO_POST" and auto_post:
            self.post(result)

        result.seconds = time.time() - started
        self._audit(result, extraction.json_mode)
        return result

    # -- routing -------------------------------------------------------------

    def _check_duplicates(
        self, invoice: NormalisedInvoice, result: InvoiceResult
    ) -> list[Issue]:
        issues, duplicate_of = check_duplicates(self.ledger, invoice)
        if duplicate_of:
            result.duplicate_of = duplicate_of
        return issues

    def _route(self, result: InvoiceResult) -> Decision:
        blockers = result.blockers
        blocker_codes = {i.code for i in blockers}
        all_codes = {i.code for i in result.issues}

        if blocker_codes & STRUCTURAL_BLOCKERS:
            return "BLOCKED"
        # Checked against EVERY issue, not just blockers: a handwritten change to
        # payment details must reach a human whatever severity it was raised at.
        # Routing on severity alone would make this policy an accident of how
        # verify.py happens to grade annotations today.
        if all_codes & ACTIONABLE_ANNOTATIONS:
            return "REVIEW"
        if blockers:
            return "REVIEW"
        if result.warnings:
            return "REVIEW"

        invoice = result.invoice
        assert invoice is not None

        if invoice.partner_match_method not in {
            "registration_no",
            "alias_exact",
            "name_exact",
        }:
            return "REVIEW"

        threshold = self.settings.auto_post_max_total
        if threshold and invoice.total_amount >= threshold:
            result.issues.append(
                Issue(
                    code="ABOVE_MATERIALITY_THRESHOLD",
                    severity="info",
                    message=(
                        f"Total {invoice.total_amount:,} JPY is at or above the "
                        f"{threshold:,} auto-post ceiling; routed to human review."
                    ),
                )
            )
            return "REVIEW"

        return "AUTO_POST"

    # -- registration --------------------------------------------------------

    def post(self, result: InvoiceResult) -> RegistrationResult:
        """Send to the accounting system and record it in the local ledger."""
        assert result.invoice is not None
        registration = self.client.register(result.invoice.to_payload())
        result.registration = registration

        if registration.ok:
            if registration.recovered:
                # The POST outcome was unknown and reconciliation found it had
                # committed. Recording it is the whole point: without a ledger row
                # the next run sees an unregistered invoice and posts it again.
                result.issues.append(
                    Issue(
                        code="REGISTRATION_RECOVERED",
                        severity="info",
                        message=registration.action or "Recovered by reconciliation.",
                        detail={"accounting_id": registration.accounting_id},
                    )
                )
            self.ledger.record(
                LedgerEntry(
                    source_file=result.source_file,
                    partner_code=result.invoice.partner_code or "",
                    invoice_number=result.invoice.invoice_number,
                    issue_date=result.invoice.issue_date,
                    total_amount=result.invoice.total_amount,
                    accounting_id=registration.accounting_id,
                )
            )
        else:
            result.issues.append(
                Issue(
                    code=f"API_{registration.error_code}",
                    severity="blocker",
                    message=f"{registration.error_message} — {registration.action}",
                    detail=registration.error_details,
                )
            )
            if result.decision == "AUTO_POST":
                result.decision = "REVIEW"
        # post() can append an API_* blocker, so the score computed before
        # routing is now stale. It is written to the audit trail, which is the
        # thing we would use to answer "was anything registered incorrectly?".
        result.confidence = confidence(result.issues)
        return registration

    # -- audit ---------------------------------------------------------------

    def _audit(self, result: InvoiceResult, json_mode: str = "") -> None:
        audit(
            {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "source_file": result.source_file,
                "kind": result.kind,
                "model": self.settings.llm_model,
                "json_mode": json_mode,
                "decision": result.decision,
                "confidence": result.confidence,
                "invoice_number": result.invoice.invoice_number if result.invoice else None,
                "partner_code": result.invoice.partner_code if result.invoice else None,
                "total_amount": result.invoice.total_amount if result.invoice else None,
                "accounting_id": (
                    result.registration.accounting_id if result.registration else None
                ),
                "issue_codes": [i.code for i in result.issues],
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
                "cost_usd": round(result.cost_usd, 6),
                "seconds": round(result.seconds, 2),
                "error": result.error,
            }
        )

    # -- batch ---------------------------------------------------------------

    def run(self, paths: list[Path], auto_post: bool = True) -> list[InvoiceResult]:
        return [self.process(path, auto_post=auto_post) for path in paths]
