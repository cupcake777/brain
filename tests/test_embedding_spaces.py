from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from hermes import embedding
from hermes.repository import HermesRepository


def _proposal(proposal_id: str) -> dict[str, object]:
    return {
        "proposal_id": proposal_id,
        "source_agent": "test",
        "source_host": "test",
        "created_at": "2026-12-04T00:00:00+00:00",
        "project_key": "brain",
        "category": "workflow",
        "risk_level": "low",
        "summary": "Parallel vector index",
        "observation": "Build a second embedding space before cutover.",
        "why_it_matters": "The old index must remain available for rollback.",
        "suggested_memory": "Use an isolated vector table for dimensional migrations.",
        "scope": "project",
        "evidence": json.dumps([{"source_type": "test", "source_uri": "test://embedding-space"}]),
        "state": "pending",
        "semantic_hash": proposal_id,
        "inserted_at": "2026-12-04T00:00:00+00:00",
    }


def test_v2_embedding_space_is_isolated_from_legacy_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAIN_EMBEDDING_TABLE", "entity_embeddings_v2")
    repo = HermesRepository(tmp_path / "brain.sqlite3")

    repo._store_embedding(
        "proposal", "p1", "hash-v2", "BAAI/bge-m3",
        vector=[0.1, 0.2, 0.3], status="ready",
    )

    with repo._connect() as connection:
        legacy = connection.execute("SELECT COUNT(*) FROM entity_embeddings").fetchone()[0]
        v2 = connection.execute(
            "SELECT model, dimension, status FROM entity_embeddings_v2 WHERE entity_type='proposal' AND entity_id='p1'"
        ).fetchone()
    assert legacy == 0
    assert tuple(v2) == ("BAAI/bge-m3", 3, "ready")


def test_invalid_embedding_table_name_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAIN_EMBEDDING_TABLE", "entity_embeddings; DROP TABLE proposals")
    repo = HermesRepository(tmp_path / "brain.sqlite3")

    with pytest.raises(ValueError, match="BRAIN_EMBEDDING_TABLE"):
        repo.embedding_status()


def test_provider_rejects_wrong_vector_dimension(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRAIN_DISABLE_EMBEDDINGS", raising=False)
    monkeypatch.setenv("EMBED_BASE_URL", "https://embedding.invalid/v1")
    monkeypatch.setenv("EMBED_API_KEY", "fixture-key")
    monkeypatch.setenv("EMBED_MODEL", "BAAI/bge-m3")
    monkeypatch.setenv("EMBED_DIMENSIONS", "1024")
    embedding._embed_cache.clear()
    real_client = httpx.Client
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.1] * 512}]},
            request=request,
        )
    )
    monkeypatch.setattr(
        embedding.httpx,
        "Client",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )

    with pytest.raises(RuntimeError, match="expected 1024, got 512"):
        embedding.embed_texts(["dimension probe"])


def test_provider_config_accepts_explicit_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRAIN_DISABLE_EMBEDDINGS", raising=False)
    monkeypatch.setenv("EMBED_BASE_URL", "https://embedding.invalid/v1")
    monkeypatch.setenv("EMBED_API_KEY", "fixture-key")
    monkeypatch.setenv("EMBED_TIMEOUT_SECONDS", "180")

    assert embedding.provider_config()["timeout_seconds"] == 180.0


def test_embed_texts_splits_provider_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRAIN_DISABLE_EMBEDDINGS", raising=False)
    monkeypatch.setenv("EMBED_BASE_URL", "https://embedding.invalid/v1")
    monkeypatch.setenv("EMBED_API_KEY", "fixture-key")
    monkeypatch.setenv("EMBED_MODEL", "BAAI/bge-m3")
    monkeypatch.setenv("EMBED_DIMENSIONS", "3")
    monkeypatch.setenv("EMBED_BATCH_SIZE", "2")
    embedding._embed_cache.clear()
    sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        sizes.append(len(payload["input"]))
        return httpx.Response(
            200,
            json={"data": [{"index": index, "embedding": [1.0, 0.0, 0.0]} for index, _ in enumerate(payload["input"])]},
        )

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client
    monkeypatch.setattr(
        embedding.httpx,
        "Client",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )

    vectors = embedding.embed_texts(["one", "two", "three", "four", "five"])

    assert sizes == [2, 2, 1]
    assert vectors is not None and len(vectors) == 5


