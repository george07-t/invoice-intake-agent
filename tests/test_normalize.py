"""Unit tests for the deterministic layer - no LLM, no network, no API key.

These cover the Japanese-notation rules that the model is NOT trusted with.
Every case here is a real convention documented by 弥生 / freee /
マネーフォワード / INVOY, not a guess about what an invoice might contain.

    python -m pytest tests/ -q          (or: python tests/test_normalize.py)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from invoice_intake.normalize import (  # noqa: E402
    AmountParseError,
    DateParseError,
    compute_tax,
    infer_codes_from_tax_bases,
    parse_amount,
    parse_date,
    parse_rate_percent,
    rate_to_code,
)


# ---------------------------------------------------------------------------
# Negative amounts. 「－」「△」「▲」「ー」 are the documented markers.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("△30,000", -30_000),
        ("▲30,000", -30_000),
        ("ー10,000円", -10_000),
        ("-30,000", -30_000),
        ("△5,500円", -5_500),
        ("(30,000)", -30_000),
        ("(¥5,500)", -5_500),
    ],
)
def test_negative_markers(raw, expected):
    assert parse_amount(raw) == expected


# ---------------------------------------------------------------------------
# A currency symbol must not hide the sign behind it.
# The extraction prompt asks the model to keep BOTH the ¥ and the △, so
# "¥△30,000" is a format we actively invite and must therefore parse.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("¥△30,000", -30_000),
        ("￥▲30,000", -30_000),
        ("¥-30,000", -30_000),
        ("-¥5,500", -5_500),
        ("△¥30,000", -30_000),
    ],
)
def test_sign_behind_currency_symbol(raw, expected):
    assert parse_amount(raw) == expected


# ---------------------------------------------------------------------------
# 改ざん防止 security frame. THE TRAILING DASH IS NOT A MINUS SIGN.
# 「¥12,000-」 and 「金12,000円也」 exist to stop someone appending a digit and
# turning 10,000 into 100,000. Reading the dash as negative flips the sign on
# a routine amount - the single worst failure this module could have.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("¥12,000-", 12_000),
        ("￥12,000-", 12_000),
        ("300,000-", 300_000),
        ("金12,000円也", 12_000),
        ("12,000円也", 12_000),
        ("△30,000-", -30_000),  # framed AND genuinely negative
    ],
)
def test_tamper_frame_is_not_a_minus_sign(raw, expected):
    assert parse_amount(raw) == expected


# ---------------------------------------------------------------------------
# JPY has no minor unit, so a fraction is evidence of a misread. Truncating it
# would invent a number that was never printed; refuse instead.
# ---------------------------------------------------------------------------
def test_whole_yen_only():
    assert parse_amount("1,234.0") == 1_234
    for bad in ("1,234.5", "12.75"):
        with pytest.raises(AmountParseError):
            parse_amount(bad)


def test_unparseable_is_raised_not_guessed():
    for bad in ("＄30,000", "abc", "12-34-56"):
        with pytest.raises(AmountParseError):
            parse_amount(bad)


def test_blank_is_none_not_zero():
    # 式 rows leave 数量/単価 empty. None and 0 mean different things.
    for blank in (None, "", "  ", "-"):
        assert parse_amount(blank) is None


def test_fullwidth_digits():
    assert parse_amount("１２３") == 123
    assert parse_amount("０") == 0


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("令和8年2月5日", "2026-02-05"),
        ("令和元年1月1日", "2019-01-01"),
        ("平成31年4月30日", "2019-04-30"),
        ("昭和64年1月7日", "1989-01-07"),
        ("2026年1月20日", "2026-01-20"),
        ("2026/01/18", "2026-01-18"),
        ("2026-01-18", "2026-01-18"),
        ("R8.2.5", "2026-02-05"),
    ],
)
def test_era_and_gregorian_dates(raw, expected):
    assert parse_date(raw) == expected


def test_impossible_date_is_rejected():
    for bad in ("2026年2月30日", "令和8年13月1日", "", "next Tuesday"):
        with pytest.raises(DateParseError):
            parse_date(bad)


# ---------------------------------------------------------------------------
# Tax. Must match accounting_api.py exactly, including the per-code floor.
# ---------------------------------------------------------------------------
def test_rate_parsing():
    assert rate_to_code(parse_rate_percent("8%")) == "T08"
    assert rate_to_code(parse_rate_percent("１０％")) == "T10"
    assert rate_to_code(parse_rate_percent("軽減8%")) == "T08"
    assert parse_rate_percent("") is None
    assert parse_rate_percent("5%") is None  # not a rate this system knows


def test_tax_floors_per_code_like_the_api():
    # invoice_03: 75,840 x 0.08 = 6,067.2 -> 6,067, not 6,068.
    per_code, total = compute_tax({"T08": 75_840, "T10": 100_000})
    assert per_code["T08"] == 6_067
    assert per_code["T10"] == 10_000
    assert total == 16_067


def test_tax_on_a_negative_line_still_floors():
    # floor(-30000 * 0.10) = -3000 exactly; no off-by-one from rounding.
    per_code, total = compute_tax({"T10": 540_000})
    assert total == 54_000


def test_subset_sum_refuses_to_guess_when_ambiguous():
    # Two different subsets both sum to 100 - must return None, not pick one.
    assert infer_codes_from_tax_bases([100, 100, 50], {"T08": 100, "T10": 150}) is None


def test_subset_sum_solves_the_unambiguous_case():
    codes = infer_codes_from_tax_bases([75_840, 100_000], {"T08": 75_840, "T10": 100_000})
    assert codes == ["T08", "T10"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
