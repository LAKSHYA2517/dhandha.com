import asyncio
import json
import re
import uuid
from pathlib import Path

from google.genai import types
from qdrant_client.models import PointStruct

from app.ai_services.json_utils import parse_json_response
from app.core.config import settings
from app.core.llm import generate_content_with_retry
from app.core.vector_db import TRADE_POLICIES_COLLECTION, get_embedding_model, get_qdrant_client

CHUNK_SIZE = 500
TOP_K = 3

EVALUATION_PROMPT = """Based on this trade policy:
{context}

Does this vendor comply?

Vendor profile:
{vendor_data}

Trade route: {trade_route}

Provide a 'Regulatory Fit Score' (0.0 to 1.0) and a brief 2-sentence explanation of why.
Respond as raw JSON only, matching this schema:
{{"regulatory_fit_score": <float 0.0-1.0>, "explanation": "<brief 2-sentence explanation>"}}"""

STRICT_JSON_SUFFIX = """

IMPORTANT: Your previous reply could not be parsed. Reply with ONLY the JSON object above — \
no markdown, no code fences, no text before or after it."""


class ComplianceEvaluationError(Exception):
    """The LLM didn't return a usable regulatory-fit JSON, even after one stricter retry."""


def _chunk_text(text: str, chunk_size: int = CHUNK_SIZE) -> list[str]:
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if not paragraphs:
        paragraphs = [text.strip()]

    chunks = []
    for paragraph in paragraphs:
        for i in range(0, len(paragraph), chunk_size):
            chunks.append(paragraph[i:i + chunk_size])
    return chunks


async def _embed(texts: list[str]) -> list[list[float]]:
    model = get_embedding_model()
    embeddings = await asyncio.to_thread(model.encode, texts)
    return [embedding.tolist() for embedding in embeddings]


def _chunk_id(source: str, index: int) -> str:
    # Same file + same chunk position -> same ID on every run, so re-ingesting
    # on restart overwrites existing points instead of duplicating them.
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{source}:{index}"))


async def ingest_policy(text: str, source: str) -> int:
    chunks = _chunk_text(text)
    if not chunks:
        return 0
    vectors = await _embed(chunks)

    points = [
        PointStruct(id=_chunk_id(source, i), vector=vector, payload={"text": chunk, "source": source})
        for i, (chunk, vector) in enumerate(zip(chunks, vectors))
    ]

    client = get_qdrant_client()
    await client.upsert(collection_name=TRADE_POLICIES_COLLECTION, points=points)
    return len(points)


async def ingest_policy_dir(path: str | Path) -> int:
    # ponytail: if a file shrinks, its old higher-index chunks stay in a persistent
    # Qdrant; delete points by "source" before upserting if policies get edited often.
    total = 0
    for file in sorted(Path(path).glob("*.txt")):
        total += await ingest_policy(file.read_text(encoding="utf-8"), file.name)
    return total


async def _retrieve_context(trade_route: str, top_k: int = TOP_K) -> list[dict]:
    [query_vector] = await _embed([trade_route])

    client = get_qdrant_client()
    response = await client.query_points(
        collection_name=TRADE_POLICIES_COLLECTION,
        query=query_vector,
        limit=top_k,
    )
    return [point.payload for point in response.points]


def _parse_evaluation(text: str) -> dict:
    """Raises ValueError/KeyError/TypeError if the LLM output isn't the expected JSON."""
    result = parse_json_response(text)
    score = float(result["regulatory_fit_score"])
    return {
        "regulatory_fit_score": min(1.0, max(0.0, score)),
        "explanation": str(result["explanation"]),
    }


async def evaluate_compliance(vendor_data: dict, trade_route: str) -> dict:
    payloads = await _retrieve_context(trade_route)
    context = (
        "\n---\n".join(p["text"] for p in payloads)
        if payloads else "No specific trade policy on file for this route."
    )
    sources = list(dict.fromkeys(p["source"] for p in payloads))  # dedupe, keep rank order

    prompt = EVALUATION_PROMPT.format(
        context=context,
        vendor_data=json.dumps(vendor_data),
        trade_route=trade_route,
    )

    # First attempt uses the normal prompt; if the reply isn't valid JSON with
    # both keys, try exactly once more with a stricter instruction.
    last_error = None
    for contents in (prompt, prompt + STRICT_JSON_SUFFIX):
        response = await generate_content_with_retry(
            model=settings.gemini_text_model,
            contents=contents,
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        try:
            evaluation = _parse_evaluation(response.text or "")
        except (ValueError, KeyError, TypeError) as exc:
            last_error = exc
            continue
        return {**evaluation, "sources": sources}

    raise ComplianceEvaluationError(
        f"LLM returned an unparseable regulatory-fit response after a retry: {last_error!r}"
    ) from last_error
