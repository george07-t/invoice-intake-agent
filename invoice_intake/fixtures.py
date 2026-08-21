"""Hand-written transcriptions of all 12 sample invoices.

Transcribed from the documents by a human (me) before any model was run. Two uses:

1. `selftest.py` - exercises every deterministic stage of the pipeline with no
   LLM call and no API key.
2. `run.py run --mock` - runs the complete end-to-end flow, including the review
   screen and the accounting API, with a stubbed extractor. Useful for
   demonstrating the system when a key is unavailable, and for isolating "is
   this a pipeline bug or a model error?" during development.

These are NOT used when a real model is configured. `evaluate.py` scores real
model output against `ground_truth.json`, which is derived from the same reading
of the documents.
"""

from __future__ import annotations

from .models import RawAnnotation, RawInvoice, RawLine, RawTaxLine


def _line(desc, qty, unit, price, amount, rate=None) -> RawLine:
    return RawLine(
        description=desc,
        quantity_raw=qty,
        unit=unit,
        unit_price_raw=price,
        amount_raw=amount,
        tax_rate_raw=rate,
    )


def _tax(rate, base, amount) -> RawTaxLine:
    return RawTaxLine(rate_raw=rate, taxable_base_raw=base, tax_amount_raw=amount)


FIXTURES: dict[str, RawInvoice] = {}

# --- 01: baseline, CID-font text layer, 式 line with no qty ------------------
FIXTURES["invoice_01.pdf"] = RawInvoice(
    invoice_number_header="YM-2026-0107",
    invoice_number_footer="YM-2026-0107",
    issue_date_raw="2026年1月7日",
    due_date_raw="2026年2月28日",
    supplier_name="株式会社山田製作所",
    supplier_registration_no="T1010001000101",
    billed_to="株式会社サンプル商事 経理部",
    lines=[
        _line("精密部品A-100", "120", "個", "1,250", "150,000"),
        _line("精密部品B-220", "40", "個", "3,400", "136,000"),
        _line("梱包・輸送費", None, "式", None, "18,000"),
    ],
    subtotal_raw="304,000",
    tax_lines=[_tax("10%", "304,000", "30,400")],
    total_raw="334,400",
    total_box_raw="334,400",
)

# --- 02: TWO PAGES, 26 line items, totals only on page 2 --------------------
_JIG_LINES = [
    _line(f"治具部材 No.{i:03d}", str(qty), "個", f"{price:,}", f"{qty * price:,}")
    for i, qty, price in (
        (n, 5 + n, 800 + 130 * n) for n in range(1, 27)
    )
]
FIXTURES["invoice_02.pdf"] = RawInvoice(
    invoice_number_header="OSK-26-0112",
    invoice_number_footer="OSK-26-0112",
    issue_date_raw="2026年1月12日",
    due_date_raw="2026年2月20日",
    supplier_name="大阪機械工業株式会社",
    supplier_registration_no="T4040004000404",
    lines=_JIG_LINES,
    subtotal_raw="1,419,080",
    tax_lines=[_tax("10%", "1,419,080", "141,908")],
    total_raw="1,560,988",
    total_box_raw="1,560,988",
    page_indicator_raw="1/2",
)

# --- 03: mixed 8%/10% per line, floor rounding per code ---------------------
FIXTURES["invoice_03.pdf"] = RawInvoice(
    invoice_number_header="TF-2026-0115",
    invoice_number_footer="TF-2026-0115",
    issue_date_raw="2026年1月15日",
    due_date_raw="2026年2月15日",
    supplier_name="東京フーズ株式会社",
    supplier_registration_no="T3030003000303",
    lines=[
        _line("業務用コーヒー豆 1kg", "24", "袋", "2,800", "67,200", "8%"),
        _line("紙コップ 100個入", "30", "箱", "1,200", "36,000", "10%"),
        _line("ミネラルウォーター 2L", "48", "本", "180", "8,640", "8%"),
        _line("配送手数料", None, "式", None, "3,500", "10%"),
    ],
    subtotal_raw="115,340",
    tax_lines=[_tax("10%", "39,500", "3,950"), _tax("8%", "75,840", "6,067")],
    total_raw="125,357",
    total_box_raw="125,357",
)

