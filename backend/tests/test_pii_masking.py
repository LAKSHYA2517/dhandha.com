import io

import pytest
from PIL import Image, ImageDraw, ImageFont

from app.ai_services import pii_masking
from app.ai_services.pii_masking import RedactionError, mask_dict, mask_text, redact_image

GSTIN = "27AAPFU0939F1ZV"
PAN = "ABCDE1234F"


@pytest.mark.parametrize("raw, expected_mask, pii_type", [
    (GSTIN, "[GSTIN ••••F1ZV]", "GSTIN"),
    (PAN, "[PAN ••••234F]", "PAN"),
    ("2345 6789 0123", "[AADHAAR ••••0123]", "AADHAAR"),
    ("234567890123", "[AADHAAR ••••0123]", "AADHAAR"),
    ("9876543210", "[PHONE ••••3210]", "PHONE"),
    ("+91 98765 43210", "[PHONE ••••3210]", "PHONE"),
    ("owner@apex.co.in", "[EMAIL ••••o.in]", "EMAIL"),
])
def test_mask_text_masks_each_type_keeping_last_4(raw, expected_mask, pii_type):
    masked, found = mask_text(f"Ref: {raw}.")
    assert masked == f"Ref: {expected_mask}."
    assert found == [pii_type]


def test_gstin_is_masked_as_gstin_not_as_embedded_pan():
    assert mask_text(f"GSTIN {GSTIN}") == ("GSTIN [GSTIN ••••F1ZV]", ["GSTIN"])


def test_aadhaar_first_digit_must_be_2_to_9():
    assert mask_text("1234 5678 9012")[1] == []


def test_mask_text_leaves_names_dates_and_plain_text_alone():
    text = "Apex Dynamics India Pvt. Ltd., valid until 10-09-2027, licence no. TL-48213"
    assert mask_text(text) == (text, [])


def test_mask_text_reports_each_type_once():
    _, found = mask_text(f"{PAN} and {PAN}, call 9876543210")
    assert found == ["PAN", "PHONE"]


def test_mask_dict_masks_nested_strings_only():
    data = {
        "holder_name": "Apex Dynamics",
        "contact": {"phone": "9876543210", "emails": ["a@b.com"]},
        "has_official_seal": True,
    }
    assert mask_dict(data) == {
        "holder_name": "Apex Dynamics",
        "contact": {"phone": "[PHONE ••••3210]", "emails": ["[EMAIL ••••.com]"]},
        "has_official_seal": True,
    }


def _ocr_text(image_bytes: bytes) -> str:
    lines, _ = pii_masking._get_ocr_engine()(Image.open(io.BytesIO(image_bytes)).convert("RGB"))
    return " ".join(text for _, text, *_ in lines or [])


def _fake_certificate() -> bytes:
    image = Image.new("RGB", (1100, 380), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=40)
    draw.text((40, 40), "Issued to: Apex Dynamics Pvt Ltd", fill="black", font=font)
    draw.text((40, 150), f"GSTIN: {GSTIN}", fill="black", font=font)
    draw.text((40, 260), f"PAN: {PAN}", fill="black", font=font)
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def test_redact_image_removes_gstin_and_pan_but_keeps_holder_name():
    original = _fake_certificate()
    # Sanity check: OCR can read both IDs before redaction, so the test is meaningful.
    assert GSTIN in _ocr_text(original) and PAN in _ocr_text(original)

    redacted, count = redact_image(original, "image/png")

    assert count == 2
    after = _ocr_text(redacted)
    assert not pii_masking._PII_REGEX.search(after.replace(" ", ""))
    assert "Apex Dynamics" in after


def test_redact_image_raises_on_unreadable_input():
    with pytest.raises(RedactionError):
        redact_image(b"not an image", "image/jpeg")


@pytest.mark.anyio
async def test_strict_mode_never_returns_unredacted_bytes(monkeypatch):
    monkeypatch.setattr(pii_masking.settings, "pii_masking_strict", True)
    assert await pii_masking.redact_image_for_llm(b"not an image", "image/jpeg") is None

    monkeypatch.setattr(pii_masking.settings, "pii_masking_strict", False)
    assert await pii_masking.redact_image_for_llm(b"not an image", "image/jpeg") == b"not an image"
