import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Distance, VectorParams

from app.ai_services import rag_policy
from app.core.vector_db import EMBEDDING_DIM, TRADE_POLICIES_COLLECTION


def test_chunk_text_splits_on_blank_lines():
    assert rag_policy._chunk_text("first para\n\n  \n\nsecond para") == ["first para", "second para"]


def test_chunk_text_splits_long_paragraph_by_size():
    chunks = rag_policy._chunk_text("a" * 1200, chunk_size=500)
    assert [len(c) for c in chunks] == [500, 500, 200]


def test_chunk_text_empty_input_gives_no_chunks():
    assert rag_policy._chunk_text("   ") == []


def test_chunk_id_is_deterministic():
    assert rag_policy._chunk_id("gst.txt", 0) == rag_policy._chunk_id("gst.txt", 0)
    assert rag_policy._chunk_id("gst.txt", 0) != rag_policy._chunk_id("gst.txt", 1)
    assert rag_policy._chunk_id("gst.txt", 0) != rag_policy._chunk_id("fssai.txt", 0)


@pytest.mark.anyio
async def test_ingest_dir_then_query_returns_chunk(tmp_path, monkeypatch):
    # Own in-memory client, so the test never touches a real QDRANT_URL from .env.
    client = AsyncQdrantClient(location=":memory:")
    await client.create_collection(
        collection_name=TRADE_POLICIES_COLLECTION,
        vectors_config=VectorParams(size=EMBEDDING_DIM, distance=Distance.COSINE),
    )
    monkeypatch.setattr(rag_policy, "get_qdrant_client", lambda: client)

    (tmp_path / "textiles.txt").write_text(
        "Indian textile and garment exporters shipping to the UAE need an IEC.\n\n"
        "A Certificate of Origin is needed to claim CEPA preferential duty."
    )

    assert await rag_policy.ingest_policy_dir(tmp_path) == 2
    # Re-ingesting (e.g. app restart) must upsert, not duplicate.
    assert await rag_policy.ingest_policy_dir(tmp_path) == 2
    assert (await client.count(TRADE_POLICIES_COLLECTION)).count == 2

    results = await rag_policy._retrieve_context("India to UAE textile export")
    assert len(results) >= 1
    assert results[0]["source"] == "textiles.txt"