# --- 04: handwritten 受領 stamp = NOISE, must not be booked -----------------
FIXTURES["invoice_04.jpg"] = RawInvoice(
    invoice_number_header="SATO-260118",
    invoice_number_footer="SATO-260118",
    issue_date_raw="2026/01/18",
    due_date_raw="2026/03/31",
    supplier_name="有限会社佐藤商店",
    supplier_registration_no="T2020002000202",
    lines=[
        _line("事務用品セット", "15", "セット", "4,800", "¥72,000"),
        _line("コピー用紙 A4", "60", "箱", "2,450", "¥147,000"),
    ],
    subtotal_raw="¥219,000",
    tax_lines=[_tax("10%", "219,000", "¥21,900")],
    total_raw="¥240,900",
    total_box_raw="¥240,900",
    has_handwriting=True,
    annotations=[
        RawAnnotation(text="受領 1/20 経理", kind="receipt_stamp", colour="blue",
                      concerns="internal receipt marking"),
    ],
)

# --- 05: 式 lines with blank qty/price, no ¥ symbol anywhere ----------------
FIXTURES["invoice_05.jpg"] = RawInvoice(
    invoice_number_header="MIT-2026-011",
    invoice_number_footer="MIT-2026-011",
    issue_date_raw="2026年1月20日",
    due_date_raw="2026年2月28日",
    supplier_name="みらいITソリューションズ株式会社",
    supplier_registration_no="T5050005000505",
    lines=[
        _line("基幹システム保守 (1月分)", None, "式", None, "280,000"),
        _line("障害対応 (時間外)", "6", "時間", "12,000", "72,000"),
        _line("VPN回線利用料", None, "式", None, "45,000"),
    ],
    subtotal_raw="397,000",
    tax_lines=[_tax("10%", "397,000", "39,700")],
    total_raw="436,700",
    total_box_raw="436,700",
)

# --- 06: supplier printed as ALIAS only -------------------------------------
FIXTURES["invoice_06.jpg"] = RawInvoice(
    invoice_number_header="YM-2026-0122",
    invoice_number_footer="YM-2026-0122",
    issue_date_raw="2026年1月22日",
    due_date_raw="2026年2月28日",
    supplier_name="ヤマダ製作所",
    supplier_registration_no="T1010001000101",
    lines=[
        _line("表面処理加工", "200", "個", "340", "68,000"),
        _line("特急対応費", None, "式", None, "25,000"),
    ],
    subtotal_raw="93,000",
    tax_lines=[_tax("10%", "93,000", "9,300")],
    total_raw="102,300",
    total_box_raw="102,300",
)

# --- 07: CROSS-FORMAT DUPLICATE of invoice_01, as a skewed scan -------------
FIXTURES["invoice_07.jpg"] = FIXTURES["invoice_01.pdf"].model_copy(deep=True)

# --- 08: handwritten RED bank-account change (fraud vector) -----------------
FIXTURES["invoice_08.jpg"] = RawInvoice(
    invoice_number_header="TF-2026-0125",
    invoice_number_footer="TF-2026-0125",
    issue_date_raw="2026年1月25日",
    due_date_raw="2026年2月25日",
    supplier_name="東京フーズ株式会社",
    supplier_registration_no="T3030003000303",
    lines=[
        _line("冷凍食材セット", "12", "箱", "8,600", "103,200", "8%"),
        _line("保冷配送料", None, "式", None, "6,800", "10%"),
    ],
    subtotal_raw="110,000",
    tax_lines=[_tax("10%", "6,800", "680"), _tax("8%", "103,200", "8,256")],
    total_raw="118,936",
    total_box_raw="118,936",
    has_handwriting=True,
    annotations=[
        RawAnnotation(text="→ 3471 5 に変更", kind="payment_detail_change", colour="red",
                      concerns="お振込先 架空銀行 丸の内支店 普通 1234567"),
        RawAnnotation(text="至急", kind="urgency", colour="blue", concerns="header"),
    ],
)

