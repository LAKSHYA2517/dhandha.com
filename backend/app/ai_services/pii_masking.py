"""PII masking applied before anything reaches an LLM, and again before storage.

Layer 1 (redact_image): local OCR finds ID numbers and contact details on the
certificate photo and blacks them out, so the raw values never leave the server.
Layer 2 (mask_text / mask_dict): the same patterns are masked in text that gets
stored, returned to buyers or logged, in case OCR missed something.

Deliberately NOT masked: company/holder names and addresses. The WhatsApp flow
compares the name and city printed on the certificate with the vendor's
registered company to catch someone uploading another company's documents, so
the model has to be able to read them. The trade-off is that the LLM still sees
the business name and address; only personal identifiers are hidden.
"""
import asyncio
import io
import logging
import re
from functools import lru_cache

from PIL import Image, ImageDraw, ImageOps
from rapidocr_onnxruntime import RapidOCR

from app.core.config import settings

logger = logging.getLogger(__name__)

# Order matters: GSTIN contains a PAN, so it's tried first; a 12-digit Aadhaar
# is tried before the 10-digit mobile pattern.
_PII_PATTERNS = {
    "GSTIN": r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b",
    "PAN": r"\b[A-Z]{5}\d{4}[A-Z]\b",
    "AADHAAR": r"(?<!\d)[2-9]\d{3} ?\d{4} ?\d{4}(?!\d)",
    "PHONE": r"(?<![\d+])(?:\+91[ -]?|0)?[6-9]\d{4}[ -]?\d{5}(?!\d)",
    "EMAIL": r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+",
}
_PII_REGEX = re.compile("|".join(f"(?P<{name}>{pattern})" for name, pattern in _PII_PATTERNS.items()))


class RedactionError(Exception):
    """The image couldn't be OCR'd, so we can't tell whether it contains PII."""


def mask_text(text: str) -> tuple[str, list[str]]:
    """Returns the masked text and the PII types found, e.g. "[PAN ••••234F]"."""
    found = []

    def replace(match: re.Match) -> str:
        if match.lastgroup not in found:
            found.append(match.lastgroup)
        return f"[{match.lastgroup} ••••{match.group()[-4:]}]"

    return _PII_REGEX.sub(replace, text), found


def _mask_value(value):
    if isinstance(value, str):
        return mask_text(value)[0]
    if isinstance(value, dict):
        return mask_dict(value)
    if isinstance(value, list):
        return [_mask_value(item) for item in value]
    return value


def mask_dict(d: dict) -> dict:
    return {key: _mask_value(value) for key, value in d.items()}


@lru_cache
def _get_ocr_engine() -> RapidOCR:
    return RapidOCR()


def redact_image(image_bytes: bytes, mime_type: str) -> tuple[bytes, int]:
    """Blacks out PII found by local OCR. Returns (image bytes, number of redactions).

    mime_type is unused for encoding: the output keeps the input's actual file
    format so the caller's mime_type stays correct for the LLM call."""
    try:
        original = Image.open(io.BytesIO(image_bytes))
        image_format = original.format or "PNG"
        # Apply the EXIF rotation so OCR boxes and drawn boxes use the same coordinates.
        image = ImageOps.exif_transpose(original).convert("RGB")
        ocr_lines, _ = _get_ocr_engine()(image)
    except Exception as exc:
        raise RedactionError(f"Could not OCR {mime_type} image") from exc
    if not ocr_lines:
        raise RedactionError("OCR found no text in the image")

    draw = ImageDraw.Draw(image)
    redactions = 0
    for box, text, *_ in ocr_lines:
        # ponytail: assumes near-horizontal lines and evenly spaced characters, and an
        # ID split by OCR ("ABCDE 1234F") or misread (O vs 0) won't match. Layer 2
        # masks text output regardless; per-word boxes from OCR are the upgrade path.
        xs, ys = [p[0] for p in box], [p[1] for p in box]
        left, top, bottom = min(xs), min(ys), max(ys)
        char_width = (max(xs) - left) / max(len(text), 1)
        pad = char_width  # one character of slack each side absorbs variable-width fonts
        for match in _PII_REGEX.finditer(text):
            draw.rectangle(
                [left + match.start() * char_width - pad, top - pad / 2,
                 left + match.end() * char_width + pad, bottom + pad / 2],
                fill="black",
            )
            redactions += 1

    if redactions == 0:
        return image_bytes, 0
    out = io.BytesIO()
    image.save(out, format=image_format, quality=95)
    return out.getvalue(), redactions


async def redact_image_for_llm(image_bytes: bytes, mime_type: str) -> bytes | None:
    """Image bytes that are safe to send to the LLM, or None if they must not be sent.

    With PII_MASKING_STRICT (default), an image we couldn't OCR is never sent:
    we can't prove it's PII-free. Non-strict mode falls back to the original."""
    try:
        redacted, _ = await asyncio.to_thread(redact_image, image_bytes, mime_type)
        return redacted
    except RedactionError:
        if settings.pii_masking_strict:
            logger.warning("PII redaction failed; image withheld from the LLM (strict mode)", exc_info=True)
            return None
        logger.warning("PII redaction failed; sending the original image (PII_MASKING_STRICT=false)", exc_info=True)
        return image_bytes
