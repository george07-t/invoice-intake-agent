"""Deterministic normalisation of the model's verbatim transcription.

This module is where the Japanese-invoice specifics actually get handled, in
plain Python that can be unit-tested and reasoned about - rather than in a
prompt and hoped for.

Covers:
  * 全角 -> 半角, ¥ / , / whitespace stripping
  * △ ▲ ▽ ▼ − and (1,234) as NEGATIVE amounts        (invoice_12)
  * 令和 / 平成 / 昭和 era years -> Gregorian          (invoice_11)
  * 2026年1月20日 / 2026/01/18 / 2026-01-18 -> ISO     (invoice_04, _05)
  * 8% / 10% -> T08 / T10, per line                    (invoice_03, _08)
"""

from __future__ import annotations

import itertools
import math
import re
import unicodedata
from datetime import date
from typing import Optional

# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

# Characters Japanese accounting documents use to mark a negative number when
# they appear at the START of an amount. 弥生 / freee / マネーフォワード all
# document 「－」「△」「▲」 (and the katakana 「ー」) as the conventional markers.
NEGATIVE_MARKS = "△▲▽▼−－ー‐―—-"

# Characters that close a "security frame" (改ざん防止) at the END of an amount.
# THIS IS NOT A MINUS SIGN. Japanese invoices and receipts write 「¥12,000-」 or
# 「金12,000円也」 specifically to stop someone appending a digit and turning
# 10,000 into 100,000. A trailing dash therefore means the amount is POSITIVE,
# and reading it as negative flips the sign on one of the most common formats
# in Japanese accounts payable.
TAMPER_FRAME_SUFFIX = "-ー―—‐−－"
TAMPER_FRAME_PREFIX = "金"

TAX_RATES: dict[str, float] = {"T10": 0.10, "T08": 0.08}
RATE_TO_CODE: dict[int, str] = {10: "T10", 8: "T08"}