def test_embed_texts_rejects_duplicate_provider_indices(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRAIN_DISABLE_EMBEDDINGS", raising=False)
    monkeypatch.setenv("EMBED_BASE_URL", "https://embedding.invalid/v1")
    monkeypatch.setenv("EMBED_API_KEY", "fixture-key")
    monkeypatch.setenv("EMBED_MODEL", "BAAI/bge-m3")
    monkeypatch.setenv("EMBED_DIMENSIONS", "3")
    embedding._embed_cache.clear()
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={"data": [
                {"index": 0, "embedding": [1.0, 0.0, 0.0]},
                {"index": 0, "embedding": [0.0, 1.0, 0.0]},
            ]},
            request=request,
        )
    )
    real_client = httpx.Client
    monkeypatch.setattr(
        embedding.httpx,
        "Client",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )

    with pytest.raises(RuntimeError, match="invalid indices"):
        embedding.embed_texts(["one", "two"])


def test_backfill_targets_selected_space_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAIN_EMBEDDING_TABLE", "entity_embeddings_v2")
    monkeypatch.setattr(
        "hermes.embedding.provider_config",
        lambda: {
            "enabled": True,
            "disabled": False,
            "configured": True,
            "provider": "test",
            "model": "BAAI/bge-m3",
            "base_url": "https://embedding.invalid/v1",
            "dimensions": 3,
        },
    )
    monkeypatch.setattr("hermes.embedding.embed_texts", lambda texts: [[1.0, 0.0, 0.0] for _ in texts])
    repo = HermesRepository(tmp_path / "brain.sqlite3")
    repo.insert_proposal(_proposal("p1"))

    result = repo.backfill_embeddings(entity_type="proposal", batch_size=8)

    assert result["failed"] == 0
    assert result["model"] == "BAAI/bge-m3"
    with repo._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM entity_embeddings").fetchone()[0] == 0
        row = connection.execute(
            "SELECT dimension, status FROM entity_embeddings_v2 WHERE entity_type='proposal' AND entity_id='p1'"
        ).fetchone()
    assert tuple(row) == (3, "ready")


def test_backfill_replaces_ready_row_with_wrong_dimension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRAIN_EMBEDDING_TABLE", "entity_embeddings_v2")
    monkeypatch.setattr(
        "hermes.embedding.provider_config",
        lambda: {
            "enabled": True,
            "disabled": False,
            "configured": True,
            "provider": "test",
            "model": "BAAI/bge-m3",
            "base_url": "https://embedding.invalid/v1",
            "dimensions": 3,
        },
    )
    monkeypatch.setattr("hermes.embedding.embed_texts", lambda texts: [[1.0, 0.0, 0.0] for _ in texts])
    repo = HermesRepository(tmp_path / "brain.sqlite3")
    repo.insert_proposal(_proposal("p1"))
    text = repo._proposal_embedding_text(dict(repo.get_proposal("p1")))
    repo._store_embedding(
        "proposal",
        "p1",
        repo._embedding_hash(text),
        "BAAI/bge-m3",
        vector=[1.0, 0.0],
        status="ready",
    )

    result = repo.backfill_embeddings(entity_type="proposal", batch_size=8)

    assert result["needed"] == 1
    assert result["embedded"] == 1
    with repo._connect() as connection:
        row = connection.execute(
            "SELECT dimension,status FROM entity_embeddings_v2 WHERE entity_type='proposal' AND entity_id='p1'"
        ).fetchone()
    assert tuple(row) == (3, "ready")


def test_backfill_without_dimension_keeps_legacy_ready_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hermes.embedding.provider_config",
        lambda: {
            "enabled": True,
            "disabled": False,
            "configured": True,
            "provider": "test",
            "model": "legacy",
            "base_url": "https://embedding.invalid/v1",
            "dimensions": 0,
        },
    )
    repo = HermesRepository(tmp_path / "brain.sqlite3")
    repo.insert_proposal(_proposal("p1"))
    text = repo._proposal_embedding_text(dict(repo.get_proposal("p1")))
    repo._store_embedding(
        "proposal", "p1", repo._embedding_hash(text), "legacy",
        vector=[1.0, 0.0], status="ready",
    )

    result = repo.backfill_embeddings(entity_type="proposal", batch_size=8)

    assert result["needed"] == 0
    assert result["embedded"] == 0