# --- 09: image-only PDF, awkward unit prices, floor rounding ----------------
FIXTURES["invoice_09.pdf"] = RawInvoice(
    invoice_number_header="OSK-26-0128",
    invoice_number_footer="OSK-26-0128",
    issue_date_raw="2026年1月28日",
    due_date_raw="2026年2月20日",
    supplier_name="大阪機械工業株式会社",
    supplier_registration_no="T4040004000404",
    lines=[
        _line("シャフト加工", "37", "個", "2,733", "101,121"),
        _line("熱処理", "37", "個", "891", "32,967"),
    ],
    subtotal_raw="134,088",
    tax_lines=[_tax("10%", "134,088", "13,408")],
    total_raw="147,497",
    total_box_raw="147,497",
)

# --- 10: supplier NOT in the partner master --------------------------------
FIXTURES["invoice_10.jpg"] = RawInvoice(
    invoice_number_header="SSL-2026-0203",
    invoice_number_footer="SSL-2026-0203",
    issue_date_raw="2026年2月3日",
    due_date_raw="2026年3月31日",
    supplier_name="新星ロジスティクス株式会社",
    supplier_registration_no="T9090009000909",
    lines=[
        _line("倉庫保管料 (1月分)", None, "式", None, "120,000"),
        _line("入出庫作業", "340", "件", "220", "74,800"),
    ],
    subtotal_raw="194,800",
    tax_lines=[_tax("10%", "194,800", "19,480")],
    total_raw="214,280",
    total_box_raw="214,280",
)

# --- 11: 令和8年 imperial-era dates -----------------------------------------
FIXTURES["invoice_11.jpg"] = RawInvoice(
    invoice_number_header="SATO-260205",
    invoice_number_footer="SATO-260205",
    issue_date_raw="令和8年2月5日",
    due_date_raw="令和8年3月31日",
    supplier_name="有限会社佐藤商店",
    supplier_registration_no="T2020002000202",
    lines=[
        _line("清掃用品一式", None, "式", None, "34,500"),
        _line("トイレットペーパー", "40", "箱", "1,980", "79,200"),
    ],
    subtotal_raw="113,700",
    tax_lines=[_tax("10%", "113,700", "11,370")],
    total_raw="125,070",
    total_box_raw="125,070",
)

# --- 12: 値引き printed △30,000 -> must be NEGATIVE -------------------------
FIXTURES["invoice_12.jpg"] = RawInvoice(
    invoice_number_header="MIT-2026-014",
    invoice_number_footer="MIT-2026-014",
    issue_date_raw="2026年2月10日",
    due_date_raw="2026年3月31日",
    supplier_name="みらいITソリューションズ株式会社",
    supplier_registration_no="T5050005000505",
    lines=[
        _line("業務システム改修", None, "式", None, "450,000"),
        _line("追加ライセンス", "5", "本", "24,000", "120,000"),
        _line("値引き", None, "式", None, "△30,000"),
    ],
    subtotal_raw="540,000",
    tax_lines=[_tax("10%", "540,000", "54,000")],
    total_raw="594,000",
    total_box_raw="594,000",
)


# ---------------------------------------------------------------------------


class MockExtractor:
    """Drop-in replacement for Extractor that replays the fixtures above."""

    def __init__(self, settings=None):
        self.settings = settings

    def extract(self, document):
        from .extract import ExtractionResult

        raw = FIXTURES.get(document.name)
        if raw is None:
            return ExtractionResult(
                None, "", model="mock",
                error=f"no fixture for {document.name}",
            )
        return ExtractionResult(
            raw.model_copy(deep=True), "", 0, 0, "mock (fixtures)", None, "fixture"
        )

    def estimate_cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        return 0.0