def clean_text(value: Optional[str]) -> str:
    """NFKC-fold and collapse whitespace. Full-width digits become ASCII."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    return re.sub(r"\s+", " ", text).strip()


# ---------------------------------------------------------------------------
# Amounts
# ---------------------------------------------------------------------------


class AmountParseError(ValueError):
    pass


def parse_amount(raw: Optional[str]) -> Optional[int]:
    """'△30,000' -> -30000 ; '¥240,900' -> 240900 ; '' -> None.

    Japanese ledgers mark negatives with a triangle, not a minus sign. Reading
    invoice_12's 値引き △30,000 as +30000 is the single most likely extraction
    error in the sample set, so this is handled explicitly.
    """
    if raw is None:
        return None
    text = clean_text(raw)
    if not text or all(c in NEGATIVE_MARKS for c in text):
        return None

    negative = False

    # 1. Accounting parentheses, which may wrap a currency symbol: (¥5,500)
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()

    # 2. Currency symbols and separators come off BEFORE the sign is read.
    #    Doing it the other way round loses the sign on 「¥△30,000」 and
    #    「¥-30,000」, because the ¥ hides the marker from the scan - and the
    #    extraction prompt explicitly asks the model to keep both.
    for junk in ("¥", "￥", "\\", ",", "，", "、", "円"):
        text = text.replace(junk, "")
    text = text.strip()

    # 3. Strip the anti-tamper security frame. 「金12,000円也」 and 「12,000-」
    #    are POSITIVE amounts - see TAMPER_FRAME_SUFFIX.
    if text.startswith(TAMPER_FRAME_PREFIX):
        text = text[1:].strip()
    if text.endswith("也"):
        text = text[:-1].strip()
    if len(text) > 1 and text[-1] in TAMPER_FRAME_SUFFIX and text[-2].isdigit():
        text = text[:-1].strip()

    # 4. Only now is a leading marker unambiguously a minus sign.
    while text and text[0] in NEGATIVE_MARKS:
        negative = True
        text = text[1:].strip()

    if not text:
        return None

    if not re.fullmatch(r"\d+(\.\d+)?", text):
        raise AmountParseError(f"cannot parse amount: {raw!r}")

    # JPY has no minor unit. A trailing .0 is harmless, but any other fraction
    # means the figure was misread - truncating it would silently invent a
    # number that was never on the page, so refuse it instead.
    if "." in text:
        whole, _, fraction = text.partition(".")
        if fraction.strip("0"):
            raise AmountParseError(
                f"JPY amounts are whole numbers; refusing to truncate {raw!r}"
            )
        text = whole

    value = int(text)
    return -value if negative else value


def parse_amount_or_none(raw: Optional[str]) -> Optional[int]:
    try:
        return parse_amount(raw)
    except AmountParseError:
        return None


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

# Era -> (year offset such that era_year N == offset + N, first Gregorian year)
ERAS: dict[str, int] = {
    "令和": 2018,
    "令": 2018,
    "R": 2018,
    "r": 2018,
    "平成": 1988,
    "平": 1988,
    "H": 1988,
    "h": 1988,
    "昭和": 1925,
    "昭": 1925,
    "S": 1925,
    "s": 1925,
}

_ERA_ALTERNATION = "|".join(sorted(ERAS, key=len, reverse=True))
_ERA_PATTERN = re.compile(
    rf"(?P<era>{_ERA_ALTERNATION})\s*(?P<year>元|\d{{1,2}})\s*[年\.\-/]\s*"
    rf"(?P<month>\d{{1,2}})\s*[月\.\-/]\s*(?P<day>\d{{1,2}})\s*日?"
)
_YMD_PATTERN = re.compile(
    r"(?P<year>\d{4})\s*[年\.\-/]\s*(?P<month>\d{1,2})\s*[月\.\-/]\s*(?P<day>\d{1,2})\s*日?"
)


class DateParseError(ValueError):
    pass


def parse_date(raw: Optional[str]) -> str:
    """Return an ISO YYYY-MM-DD string, or raise DateParseError.

    Handles 令和8年2月5日 (invoice_11), 2026年1月20日 (invoice_05),
    2026/01/18 (invoice_04) and plain ISO.
    """
    text = clean_text(raw)
    if not text:
        raise DateParseError("empty date")

    match = _ERA_PATTERN.search(text)
    if match:
        era_offset = ERAS[match.group("era")]
        era_year_text = match.group("year")
        era_year = 1 if era_year_text == "元" else int(era_year_text)
        year = era_offset + era_year
        return _build_iso(year, int(match.group("month")), int(match.group("day")), raw)

    match = _YMD_PATTERN.search(text)
    if match:
        return _build_iso(
            int(match.group("year")),
            int(match.group("month")),
            int(match.group("day")),
            raw,
        )

    raise DateParseError(f"unrecognised date format: {raw!r}")


def _build_iso(year: int, month: int, day: int, raw: Optional[str]) -> str:
    try:
        return date(year, month, day).isoformat()
    except ValueError as exc:
        raise DateParseError(f"not a real date: {raw!r} -> {year}-{month}-{day}") from exc


def parse_date_or_none(raw: Optional[str]) -> Optional[str]:
    try:
        return parse_date(raw)
    except DateParseError:
        return None


# ---------------------------------------------------------------------------
# Tax codes
# ---------------------------------------------------------------------------


def parse_rate_percent(raw: Optional[str]) -> Optional[int]:
    """'8%' -> 8 ; '１０％' -> 10 ; '軽減8%' -> 8 ; None -> None."""
    text = clean_text(raw)
    if not text:
        return None
    match = re.search(r"(\d{1,2})\s*%?", text)
    if not match:
        return None
    value = int(match.group(1))
    return value if value in RATE_TO_CODE else None


def rate_to_code(percent: Optional[int]) -> Optional[str]:
    if percent is None:
        return None
    return RATE_TO_CODE.get(percent)


def compute_tax(lines_by_code: dict[str, int]) -> tuple[dict[str, int], int]:
    """Replicate the accounting API's tax maths exactly.

    Per tax code, on the subtotal for that code, ROUNDED DOWN. This mirrors
    `_check_business_rules` in accounting_api.py, which is what makes the local
    arithmetic check a guarantee rather than an approximation.
    """
    per_code = {
        code: math.floor(subtotal * TAX_RATES[code])
        for code, subtotal in lines_by_code.items()
        if code in TAX_RATES
    }
    return per_code, sum(per_code.values())


def subtotal_by_code(amounts_and_codes: list[tuple[int, str]]) -> dict[str, int]:
    grouped: dict[str, int] = {}
    for amount, code in amounts_and_codes:
        grouped[code] = grouped.get(code, 0) + amount
    return grouped


def infer_codes_from_tax_bases(
    amounts: list[int], bases_by_code: dict[str, int], max_lines: int = 16
) -> Optional[list[str]]:
    """Fallback when the invoice has multiple tax rates but no per-line 税率 column.

    Solves the small subset-sum: which lines add up to each printed 対象 base?
    Only attempted for short tables - beyond that the combinatorics stop being
    worth it and the invoice goes to a human instead of being guessed at.

    Returns one tax code per line, or None if no unambiguous assignment exists.
    """
    if len(bases_by_code) < 2 or len(amounts) > max_lines:
        return None

    codes = sorted(bases_by_code)
    first_code = codes[0]
    target = bases_by_code[first_code]
    indices = range(len(amounts))

    solutions = []
    for size in range(1, len(amounts)):
        for combo in itertools.combinations(indices, size):
            if sum(amounts[i] for i in combo) == target:
                solutions.append(set(combo))
                if len(solutions) > 1:
                    return None  # ambiguous - refuse to guess
    if len(solutions) != 1:
        return None

    chosen = solutions[0]
    other_code = codes[1]
    if sum(amounts[i] for i in indices if i not in chosen) != bases_by_code[other_code]:
        return None
    return [first_code if i in chosen else other_code for i in indices]