def test_semantic_read_uses_selected_space_and_matching_model_dimension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = HermesRepository(tmp_path / "brain.sqlite3")
    with repo._connect() as connection:
        connection.execute(
            "INSERT INTO knowledge_nodes (id,parent_id,content,summary,category,domain,stage,operation,confidence,source,evidence,supersedes,merged_from,contradicts,verified_by,created_at,refined_at,verified_at,deprecated_at,retrieval_count,last_used_at,correction_count,outcome_count,last_outcome_at,kind,trigger_terms,use_when,avoid_when,success_signal,failure_signal) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("k1",None,"content","summary","fact","general","verified","draft",1.0,"test","[]",None,"[]","[]","[]","2026-12-04T00:00:00+00:00",None,None,None,0,None,0,0,None,"lesson","","","","",""),
        )
    repo._store_embedding("knowledge", "k1", "old", "legacy", vector=[1.0, 0.0], status="ready")
    monkeypatch.setenv("BRAIN_EMBEDDING_TABLE", "entity_embeddings_v2")
    repo._store_embedding("knowledge", "k1", "new", "BAAI/bge-m3", vector=[1.0, 0.0, 0.0], status="ready")
    monkeypatch.setattr("hermes.embedding.embed_text", lambda text: [1.0, 0.0, 0.0])
    monkeypatch.setattr(
        "hermes.embedding.provider_config",
        lambda: {"model": "BAAI/bge-m3", "dimensions": 3},
    )

    assert repo._semantic_knowledge_scores("query") == {"k1": 1.0}

    monkeypatch.setattr(
        "hermes.embedding.provider_config",
        lambda: {"model": "other-model", "dimensions": 3},
    )
    assert repo._semantic_knowledge_scores("query") == {}


def test_search_keeps_strong_semantic_candidate_without_lexical_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = HermesRepository(tmp_path / "brain.sqlite3")
    with repo._connect() as connection:
        connection.execute(
            "INSERT INTO knowledge_nodes (id,parent_id,content,summary,category,domain,stage,operation,confidence,source,evidence,supersedes,merged_from,contradicts,verified_by,created_at,refined_at,verified_at,deprecated_at,retrieval_count,last_used_at,correction_count,outcome_count,last_outcome_at,kind,trigger_terms,use_when,avoid_when,success_signal,failure_signal) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("cross-language",None,"检验集合应由科学问题预先定义","FDR 的检验集合由科学问题定义","fact","science","verified","draft",1.0,"test","[]",None,"[]","[]","[]","2026-12-04T00:00:00+00:00",None,None,None,0,None,0,0,None,"lesson","","","","",""),
        )
    monkeypatch.setattr(
        repo,
        "_semantic_knowledge_scores",
        lambda query, **kwargs: {"cross-language": 0.61},
    )

    rows = repo.search_knowledge_nodes(
        "How should correction families be defined before multiple testing?",
        limit=5,
    )

    assert [row["id"] for row in rows] == ["cross-language"]
    assert rows[0]["retrieval_mode"] == "hybrid"


def test_embedding_status_uses_selected_space(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAIN_EMBEDDING_TABLE", "entity_embeddings")
    repo = HermesRepository(tmp_path / "brain.sqlite3")
    repo.insert_proposal(_proposal("p1"))
    repo._store_embedding("proposal", "p1", "old", "legacy", vector=[1.0, 0.0], status="ready")
    monkeypatch.setenv("BRAIN_EMBEDDING_TABLE", "entity_embeddings_v2")

    status = repo.embedding_status()

    assert status["ready"] == 0
    assert status["pending"] == 1


def test_delete_removes_vectors_from_all_embedding_spaces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = HermesRepository(tmp_path / "brain.sqlite3")
    with repo._connect() as connection:
        connection.execute(
            "INSERT INTO knowledge_nodes (id,parent_id,content,summary,category,domain,stage,operation,confidence,source,evidence,supersedes,merged_from,contradicts,verified_by,created_at,refined_at,verified_at,deprecated_at,retrieval_count,last_used_at,correction_count,outcome_count,last_outcome_at,kind,trigger_terms,use_when,avoid_when,success_signal,failure_signal) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("k1",None,"content","summary","fact","general","verified","draft",1.0,"test","[]",None,"[]","[]","[]","2026-12-04T00:00:00+00:00",None,None,None,0,None,0,0,None,"lesson","","","","",""),
        )
    repo._store_embedding("knowledge", "k1", "hash-old", "legacy", vector=[1.0, 0.0], status="ready")
    monkeypatch.setenv("BRAIN_EMBEDDING_TABLE", "entity_embeddings_v2")
    repo._store_embedding("knowledge", "k1", "hash-new", "new", vector=[1.0, 0.0, 0.0], status="ready")

    assert repo.delete_knowledge_node("k1") is True

    with repo._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM entity_embeddings WHERE entity_id='k1'").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM entity_embeddings_v2 WHERE entity_id='k1'").fetchone()[0] == 0
