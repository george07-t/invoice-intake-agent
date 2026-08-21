"""Vision extraction through any OpenAI-compatible endpoint.

Provider-agnostic by design: set LLM_BASE_URL / LLM_MODEL / LLM_API_KEY and the
same code runs against OpenRouter, Gemini's OpenAI-compatibility layer, OpenAI,
DeepInfra, or a local vLLM / LM Studio / Ollama server.

Two deliberate choices:

1. IMAGE-FIRST, even for the PDFs that have a usable text layer.
   Layout carries meaning on these documents - 税率 is a *column*, △ is a
   *glyph*, 御請求金額 is a *region*. Linearised text loses all of it, and
   handwriting only exists in pixels. Where a text layer does exist it is passed
   alongside as a spelling aid for kanji and long digit strings, with the model
   told explicitly that the pixels win.

2. The model TRANSCRIBES; it does not COMPUTE.
   Numbers and dates come back as the literal strings printed on the page.
   Signs, era years and arithmetic are all handled in normalize.py.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Optional

from openai import OpenAI

from .config import SETTINGS, Settings
from .ingest import Document
from .models import RawInvoice

SYSTEM_PROMPT = """\
You are a meticulous accounts-payable data-entry specialist working with Japanese \
supplier invoices (請求書 / 御請求書).

Your job is TRANSCRIPTION, not interpretation. Downstream software performs all \
arithmetic, sign handling and calendar conversion. You must copy what is printed, \
character for character.

ABSOLUTE RULES

1. VERBATIM NUMBERS. Copy every number exactly as printed, keeping commas, the ¥ \
   symbol, and any leading △ ▲ ▽ or minus sign. A 値引き (discount) row printed as \
   "△30,000" MUST be transcribed as "△30,000" - never as "30,000" and never as \
   "-30000". The triangle is how Japanese ledgers mark a negative and dropping it \
   silently corrupts the invoice total.

1b. TRAILING DASHES AND 也 ARE PART OF THE AMOUNT. Japanese invoices close an    amount with a "security frame" against tampering - "¥12,000-" or    "金12,000円也". Copy it exactly as printed, including the trailing dash. Do NOT    read it as a minus sign and do NOT drop it; downstream code knows what it    means. The same applies to a leading ¥ in front of a △, as in "¥△30,000".

2. VERBATIM DATES. If a date is printed in Japanese imperial-era form such as \
   "令和8年2月5日", transcribe that exact string. Do NOT convert it to a Gregorian \
   year. Likewise keep "2026年1月20日" and "2026/01/18" in their printed form.

3. SUPPLIER vs RECIPIENT. The supplier is the company ISSUING the invoice - the \
   address block in the upper right, above 登録番号 and TEL. The company marked \
   with 御中 (typically 株式会社サンプル商事 経理部) is the RECIPIENT and must \
   never be reported as the supplier.

4. BLANK MEANS NULL. Service and lump-sum rows (単位 = 式) frequently have empty \
   数量 and 単価 cells. Report those as null. Never invent 1, never copy a value \
   from a neighbouring row.

5. PER-LINE TAX RATE. Some invoices have a 税率 column with a mix of 8% and 10% \
   (8% is the 軽減税率 for food and drink). Record the rate printed on THAT row. \
   If the invoice has no 税率 column at all, use null - do not guess.

6. EVERY ROW, EVERY PAGE. If several page images are supplied they are ONE invoice \
   continued across pages (look for "1/2" or "（明細つづき）"). Return a single \
   combined result whose `lines` array contains the rows from all pages in order. \
   Never truncate a long table or summarise it as "and so on".

7. HANDWRITING IS NOT INVOICE DATA. Anything handwritten, stamped, or added after \
   printing goes in `annotations` and nowhere else. It is never a line item, and a \
   handwritten correction must NOT overwrite the printed value. Classify each one:
     - receipt_stamp        e.g. a 受領 date stamp added by our own staff
     - payment_detail_change e.g. a change to the お振込先 bank account
     - urgency              e.g. 至急
     - amount_correction    a changed figure
     - other
   Set has_handwriting=true whenever any handwriting is visible.

8. THE FOOTER NUMBER. These invoices repeat the invoice number in small text at the \
   bottom right of the page. Report it in invoice_number_footer exactly as printed. \
   It is used as an independent cross-check, so never copy the header value there - \
   if it is genuinely absent, return null.

Return only the structured object. No commentary."""


USER_INSTRUCTION = """\
Transcribe this Japanese invoice into the required structure.

Work through it in this order:
  1. Header  - 請求書番号, 発行日, お支払期日
  2. Supplier block (upper right) - company name, 登録番号
  3. The 品名・摘要 item table - EVERY row, in printed order, all pages
  4. The summary block - 小計, each 消費税 row with its 対象 base, 合計
  5. The 御請求金額（税込） headline box
  6. The footer invoice number (small, bottom right)
  7. Any handwriting or stamps -> annotations

