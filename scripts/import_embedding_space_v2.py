#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

EXPECTED_MODEL = "BAAI/bge-m3"
EXPECTED_DIMENSION = 1024


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Import a validated Brain v2 embedding space from a shadow database.")
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--target", required=True, type=Path)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    source = args.source.resolve()
    target = args.target.resolve()
    if source == target:
        raise SystemExit("source and target databases must differ")
    if not source.is_file() or not target.is_file():
        raise SystemExit("source and target databases must already exist")

    with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as connection:
        source_check = connection.execute("PRAGMA quick_check").fetchone()[0]
        source_rows = connection.execute(
            "SELECT status,model,dimension,COUNT(*) FROM entity_embeddings_v2 GROUP BY status,model,dimension"
        ).fetchall()
        invalid_blobs = connection.execute(
            "SELECT COUNT(*) FROM entity_embeddings_v2 WHERE vector IS NULL OR length(vector) != dimension * 4"
        ).fetchone()[0]
        source_count = connection.execute("SELECT COUNT(*) FROM entity_embeddings_v2").fetchone()[0]
        source_entities = connection.execute(
            "SELECT (SELECT COUNT(*) FROM proposals) + (SELECT COUNT(*) FROM knowledge_nodes)"
        ).fetchone()[0]
        source_legacy = connection.execute("SELECT COUNT(*) FROM entity_embeddings").fetchone()[0]
    expected_rows = [("ready", EXPECTED_MODEL, EXPECTED_DIMENSION, source_count)]
    if (
        source_check != "ok"
        or source_count <= 0
        or source_count != source_entities
        or source_rows != expected_rows
        or invalid_blobs != 0
    ):
        raise SystemExit(
            "invalid source embedding space: "
            f"check={source_check!r} vectors={source_count}/{source_entities} "
            f"rows={source_rows!r} invalid_blobs={invalid_blobs}"
        )

    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("ATTACH DATABASE ? AS shadow", (str(source),))
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS entity_embeddings_v2 (
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    text_hash TEXT NOT NULL,
                    model TEXT NOT NULL,
                    dimension INTEGER NOT NULL DEFAULT 0,
                    vector BLOB,
                    status TEXT NOT NULL DEFAULT 'pending',
                    error TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (entity_type, entity_id)
                )"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_embeddings_v2_status ON entity_embeddings_v2(entity_type,status)"
            )
            legacy_before = connection.execute("SELECT COUNT(*) FROM entity_embeddings").fetchone()[0]
            connection.execute(
                """INSERT INTO entity_embeddings_v2
                   (entity_type,entity_id,text_hash,model,dimension,vector,status,error,updated_at)
                   SELECT entity_type,entity_id,text_hash,model,dimension,vector,status,error,updated_at
                   FROM shadow.entity_embeddings_v2
                   WHERE status='ready' AND model=? AND dimension=?
                   ON CONFLICT(entity_type,entity_id) DO UPDATE SET
                     text_hash=excluded.text_hash,
                     model=excluded.model,
                     dimension=excluded.dimension,
                     vector=excluded.vector,
                     status=excluded.status,
                     error=excluded.error,
                     updated_at=excluded.updated_at""",
                (EXPECTED_MODEL, EXPECTED_DIMENSION),
            )
            imported = connection.execute("SELECT COUNT(*) FROM entity_embeddings_v2").fetchone()[0]
            legacy_after = connection.execute("SELECT COUNT(*) FROM entity_embeddings").fetchone()[0]
            if imported != source_count or legacy_after != legacy_before:
                raise RuntimeError(
                    f"post-import invariant failed: imported={imported}/{source_count} legacy={legacy_before}->{legacy_after}"
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.execute("DETACH DATABASE shadow")
        target_check = connection.execute("PRAGMA quick_check").fetchone()[0]
    if target_check != "ok":
        raise SystemExit(f"target quick_check failed: {target_check}")

    print(json.dumps({
        "source_count": source_count,
        "source_legacy": source_legacy,
        "target_v2": imported,
        "target_legacy": legacy_after,
        "quick_check": target_check,
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
