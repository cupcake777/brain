from __future__ import annotations

import sqlite3
import subprocess
import sys
from array import array
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "import_embedding_space_v2.py"
MODEL = "BAAI/bge-m3"


def _make_db(path: Path, *, entities: int, vectors: int) -> None:
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE proposals (proposal_id TEXT PRIMARY KEY);
            CREATE TABLE knowledge_nodes (id TEXT PRIMARY KEY);
            CREATE TABLE entity_embeddings (
                entity_type TEXT NOT NULL, entity_id TEXT NOT NULL,
                text_hash TEXT NOT NULL, model TEXT NOT NULL,
                dimension INTEGER NOT NULL, vector BLOB,
                status TEXT NOT NULL, error TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY(entity_type,entity_id)
            );
            CREATE TABLE entity_embeddings_v2 (
                entity_type TEXT NOT NULL, entity_id TEXT NOT NULL,
                text_hash TEXT NOT NULL, model TEXT NOT NULL,
                dimension INTEGER NOT NULL, vector BLOB,
                status TEXT NOT NULL, error TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY(entity_type,entity_id)
            );
            """
        )
        for index in range(entities):
            connection.execute("INSERT INTO proposals VALUES (?)", (f"p{index}",))
            connection.execute(
                "INSERT INTO entity_embeddings VALUES (?,?,?,?,?,?,?,?,?)",
                ("proposal", f"p{index}", "old", "legacy", 512, b"old", "ready", "", "now"),
            )
        for index in range(vectors):
            connection.execute(
                "INSERT INTO entity_embeddings_v2 VALUES (?,?,?,?,?,?,?,?,?)",
                ("proposal", f"p{index}", "new", MODEL, 1024, array("f", [0.0] * 1024).tobytes(), "ready", "", "now"),
            )


def _run(source: Path, target: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--source", str(source), "--target", str(target)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_import_rejects_incomplete_shadow_without_touching_target(tmp_path: Path) -> None:
    source = tmp_path / "source.sqlite3"
    target = tmp_path / "target.sqlite3"
    _make_db(source, entities=2, vectors=1)
    _make_db(target, entities=2, vectors=0)

    result = _run(source, target)

    assert result.returncode != 0
    assert "vectors=1/2" in result.stderr
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT COUNT(*) FROM entity_embeddings").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM entity_embeddings_v2").fetchone()[0] == 0


def test_import_rejects_vector_blob_with_false_dimension(tmp_path: Path) -> None:
    source = tmp_path / "source.sqlite3"
    target = tmp_path / "target.sqlite3"
    _make_db(source, entities=1, vectors=1)
    _make_db(target, entities=1, vectors=0)
    with sqlite3.connect(source) as connection:
        connection.execute("UPDATE entity_embeddings_v2 SET vector=?", (b"not-1024-floats",))

    result = _run(source, target)

    assert result.returncode != 0
    assert "invalid_blobs=1" in result.stderr
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT COUNT(*) FROM entity_embeddings_v2").fetchone()[0] == 0


def test_import_full_shadow_preserves_legacy_space(tmp_path: Path) -> None:
    source = tmp_path / "source.sqlite3"
    target = tmp_path / "target.sqlite3"
    _make_db(source, entities=2, vectors=2)
    _make_db(target, entities=2, vectors=0)

    result = _run(source, target)

    assert result.returncode == 0, result.stderr
    with sqlite3.connect(target) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT COUNT(*) FROM entity_embeddings").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM entity_embeddings_v2").fetchone()[0] == 2
        assert connection.execute(
            "SELECT DISTINCT model,dimension,status FROM entity_embeddings_v2"
        ).fetchall() == [(MODEL, 1024, "ready")]