Remember: copy figures and dates verbatim, keep △ signs, leave blank cells null."""


@dataclass
class ExtractionResult:
    invoice: Optional[RawInvoice]
    raw_response: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = ""
    error: Optional[str] = None
    json_mode: str = ""

    @property
    def ok(self) -> bool:
        return self.invoice is not None


# ---------------------------------------------------------------------------
# JSON schema plumbing
# ---------------------------------------------------------------------------


def _strictify(node: Any) -> Any:
    """Make a Pydantic-generated schema acceptable to OpenAI strict mode.

    Strict mode wants every object closed (`additionalProperties: false`) and
    every property listed in `required`; it rejects `default`. Optional fields
    stay expressible because Pydantic emits them as anyOf[..., null].
    """
    if isinstance(node, list):
        return [_strictify(item) for item in node]
    if not isinstance(node, dict):
        return node

    node = {k: _strictify(v) for k, v in node.items() if k not in {"default", "title"}}
    if node.get("type") == "object" or "properties" in node:
        node["additionalProperties"] = False
        if "properties" in node:
            node["required"] = list(node["properties"].keys())
    return node


def build_schema() -> dict:
    return _strictify(RawInvoice.model_json_schema())


_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json(text: str) -> Optional[dict]:
    """Best-effort JSON recovery for endpoints with no structured-output support."""
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    match = _JSON_BLOCK.search(cleaned)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class Extractor:
    """Thin wrapper that negotiates structured-output support once, then reuses it."""

    # Tried in order; the first that the endpoint accepts is remembered.
    MODES = ("json_schema_strict", "json_schema", "json_object", "text")

    def __init__(self, settings: Settings = SETTINGS):
        if not settings.llm_configured:
            raise RuntimeError(
                "LLM is not configured. Copy .env.example to .env and set "
                "LLM_API_KEY, LLM_BASE_URL and LLM_MODEL."
            )
        self.settings = settings
        self.client = OpenAI(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            timeout=180.0,
            max_retries=2,
        )
        self.schema = build_schema()
        self._mode: Optional[str] = None

    # -- request shaping ----------------------------------------------------

    def _response_format(self, mode: str) -> Optional[dict]:
        if mode == "json_schema_strict":
            return {
                "type": "json_schema",
                "json_schema": {
                    "name": "japanese_invoice",
                    "strict": True,
                    "schema": self.schema,
                },
            }
        if mode == "json_schema":
            return {
                "type": "json_schema",
                "json_schema": {"name": "japanese_invoice", "schema": self.schema},
            }
        if mode == "json_object":
            return {"type": "json_object"}
        return None

    def _build_messages(self, document: Document, mode: str) -> list[dict]:
        content: list[dict] = [{"type": "text", "text": USER_INSTRUCTION}]

        for page in document.pages:
            if len(document.pages) > 1:
                content.append(
                    {
                        "type": "text",
                        "text": f"--- page {page.index + 1} of {len(document.pages)} ---",
                    }
                )
            content.append(
                {"type": "image_url", "image_url": {"url": page.as_data_url()}}
            )

        text_layer = document.combined_text_layer
        if text_layer:
            content.append(
                {
                    "type": "text",
                    "text": (
                        "Reference: an embedded text layer was recovered from this PDF. "
                        "Use it to confirm kanji spellings and long digit strings. "
                        "Where it disagrees with the image, THE IMAGE WINS - the text "
                        "layer has no column structure and omits handwriting.\n\n"
                        f"<text_layer>\n{text_layer}\n</text_layer>"
                    ),
                }
            )

        system = SYSTEM_PROMPT
        if mode in {"json_object", "text"}:
            system += (
                "\n\nRespond with a single JSON object matching this schema "
                "(no markdown fence, no commentary):\n"
                + json.dumps(self.schema, ensure_ascii=False)
            )

        return [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ]

    # -- public API ---------------------------------------------------------

    def extract(self, document: Document) -> ExtractionResult:
        modes = [self._mode] if self._mode else list(self.MODES)
        last_error: Optional[str] = None

        for mode in modes:
            try:
                kwargs: dict[str, Any] = {
                    "model": self.settings.llm_model,
                    "messages": self._build_messages(document, mode),
                    "max_tokens": 8192,
                    "temperature": 0,
                }
                response_format = self._response_format(mode)
                if response_format:
                    kwargs["response_format"] = response_format

                response = self.client.chat.completions.create(**kwargs)
            except Exception as exc:  # noqa: BLE001 - provider errors vary wildly
                last_error = f"{type(exc).__name__}: {exc}"
                if self._mode:  # already-negotiated mode failed -> real error
                    return ExtractionResult(
                        None, "", model=self.settings.llm_model,
                        error=last_error, json_mode=mode,
                    )
                continue  # try a less demanding response_format

            text = (response.choices[0].message.content or "").strip()
            usage = getattr(response, "usage", None)
            prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
            completion_tokens = getattr(usage, "completion_tokens", 0) or 0

            payload = _extract_json(text)
            if payload is None:
                last_error = "model did not return parseable JSON"
                if self._mode:
                    return ExtractionResult(
                        None, text, prompt_tokens, completion_tokens,
                        self.settings.llm_model, last_error, mode,
                    )
                continue

            self._mode = mode
            try:
                invoice = RawInvoice.model_validate(payload)
            except Exception as exc:  # noqa: BLE001 - pydantic ValidationError
                return ExtractionResult(
                    None, text, prompt_tokens, completion_tokens,
                    self.settings.llm_model,
                    f"schema validation failed: {exc}", mode,
                )

            return ExtractionResult(
                invoice, text, prompt_tokens, completion_tokens,
                self.settings.llm_model, None, mode,
            )

        return ExtractionResult(
            None, "", model=self.settings.llm_model,
            error=last_error or "no response_format mode succeeded",
        )

    def estimate_cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        return (
            prompt_tokens * self.settings.cost_input_per_mtok
            + completion_tokens * self.settings.cost_output_per_mtok
        ) / 1_000_000
