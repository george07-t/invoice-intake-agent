"""Resolve the supplier printed on an invoice to a partner_code in the master.

The accounting API only accepts partner codes that exist in GET /partners, so
this is the step that decides whether an invoice is registerable at all.

Resolution ladder, strongest evidence first:

    1. 登録番号 exact      - a machine-readable national ID, printed on all 12
                             samples. This is the reliable key.
    2. alias exact         - catches invoice_06, printed as "ヤマダ製作所" only
    3. legal name exact
    4. normalised name     - 株式会社 / 有限会社 / punctuation stripped
    5. fuzzy name          - flagged for review, never auto-posted
    6. UNRESOLVED          - blocked (invoice_10, 新星ロジスティクス)

Adding a supplier to the master is a master-data change with tax and compliance
consequences, so the system queues an unknown supplier for a human and never
invents or "nearest-matches" a code onto it.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass
from typing import Optional

import requests

from .config import SETTINGS, Settings

_LEGAL_FORMS = [
    "株式会社", "有限会社", "合同会社", "合資会社", "合名会社",
    "(株)", "（株）", "(有)", "（有）", "㈱", "㈲",
]


def normalise_company(name: Optional[str]) -> str:
    """Strip legal-form markers and punctuation so names compare fairly."""
    if not name:
        return ""
    text = unicodedata.normalize("NFKC", name)
    for form in _LEGAL_FORMS:
        text = text.replace(form, "")
    text = re.sub(r"[\s・,，.。\-‐−ー_/]", "", text)
    return text.strip().lower()


def normalise_registration_no(value: Optional[str]) -> str:
    """'T1010001000101' -> 'T1010001000101'; tolerant of spacing and case."""
    if not value:
        return ""
    text = unicodedata.normalize("NFKC", value).upper()
    text = re.sub(r"[^A-Z0-9]", "", text)
    return text


@dataclass
class PartnerMatch:
    partner_code: Optional[str]
    method: str
    score: float
    matched_name: Optional[str] = None

    @property
    def resolved(self) -> bool:
        return self.partner_code is not None

    @property
    def is_strong(self) -> bool:
        """Only a registration-number or exact-name hit may auto-post."""
        return self.method in {"registration_no", "alias_exact", "name_exact"}


class PartnerMaster:
    def __init__(self, partners: list[dict], settings: Settings = SETTINGS):
        self.partners = partners
        self.settings = settings
        self._by_registration: dict[str, dict] = {}
        self._by_name: dict[str, dict] = {}
        self._by_alias: dict[str, dict] = {}

        for partner in partners:
            reg = normalise_registration_no(partner.get("registration_no"))
            if reg:
                self._by_registration[reg] = partner
            self._by_name[normalise_company(partner.get("name"))] = partner
            for alias in partner.get("aliases", []) or []:
                self._by_alias[normalise_company(alias)] = partner

    # -- loading ------------------------------------------------------------

    @classmethod
    def fetch(cls, settings: Settings = SETTINGS) -> "PartnerMaster":
        response = requests.get(
            f"{settings.accounting_url}/partners",
            headers={"X-API-Key": settings.accounting_key},
            timeout=15,
        )
        response.raise_for_status()
        body = response.json()
        if not body.get("success"):
            raise RuntimeError(f"GET /partners failed: {body.get('error')}")
        return cls(body["data"]["partners"], settings)

    def get(self, partner_code: str) -> Optional[dict]:
        return next(
            (p for p in self.partners if p["partner_code"] == partner_code), None
        )

    def display_name(self, partner_code: Optional[str]) -> str:
        partner = self.get(partner_code) if partner_code else None
        return partner["name"] if partner else "(unresolved)"

    # -- resolution ---------------------------------------------------------

    def resolve(
        self, supplier_name: Optional[str], registration_no: Optional[str] = None
    ) -> PartnerMatch:
        reg = normalise_registration_no(registration_no)
        if reg and reg in self._by_registration:
            partner = self._by_registration[reg]
            return PartnerMatch(
                partner["partner_code"], "registration_no", 1.0, partner["name"]
            )

        key = normalise_company(supplier_name)
        if key:
            if key in self._by_alias:
                partner = self._by_alias[key]
                return PartnerMatch(
                    partner["partner_code"], "alias_exact", 1.0, partner["name"]
                )
            if key in self._by_name:
                partner = self._by_name[key]
                return PartnerMatch(
                    partner["partner_code"], "name_exact", 1.0, partner["name"]
                )

            best_partner, best_score = None, 0.0
            for candidate_key, partner in {**self._by_name, **self._by_alias}.items():
                if not candidate_key:
                    continue
                score = difflib.SequenceMatcher(None, key, candidate_key).ratio()
                if score > best_score:
                    best_partner, best_score = partner, score
            if best_partner and best_score >= self.settings.partner_fuzzy_threshold:
                return PartnerMatch(
                    best_partner["partner_code"],
                    "fuzzy_name",
                    round(best_score, 3),
                    best_partner["name"],
                )

        # A registration number that is printed but absent from the master is a
        # strong signal that this is a genuinely new supplier, not a misread.
        method = "unknown_registration_no" if reg else "no_match"
        return PartnerMatch(None, method, 0.0, None)
