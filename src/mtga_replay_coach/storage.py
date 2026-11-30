from __future__ import annotations

import json
import sqlite3
import hashlib
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mtga_replay_coach.log_parser import parse_arena_timestamp
from mtga_replay_coach.paths import DEFAULT_STORAGE_PATH
from mtga_replay_coach.versioning import (
    PARSER_CONTRACT_VERSION,
    compare_game_evidence,
    evidence_metrics,
    evidence_quality_score,
)


JSON_COMPRESSION_LEVEL = 6
STORED_JSON_MARKER = "{}"
SCHEMA_VERSION = 6


@dataclass(frozen=True)
class StoredGame:
    import_id: str
    game_index: int
    match_id: str
    detail: dict[str, Any]
    created_at: str | None = None
    parser_contract_version: str | None = None
    catalog_fingerprint: str | None = None
    evidence_quality_score: int | None = None


class ReviewStore:
    def __init__(self, path: str | Path = DEFAULT_STORAGE_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def save_import(
        self,
        import_id: str,
        import_payload: dict[str, Any],
        game_details: list[dict[str, Any]],
    ) -> None:
        now = _utc_now()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO imports(
                    import_id,
                    created_at,
                    source_path,
                    entries,
                    json_entries,
                    detailed_logs,
                    card_records,
                    game_count,
                    payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    import_id,
                    now,
                    import_payload.get("path"),
                    import_payload.get("entries"),
                    import_payload.get("json_entries"),
                    import_payload.get("detailed_logs"),
                    import_payload.get("card_records"),
                    len(game_details),
                    _dumps(import_payload),
                ),
            )
            connection.execute(
                "DELETE FROM games WHERE import_id = ?",
                (import_id,),
            )
            for detail in game_details:
                game = detail["game"]
                detail_json, detail_zlib, detail_sha256, detail_bytes = _json_storage_values(detail)
                metadata = _game_detail_metadata(detail)
                connection.execute(
                    """
                    INSERT INTO games(
                        import_id,
                        game_index,
                        match_id,
                        result,
                        queue,
                        max_turn,
                        ranked_bo1_standard,
                        detail_json,
                        detail_zlib,
                        detail_sha256,
                        detail_uncompressed_bytes,
                        parser_contract_version,
                        catalog_fingerprint,
                        source_archive_sha256s_json,
                        evidence_quality_score,
                        reprocessed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        import_id,
                        game["index"],
                        game["match_id"],
                        game["result"],
                        game.get("queue"),
                        game.get("max_turn"),
                        1 if game.get("ranked_bo1_standard_candidate") else 0,
                        detail_json,
                        detail_zlib,
                        detail_sha256,
                        detail_bytes,
                        metadata["parser_contract_version"],
                        metadata["catalog_fingerprint"],
                        _dumps(metadata["source_archive_sha256s"]),
                        metadata["evidence_quality_score"],
                        None,
                    ),
                )
                _replace_game_transport_cache(
                    connection,
                    import_id,
                    int(game["index"]),
                    detail,
                    detail_sha256,
                )
            _prune_game_ai_reports(connection)
            _clear_removal_analytics_tables(connection)

    def update_import_payload(self, import_id: str, import_payload: dict[str, Any]) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                UPDATE imports
                SET
                    source_path = ?,
                    entries = ?,
                    json_entries = ?,
                    detailed_logs = ?,
                    card_records = ?,
                    game_count = ?,
                    payload_json = ?
                WHERE import_id = ?
                """,
                (
                    import_payload.get("path"),
                    import_payload.get("entries"),
                    import_payload.get("json_entries"),
                    import_payload.get("detailed_logs"),
                    import_payload.get("card_records"),
                    len(import_payload.get("games") or []),
                    _dumps(import_payload),
                    import_id,
                ),
            )

    def save_raw_log_archive(self, archive: dict[str, Any]) -> dict[str, Any]:
        with self._connection() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO raw_log_archives(
                    archive_id,
                    source_path,
                    captured_at,
                    file_size,
                    modified_time_ns,
                    sha256,
                    content_path,
                    compression,
                    uncompressed_size,
                    capture_version,
                    source_size_at_open,
                    source_size_after_capture,
                    source_modified_time_ns_at_open,
                    source_modified_time_ns_after_capture,
                    capture_consistent,
                    session_label,
                    ingested_import_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    archive["archive_id"],
                    archive["source_path"],
                    archive["captured_at"],
                    archive["file_size"],
                    archive["modified_time_ns"],
                    archive["sha256"],
                    archive["content_path"],
                    archive.get("compression"),
                    archive.get("uncompressed_size", archive.get("file_size")),
                    archive.get("capture_version"),
                    archive.get("source_size_at_open"),
                    archive.get("source_size_after_capture"),
                    archive.get("source_modified_time_ns_at_open"),
                    archive.get("source_modified_time_ns_after_capture"),
                    1 if archive.get("capture_consistent") else 0,
                    archive.get("session_label"),
                    archive.get("ingested_import_id"),
                ),
            )
        return archive

    def get_raw_log_archive_by_sha(self, sha256: str) -> dict[str, Any] | None:
        if not sha256:
            return None
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM raw_log_archives
                WHERE sha256 = ?
                ORDER BY captured_at DESC, archive_id DESC
                LIMIT 1
                """,
                (sha256,),
            ).fetchone()
        return dict(row) if row else None

    def list_raw_log_archives(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM raw_log_archives
                ORDER BY captured_at DESC, archive_id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def raw_log_archive_summary(self) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT
                    COUNT(*) AS archive_count,
                    COALESCE(SUM(file_size), 0) AS total_bytes,
                    MAX(captured_at) AS latest_captured_at
                FROM raw_log_archives
                """
            ).fetchone()
        summary = dict(row) if row else {}
        return {
            "archive_count": int(summary.get("archive_count") or 0),
            "total_bytes": int(summary.get("total_bytes") or 0),
            "latest_captured_at": summary.get("latest_captured_at"),
        }

    def get_raw_log_archive(self, archive_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM raw_log_archives
                WHERE archive_id = ?
                """,
                (archive_id,),
            ).fetchone()
        return dict(row) if row else None

    def delete_raw_log_archives(self, archive_ids: list[str]) -> list[dict[str, Any]]:
        ids = [archive_id for archive_id in archive_ids if archive_id]
        if not ids:
            return []
        placeholders = ", ".join("?" for _ in ids)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT *
                FROM raw_log_archives
                WHERE archive_id IN ({placeholders})
                """,
                ids,
            ).fetchall()
            connection.execute(
                f"DELETE FROM raw_log_archives WHERE archive_id IN ({placeholders})",
                ids,
            )
        return [dict(row) for row in rows]

    def raw_log_content_reference_counts(self, content_paths: list[str]) -> dict[str, int]:
        paths = sorted({path for path in content_paths if path})
        if not paths:
            return {}
        placeholders = ", ".join("?" for _ in paths)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT content_path, COUNT(*) AS count
                FROM raw_log_archives
                WHERE content_path IN ({placeholders})
                GROUP BY content_path
                """,
                paths,
            ).fetchall()
        return {str(row["content_path"]): int(row["count"] or 0) for row in rows}

    def prune_raw_log_archives(self, keep_latest: int = 25) -> list[dict[str, Any]]:
        keep = max(0, int(keep_latest))
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT archive_id
                FROM raw_log_archives
                ORDER BY captured_at DESC, archive_id DESC
                LIMIT -1 OFFSET ?
                """,
                (keep,),
            ).fetchall()
        return self.delete_raw_log_archives([str(row["archive_id"]) for row in rows])

    def link_raw_log_archives(self, archive_ids: list[str], import_id: str) -> None:
        if not archive_ids:
            return
        with self._connection() as connection:
            connection.executemany(
                """
                UPDATE raw_log_archives
                SET ingested_import_id = ?
                WHERE archive_id = ?
                """,
                [(import_id, archive_id) for archive_id in archive_ids],
            )

    def list_raw_log_archives_for_import(self, import_id: str) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM raw_log_archives
                WHERE ingested_import_id = ?
                ORDER BY captured_at, archive_id
                """,
                (import_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_llm_export(self, export: dict[str, Any]) -> dict[str, Any]:
        with self._connection() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO llm_exports(
                    export_id,
                    import_id,
                    game_index,
                    match_id,
                    created_at,
                    format,
                    redacted,
                    token_estimate,
                    content_id,
                    sha256,
                    file_path,
                    file_size,
                    filename
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    export["export_id"],
                    export["import_id"],
                    export["game_index"],
                    export["match_id"],
                    export["created_at"],
                    export["format"],
                    1 if export.get("redacted", True) else 0,
                    export.get("token_estimate"),
                    export.get("content_id"),
                    export.get("sha256"),
                    export["file_path"],
                    export["file_size"],
                    export["filename"],
                ),
            )
        return export

    def list_llm_exports(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM llm_exports
                ORDER BY created_at DESC, export_id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [_llm_export_row(row) for row in rows]

    def llm_export_summary(self) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT
                    COUNT(*) AS export_count,
                    COALESCE(SUM(file_size), 0) AS total_bytes,
                    MAX(created_at) AS latest_created_at
                FROM llm_exports
                """
            ).fetchone()
        summary = dict(row) if row else {}
        return {
            "export_count": int(summary.get("export_count") or 0),
            "total_bytes": int(summary.get("total_bytes") or 0),
            "latest_created_at": summary.get("latest_created_at"),
        }

    def get_llm_export(self, export_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM llm_exports
                WHERE export_id = ?
                """,
                (export_id,),
            ).fetchone()
        return _llm_export_row(row) if row else None

    def get_llm_export_by_content_id(self, content_id: str) -> dict[str, Any] | None:
        if not content_id:
            return None
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM llm_exports
                WHERE content_id = ?
                ORDER BY created_at DESC, export_id DESC
                LIMIT 1
                """,
                (content_id,),
            ).fetchone()
        return _llm_export_row(row) if row else None

    def delete_llm_exports(self, export_ids: list[str]) -> list[dict[str, Any]]:
        ids = [export_id for export_id in export_ids if export_id]
        if not ids:
            return []
        placeholders = ", ".join("?" for _ in ids)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT *
                FROM llm_exports
                WHERE export_id IN ({placeholders})
                """,
                ids,
            ).fetchall()
            connection.execute(
                f"DELETE FROM llm_exports WHERE export_id IN ({placeholders})",
                ids,
            )
        return [_llm_export_row(row) for row in rows]

    def prune_llm_exports(self, keep_latest: int = 25) -> list[dict[str, Any]]:
        keep = max(0, int(keep_latest))
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT export_id
                FROM llm_exports
                ORDER BY created_at DESC, export_id DESC
                LIMIT -1 OFFSET ?
                """,
                (keep,),
            ).fetchall()
        return self.delete_llm_exports([str(row["export_id"]) for row in rows])

    def save_external_replay_artifact(self, artifact: dict[str, Any]) -> dict[str, Any]:
        with self._connection() as connection:
            existing = None
            source_url = artifact.get("source_url")
            match_id = artifact.get("match_id")
            if source_url and match_id:
                existing = connection.execute(
                    """
                    SELECT
                        artifact_id,
                        import_id,
                        game_index,
                        match_id,
                        source_type,
                        source_url,
                        captured_at,
                        raw_text,
                        file_path,
                        parsed_payload_json,
                        parsed_payload_zlib,
                        parsed_payload_sha256,
                        parsed_payload_uncompressed_bytes,
                        confidence,
                        privacy_notes
                    FROM external_replay_artifacts
                    WHERE source_url = ? AND match_id = ?
                    ORDER BY captured_at DESC, artifact_id DESC
                    LIMIT 1
                    """,
                    (source_url, match_id),
                ).fetchone()
            if existing is not None:
                _clear_removal_analytics_tables(connection)
                return _external_artifact_row(existing)
            payload_json, payload_zlib, payload_sha256, payload_bytes = _json_storage_values(
                artifact.get("parsed_payload") or {}
            )
            connection.execute(
                """
                INSERT OR REPLACE INTO external_replay_artifacts(
                    artifact_id,
                    import_id,
                    game_index,
                    match_id,
                    source_type,
                    source_url,
                    captured_at,
                    raw_text,
                    file_path,
                    parsed_payload_json,
                    parsed_payload_zlib,
                    parsed_payload_sha256,
                    parsed_payload_uncompressed_bytes,
                    confidence,
                    privacy_notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact["artifact_id"],
                    artifact["import_id"],
                    artifact.get("game_index"),
                    artifact.get("match_id"),
                    artifact["source_type"],
                    artifact.get("source_url"),
                    artifact["captured_at"],
                    artifact.get("raw_text"),
                    artifact.get("file_path"),
                    payload_json,
                    payload_zlib,
                    payload_sha256,
                    payload_bytes,
                    artifact.get("confidence"),
                    artifact.get("privacy_notes"),
                ),
            )
            _clear_removal_analytics_tables(connection)
        return artifact

    def list_external_replay_artifacts(
        self,
        import_id: str,
        game_index: int | None = None,
    ) -> list[dict[str, Any]]:
        match_id = None
        if game_index is not None:
            with self._connection() as connection:
                row = connection.execute(
                    """
                    SELECT match_id
                    FROM games
                    WHERE import_id = ? AND game_index = ?
                    """,
                    (import_id, game_index),
                ).fetchone()
            match_id = row["match_id"] if row else None

        where = "WHERE import_id = ?"
        params: list[Any] = [import_id]
        if game_index is not None:
            where = "WHERE (import_id = ? AND (game_index = ? OR game_index IS NULL))"
            params = [import_id, game_index]
            if match_id:
                where += " OR match_id = ?"
                params.append(match_id)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT
                    artifact_id,
                    import_id,
                    game_index,
                    match_id,
                    source_type,
                    source_url,
                    captured_at,
                    raw_text,
                    file_path,
                    parsed_payload_json,
                    parsed_payload_zlib,
                    parsed_payload_sha256,
                    parsed_payload_uncompressed_bytes,
                    confidence,
                    privacy_notes
                FROM external_replay_artifacts
                {where}
                ORDER BY captured_at DESC, artifact_id DESC
                """,
                params,
            ).fetchall()
        artifacts = []
        seen: set[tuple[str, str]] = set()
        for row in rows:
            artifact = _external_artifact_row(row)
            key = (
                str(artifact.get("source_url") or artifact.get("artifact_id") or ""),
                str(artifact.get("match_id") or ""),
            )
            if key in seen:
                continue
            seen.add(key)
            artifacts.append(artifact)
        return artifacts

    def list_external_replay_artifact_summaries(
        self,
        import_id: str,
        game_index: int | None = None,
    ) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        for artifact in self.list_external_replay_artifacts(import_id, game_index):
            parsed = artifact.get("parsed_payload") if isinstance(artifact.get("parsed_payload"), dict) else {}
            summaries.append(
                {
                    key: artifact.get(key)
                    for key in (
                        "artifact_id",
                        "import_id",
                        "game_index",
                        "match_id",
                        "source_type",
                        "source_url",
                        "captured_at",
                        "confidence",
                        "privacy_notes",
                    )
                }
                | {
                    "parsed_payload": {
                        "summary": parsed.get("summary") if isinstance(parsed.get("summary"), dict) else {},
                        "corroboration": (
                            parsed.get("corroboration")
                            if isinstance(parsed.get("corroboration"), dict)
                            else {}
                        ),
                    }
                }
            )
        return summaries

    def save_meta_snapshot(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        with self._connection() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO meta_snapshots(
                    snapshot_id,
                    format,
                    source_name,
                    source_url,
                    captured_at,
                    summary_json,
                    decklists_json,
                    expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot["snapshot_id"],
                    snapshot["format"],
                    snapshot["source_name"],
                    snapshot.get("source_url"),
                    snapshot["captured_at"],
                    _dumps(snapshot.get("summary") or {}),
                    _dumps(snapshot.get("decklists") or []),
                    snapshot.get("expires_at"),
                ),
            )
            _clear_removal_analytics_tables(connection)
        return snapshot

    def latest_meta_snapshot(self, format_name: str = "standard_bo1") -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT
                    snapshot_id,
                    format,
                    source_name,
                    source_url,
                    captured_at,
                    summary_json,
                    decklists_json,
                    expires_at
                FROM meta_snapshots
                WHERE format = ?
                ORDER BY captured_at DESC, snapshot_id DESC
                LIMIT 1
                """,
                (format_name,),
            ).fetchone()
        if row is None:
            return None
        snapshot = dict(row)
        summary = _loads(snapshot.pop("summary_json") or "{}")
        decklists = _loads(snapshot.pop("decklists_json") or "[]")
        snapshot["summary"] = summary if isinstance(summary, dict) else {}
        snapshot["decklists"] = decklists if isinstance(decklists, list) else []
        return snapshot

    def list_meta_snapshots(self, format_name: str = "standard_bo1", limit: int = 6) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT
                    snapshot_id,
                    format,
                    source_name,
                    source_url,
                    captured_at,
                    summary_json,
                    decklists_json,
                    expires_at
                FROM meta_snapshots
                WHERE format = ?
                ORDER BY captured_at DESC, snapshot_id DESC
                LIMIT ?
                """,
                (format_name, max(1, min(int(limit), 25))),
            ).fetchall()
        snapshots: list[dict[str, Any]] = []
        for row in rows:
            snapshot = dict(row)
            summary = _loads(snapshot.pop("summary_json") or "{}")
            decklists = _loads(snapshot.pop("decklists_json") or "[]")
            snapshot["summary"] = summary if isinstance(summary, dict) else {}
            snapshot["decklists"] = decklists if isinstance(decklists, list) else []
            snapshots.append(snapshot)
        return snapshots

    def list_imports(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT
                    imports.import_id,
                    imports.created_at,
                    imports.source_path,
                    imports.entries,
                    imports.json_entries,
                    imports.detailed_logs,
                    imports.card_records,
                    imports.game_count,
                    (
                        SELECT COUNT(DISTINCT external_replay_artifacts.artifact_id)
                        FROM external_replay_artifacts
                        WHERE external_replay_artifacts.import_id = imports.import_id
                        OR external_replay_artifacts.match_id IN (
                            SELECT games.match_id
                            FROM games
                            WHERE games.import_id = imports.import_id
                        )
                    ) AS external_artifact_count,
                    (
                        SELECT COUNT(*)
                        FROM llm_exports
                        WHERE llm_exports.import_id = imports.import_id
                    ) AS llm_export_count
                FROM imports
                ORDER BY imports.created_at DESC, imports.import_id DESC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def get_import_payload(self, import_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT payload_json FROM imports WHERE import_id = ?",
                (import_id,),
            ).fetchone()
        if row is None:
            return None
        payload = _loads(row["payload_json"])
        if isinstance(payload, dict):
            return payload
        return None

    def best_existing_games_for_match_ids(self, match_ids: list[str]) -> dict[str, dict[str, Any]]:
        ids = sorted({match_id for match_id in match_ids if match_id})
        if not ids:
            return {}
        placeholders = ", ".join("?" for _ in ids)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT
                    games.import_id,
                    games.game_index,
                    games.match_id,
                    games.result,
                    games.queue,
                    games.max_turn,
                    games.ranked_bo1_standard,
                    games.parser_contract_version,
                    games.catalog_fingerprint,
                    games.evidence_quality_score,
                    imports.created_at,
                    (
                        SELECT COUNT(*)
                        FROM external_replay_artifacts
                        WHERE external_replay_artifacts.match_id = games.match_id
                    ) AS external_artifact_count,
                    COALESCE(games.detail_uncompressed_bytes, LENGTH(games.detail_json), 0) AS detail_bytes
                FROM games
                JOIN imports ON imports.import_id = games.import_id
                WHERE games.match_id IN ({placeholders})
                ORDER BY
                    games.match_id,
                    CASE WHEN games.parser_contract_version = ? THEN 1 ELSE 0 END DESC,
                    external_artifact_count DESC,
                    COALESCE(games.evidence_quality_score, 0) DESC,
                    detail_bytes DESC,
                    imports.created_at DESC,
                    games.import_id DESC,
                    games.game_index DESC
                """,
                [*ids, PARSER_CONTRACT_VERSION],
            ).fetchall()
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            item = dict(row)
            match_id = str(item.get("match_id") or "")
            if match_id and match_id not in result:
                result[match_id] = item
        return result

    def list_game_library(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        query: str = "",
        result: str = "",
    ) -> dict[str, Any]:
        cap = max(1, min(int(limit), 250))
        skip = max(0, int(offset))
        clauses: list[str] = []
        params: list[Any] = []
        query_text = str(query or "").strip()
        result_text = str(result or "").strip().casefold()
        if query_text:
            clauses.append(
                "(match_id LIKE ? OR queue LIKE ? OR source_path LIKE ? OR played_at LIKE ?)"
            )
            pattern = f"%{query_text}%"
            params.extend([pattern] * 4)
        if result_text in {"won", "lost", "draw", "unknown"}:
            clauses.append("LOWER(result) = ?")
            params.append(result_text)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        sql = f"""
            WITH candidates AS (
                SELECT
                    games.import_id,
                    games.game_index,
                    games.match_id,
                    games.result,
                    games.queue,
                    games.max_turn,
                    games.ranked_bo1_standard,
                    games.detail_sha256,
                    games.detail_uncompressed_bytes,
                    games.parser_contract_version,
                    games.catalog_fingerprint,
                    games.source_archive_sha256s_json,
                    games.evidence_quality_score,
                    games.reprocessed_at,
                    imports.created_at,
                    imports.source_path,
                    COALESCE(
                        arena_match_time(json_extract(imports.payload_json, '$.games[' || games.game_index || '].last_timestamp')),
                        arena_match_time(json_extract(imports.payload_json, '$.games[' || games.game_index || '].first_timestamp'))
                    ) AS played_at,
                    (
                        SELECT COUNT(*)
                        FROM external_replay_artifacts
                        WHERE external_replay_artifacts.match_id = games.match_id
                    ) AS external_artifact_count,
                    (
                        SELECT COUNT(*)
                        FROM llm_exports
                        WHERE llm_exports.import_id = games.import_id
                          AND llm_exports.game_index = games.game_index
                    ) AS export_count,
                    (
                        SELECT COUNT(*)
                        FROM game_detail_versions
                        WHERE game_detail_versions.import_id = games.import_id
                          AND game_detail_versions.game_index = games.game_index
                    ) AS archived_version_count
                FROM games
                JOIN imports ON imports.import_id = games.import_id
            ),
            ranked AS (
                SELECT
                    *,
                    ROW_NUMBER() OVER (
                        PARTITION BY CASE
                            WHEN TRIM(COALESCE(match_id, '')) != '' AND match_id NOT GLOB 'unknown-[0-9]*' THEN match_id
                            ELSE import_id || ':' || game_index
                        END
                        ORDER BY
                            CASE WHEN parser_contract_version = ? THEN 1 ELSE 0 END DESC,
                            COALESCE(evidence_quality_score, 0) DESC,
                            external_artifact_count DESC,
                            COALESCE(detail_uncompressed_bytes, 0) DESC,
                            created_at DESC,
                            import_id DESC,
                            game_index DESC
                    ) AS canonical_rank
                FROM candidates
                {where}
            )
            SELECT *, COUNT(*) OVER () AS total_count
            FROM ranked
            WHERE canonical_rank = 1
            ORDER BY julianday(played_at) DESC, created_at DESC, import_id DESC, game_index DESC
            LIMIT ? OFFSET ?
        """
        with self._connection() as connection:
            connection.create_function("arena_match_time", 1, _library_match_time, deterministic=True)
            rows = connection.execute(
                sql,
                [PARSER_CONTRACT_VERSION, *params, cap, skip],
            ).fetchall()
            count_probe = None
            if not rows and skip:
                count_probe = connection.execute(
                    sql,
                    [PARSER_CONTRACT_VERSION, *params, 1, 0],
                ).fetchone()
        games = []
        total = int(count_probe["total_count"] or 0) if count_probe is not None else 0
        for row in rows:
            item = dict(row)
            total = int(item.pop("total_count") or 0)
            item.pop("canonical_rank", None)
            archive_hashes = _loads(item.pop("source_archive_sha256s_json") or "[]")
            item["source_archive_sha256s"] = archive_hashes if isinstance(archive_hashes, list) else []
            item["current_parser_contract_version"] = PARSER_CONTRACT_VERSION
            item["parser_current"] = item.get("parser_contract_version") == PARSER_CONTRACT_VERSION
            item["version_count"] = 1 + int(item.pop("archived_version_count") or 0)
            games.append(item)
        return {
            "schema": "replaycoach.game-library.v1",
            "games": games,
            "total": total,
            "limit": cap,
            "offset": skip,
            "has_more": skip + len(games) < total,
            "current_parser_contract_version": PARSER_CONTRACT_VERSION,
        }

    def list_game_versions(self, import_id: str, game_index: int) -> list[dict[str, Any]]:
        with self._connection() as connection:
            current = connection.execute(
                """
                SELECT
                    import_id, game_index, match_id, detail_sha256,
                    detail_uncompressed_bytes, parser_contract_version,
                    catalog_fingerprint, source_archive_sha256s_json,
                    evidence_quality_score, reprocessed_at
                FROM games
                WHERE import_id = ? AND game_index = ?
                """,
                (import_id, int(game_index)),
            ).fetchone()
            archived = connection.execute(
                """
                SELECT
                    version_id, import_id, game_index, match_id, stored_at,
                    disposition, reason, parser_contract_version,
                    catalog_fingerprint, source_archive_sha256s_json,
                    evidence_quality_score, evidence_metrics_json,
                    detail_sha256, detail_uncompressed_bytes, comparison_json
                FROM game_detail_versions
                WHERE import_id = ? AND game_index = ?
                ORDER BY stored_at DESC, version_id DESC
                """,
                (import_id, int(game_index)),
            ).fetchall()
        versions: list[dict[str, Any]] = []
        if current is not None:
            item = dict(current)
            item.update({"version_id": "current", "active": True, "disposition": "canonical"})
            versions.append(_game_version_public_row(item))
        versions.extend(_game_version_public_row(dict(row)) for row in archived)
        return versions

    def promote_game_detail_if_richer(
        self,
        import_id: str,
        game_index: int,
        candidate_detail: dict[str, Any],
        *,
        reason: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT games.*, imports.payload_json
                FROM games
                JOIN imports ON imports.import_id = games.import_id
                WHERE games.import_id = ? AND games.game_index = ?
                """,
                (import_id, int(game_index)),
            ).fetchone()
            if row is None:
                return {"status": "not_found", "promoted": False}
            current_detail = _loads_stored_json(row, "detail_json", "detail_zlib", "detail_sha256")
            if not isinstance(current_detail, dict):
                raise ValueError("Stored game detail is invalid.")
            candidate_values = _json_storage_values(candidate_detail)
            candidate_metadata = _game_detail_metadata(candidate_detail)
            current_parser = str(
                row["parser_contract_version"]
                or (current_detail.get("provenance") or {}).get("parser_contract_version")
                or ""
            )
            comparison = compare_game_evidence(
                current_detail,
                candidate_detail,
                current_parser_version=current_parser,
                candidate_parser_version=candidate_metadata["parser_contract_version"],
            )
            if candidate_values[2] == row["detail_sha256"]:
                return {
                    "status": "unchanged",
                    "promoted": False,
                    "comparison": comparison,
                    "detail_sha256": candidate_values[2],
                }
            status = "would_promote" if comparison["promote"] else "would_retain_current"
            if dry_run:
                return {"status": status, "promoted": False, "comparison": comparison}

            if comparison["promote"]:
                _store_game_detail_version(
                    connection,
                    row,
                    current_detail,
                    disposition="retired_canonical",
                    reason=reason,
                    comparison=comparison,
                    stored_at=now,
                )
                game = candidate_detail.get("game") or {}
                connection.execute(
                    """
                    UPDATE games
                    SET
                        match_id = ?, result = ?, queue = ?, max_turn = ?,
                        ranked_bo1_standard = ?, detail_json = ?, detail_zlib = ?,
                        detail_sha256 = ?, detail_uncompressed_bytes = ?,
                        parser_contract_version = ?, catalog_fingerprint = ?,
                        source_archive_sha256s_json = ?, evidence_quality_score = ?,
                        reprocessed_at = ?
                    WHERE import_id = ? AND game_index = ?
                    """,
                    (
                        game.get("match_id") or row["match_id"],
                        game.get("result") or row["result"],
                        game.get("queue"),
                        game.get("max_turn") or 0,
                        1 if game.get("ranked_bo1_standard_candidate") else 0,
                        candidate_values[0], candidate_values[1], candidate_values[2], candidate_values[3],
                        candidate_metadata["parser_contract_version"],
                        candidate_metadata["catalog_fingerprint"],
                        _dumps(candidate_metadata["source_archive_sha256s"]),
                        candidate_metadata["evidence_quality_score"],
                        now,
                        import_id,
                        int(game_index),
                    ),
                )
                _replace_game_transport_cache(
                    connection,
                    import_id,
                    int(game_index),
                    candidate_detail,
                    candidate_values[2],
                )
                _sync_import_game_summary(connection, row["payload_json"], import_id, int(game_index), game)
                _clear_removal_analytics_tables(connection)
                status = "promoted"
            else:
                candidate_row = {
                    "import_id": import_id,
                    "game_index": int(game_index),
                    "match_id": (candidate_detail.get("game") or {}).get("match_id") or row["match_id"],
                    "parser_contract_version": candidate_metadata["parser_contract_version"],
                    "catalog_fingerprint": candidate_metadata["catalog_fingerprint"],
                    "source_archive_sha256s_json": _dumps(candidate_metadata["source_archive_sha256s"]),
                    "evidence_quality_score": candidate_metadata["evidence_quality_score"],
                    "detail_sha256": candidate_values[2],
                    "detail_uncompressed_bytes": candidate_values[3],
                    "detail_zlib": candidate_values[1],
                }
                _store_game_detail_version(
                    connection,
                    candidate_row,
                    candidate_detail,
                    disposition="candidate_rejected",
                    reason=reason,
                    comparison=comparison,
                    stored_at=now,
                )
                status = "retained_current"
        return {
            "status": status,
            "promoted": status == "promoted",
            "comparison": comparison,
            "version_count": len(self.list_game_versions(import_id, int(game_index))),
        }

    def has_external_replay_for_match_id(self, match_id: str) -> bool:
        mid = str(match_id or "").strip()
        if not mid:
            return False
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT 1
                FROM external_replay_artifacts
                WHERE match_id = ?
                LIMIT 1
                """,
                (mid,),
            ).fetchone()
        return row is not None

    def list_games_missing_external_replay_artifacts(
        self,
        *,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Stored games with a match_id and no external replay artifact for that match."""
        cap = max(1, min(int(limit), 2000))
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT
                    games.import_id,
                    games.game_index,
                    games.match_id,
                    games.result,
                    imports.created_at
                FROM games
                JOIN imports ON imports.import_id = games.import_id
                WHERE games.match_id IS NOT NULL
                  AND TRIM(games.match_id) != ''
                  AND NOT EXISTS (
                    SELECT 1
                    FROM external_replay_artifacts
                    WHERE external_replay_artifacts.match_id = games.match_id
                  )
                ORDER BY imports.created_at DESC, games.import_id DESC, games.game_index
                LIMIT ?
                """,
                (cap,),
            ).fetchall()
        return [dict(row) for row in rows]

    def delete_import(self, import_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            import_row = connection.execute(
                """
                SELECT
                    import_id,
                    created_at,
                    source_path,
                    entries,
                    json_entries,
                    detailed_logs,
                    card_records,
                    game_count,
                    payload_json
                FROM imports
                WHERE import_id = ?
                """,
                (import_id,),
            ).fetchone()
            if import_row is None:
                return None
            game_count = int(
                connection.execute(
                    "SELECT COUNT(*) AS count FROM games WHERE import_id = ?",
                    (import_id,),
                ).fetchone()["count"]
            )
            artifact_rows = connection.execute(
                """
                SELECT
                    artifact_id,
                    import_id,
                    game_index,
                    match_id,
                    source_type,
                    source_url,
                    captured_at,
                    raw_text,
                    file_path,
                    parsed_payload_json,
                    parsed_payload_zlib,
                    parsed_payload_sha256,
                    parsed_payload_uncompressed_bytes,
                    confidence,
                    privacy_notes
                FROM external_replay_artifacts
                WHERE import_id = ?
                """,
                (import_id,),
            ).fetchall()
            export_rows = connection.execute(
                """
                SELECT
                    export_id,
                    import_id,
                    game_index,
                    match_id,
                    created_at,
                    format,
                    redacted,
                    token_estimate,
                    file_path,
                    file_size,
                    filename
                FROM llm_exports
                WHERE import_id = ?
                """,
                (import_id,),
            ).fetchall()
            connection.execute("DELETE FROM imports WHERE import_id = ?", (import_id,))
            _prune_game_ai_reports(connection)
            connection.execute("DELETE FROM llm_exports WHERE import_id = ?", (import_id,))
            _clear_removal_analytics_tables(connection)
            connection.execute(
                """
                UPDATE raw_log_archives
                SET ingested_import_id = NULL
                WHERE ingested_import_id = ?
                """,
                (import_id,),
            )

        artifacts = []
        for row in artifact_rows:
            artifacts.append(_external_artifact_row(row))
        deleted_import = dict(import_row)
        payload = _loads(deleted_import.pop("payload_json") or "{}")
        deleted_import["payload"] = payload if isinstance(payload, dict) else {}
        return {
            "import": deleted_import,
            "game_count": game_count,
            "external_replay_artifacts": artifacts,
            "llm_exports": [_llm_export_row(row) for row in export_rows],
        }

    def clear_seasonal_history(self) -> dict[str, Any]:
        with self._connection() as connection:
            import_rows = connection.execute(
                """
                SELECT
                    import_id,
                    created_at,
                    source_path,
                    entries,
                    json_entries,
                    detailed_logs,
                    card_records,
                    game_count,
                    payload_json
                FROM imports
                ORDER BY created_at DESC, import_id DESC
                """
            ).fetchall()
            game_count = int(connection.execute("SELECT COUNT(*) AS count FROM games").fetchone()["count"])
            artifact_rows = connection.execute(
                """
                SELECT
                    artifact_id,
                    import_id,
                    game_index,
                    match_id,
                    source_type,
                    source_url,
                    captured_at,
                    raw_text,
                    file_path,
                    parsed_payload_json,
                    parsed_payload_zlib,
                    parsed_payload_sha256,
                    parsed_payload_uncompressed_bytes,
                    confidence,
                    privacy_notes
                FROM external_replay_artifacts
                """
            ).fetchall()
            export_rows = connection.execute(
                """
                SELECT
                    export_id,
                    import_id,
                    game_index,
                    match_id,
                    created_at,
                    format,
                    redacted,
                    token_estimate,
                    file_path,
                    file_size,
                    filename
                FROM llm_exports
                """
            ).fetchall()
            archive_rows = connection.execute(
                """
                SELECT
                    archive_id,
                    source_path,
                    captured_at,
                    file_size,
                    modified_time_ns,
                    sha256,
                    content_path,
                    compression,
                    uncompressed_size,
                    session_label,
                    ingested_import_id
                FROM raw_log_archives
                """
            ).fetchall()
            connection.execute("DELETE FROM external_replay_artifacts")
            connection.execute("DELETE FROM llm_exports")
            connection.execute("DELETE FROM game_ai_reports")
            connection.execute("DELETE FROM games")
            connection.execute("DELETE FROM imports")
            connection.execute("DELETE FROM raw_log_archives")
            connection.execute("DELETE FROM knowledge_chunks")
            connection.execute("DELETE FROM knowledge_sources")
            _clear_removal_analytics_tables(connection)

        imports = []
        for row in import_rows:
            item = dict(row)
            payload = _loads(item.pop("payload_json") or "{}")
            item["payload"] = payload if isinstance(payload, dict) else {}
            imports.append(item)
        artifacts = []
        for row in artifact_rows:
            artifacts.append(_external_artifact_row(row))
        return {
            "imports": imports,
            "game_count": game_count,
            "external_replay_artifacts": artifacts,
            "llm_exports": [_llm_export_row(row) for row in export_rows],
            "raw_log_archives": [dict(row) for row in archive_rows],
            "counts": {
                "imports": len(imports),
                "games": game_count,
                "external_replay_artifacts": len(artifacts),
                "llm_exports": len(export_rows),
                "raw_log_archives": len(archive_rows),
            },
        }

    def get_game_ai_report(self, match_id: str) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT report_markdown FROM game_ai_reports WHERE match_id = ?", (match_id,)
            ).fetchone()
        return row["report_markdown"] if row else None

    def save_game_ai_report(self, match_id: str, report: str) -> str | None:
        """Keep the first completed report, if the match is still in the library."""
        if not report.strip():
            raise ValueError("Cannot save an empty AI report.")
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO game_ai_reports(match_id, report_markdown, created_at)
                SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM games WHERE match_id = ?)
                ON CONFLICT(match_id) DO NOTHING
                """,
                (match_id, report, _utc_now(), match_id),
            )
            row = connection.execute(
                "SELECT report_markdown FROM game_ai_reports WHERE match_id = ?", (match_id,)
            ).fetchone()
        return row["report_markdown"] if row else None

    def get_game(self, import_id: str, selector: str) -> StoredGame | None:
        with self._connection() as connection:
            if selector.isdigit():
                row = connection.execute(
                    """
                    SELECT
                        import_id,
                        game_index,
                        match_id,
                        detail_json,
                        detail_zlib,
                        detail_sha256,
                        detail_uncompressed_bytes
                    FROM games
                    WHERE import_id = ? AND game_index = ?
                    """,
                    (import_id, int(selector)),
                ).fetchone()
            else:
                row = connection.execute(
                    """
                    SELECT
                        import_id,
                        game_index,
                        match_id,
                        detail_json,
                        detail_zlib,
                        detail_sha256,
                        detail_uncompressed_bytes
                    FROM games
                    WHERE import_id = ? AND match_id = ?
                    """,
                    (import_id, selector),
                ).fetchone()
        if row is None:
            return None
        detail = _loads_stored_json(row, "detail_json", "detail_zlib", "detail_sha256")
        if not isinstance(detail, dict):
            return None
        return StoredGame(
            import_id=row["import_id"],
            game_index=int(row["game_index"]),
            match_id=row["match_id"],
            detail=detail,
        )

    def get_game_review(self, import_id: str, selector: str) -> StoredGame | None:
        """Return the compact Review transport plus the latest full snapshot."""
        with self._connection() as connection:
            if selector.isdigit():
                source_row = connection.execute(
                    """
                    SELECT
                        import_id,
                        game_index,
                        match_id,
                        detail_json,
                        detail_zlib,
                        detail_sha256,
                        detail_uncompressed_bytes
                    FROM games
                    WHERE import_id = ? AND game_index = ?
                    """,
                    (import_id, int(selector)),
                ).fetchone()
            else:
                source_row = connection.execute(
                    """
                    SELECT
                        import_id,
                        game_index,
                        match_id,
                        detail_json,
                        detail_zlib,
                        detail_sha256,
                        detail_uncompressed_bytes
                    FROM games
                    WHERE import_id = ? AND match_id = ?
                    """,
                    (import_id, selector),
                ).fetchone()
            if source_row is None:
                return None
            game_index = int(source_row["game_index"])
            source_sha256 = str(source_row["detail_sha256"] or "")
            cache_row = connection.execute(
                """
                SELECT
                    payload_json,
                    payload_zlib,
                    payload_sha256,
                    source_detail_sha256
                FROM game_review_cache
                WHERE import_id = ? AND game_index = ?
                """,
                (import_id, game_index),
            ).fetchone()
            if cache_row is None or str(cache_row["source_detail_sha256"] or "") != source_sha256:
                detail = _loads_stored_json(
                    source_row,
                    "detail_json",
                    "detail_zlib",
                    "detail_sha256",
                )
                if not isinstance(detail, dict):
                    return None
                _replace_game_transport_cache(
                    connection,
                    import_id,
                    game_index,
                    detail,
                    source_sha256,
                )
                cache_row = connection.execute(
                    """
                    SELECT payload_json, payload_zlib, payload_sha256, source_detail_sha256
                    FROM game_review_cache
                    WHERE import_id = ? AND game_index = ?
                    """,
                    (import_id, game_index),
                ).fetchone()
            snapshot_row = connection.execute(
                """
                SELECT payload_json, payload_zlib, payload_sha256
                FROM game_snapshot_cache
                WHERE import_id = ? AND game_index = ?
                ORDER BY snapshot_index DESC
                LIMIT 1
                """,
                (import_id, game_index),
            ).fetchone()
        review = _loads_stored_json(cache_row, "payload_json", "payload_zlib", "payload_sha256")
        if not isinstance(review, dict):
            return None
        latest = (
            _loads_stored_json(snapshot_row, "payload_json", "payload_zlib", "payload_sha256")
            if snapshot_row is not None
            else None
        )
        review["snapshots"] = [latest] if isinstance(latest, dict) else []
        return StoredGame(
            import_id=import_id,
            game_index=game_index,
            match_id=str(source_row["match_id"]),
            detail=review,
        )

    def get_game_snapshot(
        self,
        import_id: str,
        selector: str,
        snapshot_selector: str,
    ) -> dict[str, Any] | None:
        stored = self.get_game_review(import_id, selector)
        if stored is None:
            return None
        with self._connection() as connection:
            if snapshot_selector == "latest":
                row = connection.execute(
                    """
                    SELECT payload_json, payload_zlib, payload_sha256
                    FROM game_snapshot_cache
                    WHERE import_id = ? AND game_index = ?
                    ORDER BY snapshot_index DESC
                    LIMIT 1
                    """,
                    (stored.import_id, stored.game_index),
                ).fetchone()
            elif snapshot_selector.isdigit():
                row = connection.execute(
                    """
                    SELECT payload_json, payload_zlib, payload_sha256
                    FROM game_snapshot_cache
                    WHERE import_id = ? AND game_index = ? AND snapshot_index = ?
                    """,
                    (stored.import_id, stored.game_index, int(snapshot_selector)),
                ).fetchone()
            else:
                return None
        if row is None:
            return None
        payload = _loads_stored_json(row, "payload_json", "payload_zlib", "payload_sha256")
        return payload if isinstance(payload, dict) else None

    def list_games_for_removal(self) -> list[StoredGame]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT
                    games.import_id,
                    games.game_index,
                    games.match_id,
                    games.detail_json,
                    games.detail_zlib,
                    games.detail_sha256,
                    games.detail_uncompressed_bytes,
                    imports.created_at
                FROM games
                JOIN imports ON imports.import_id = games.import_id
                ORDER BY imports.created_at DESC, games.import_id DESC, games.game_index
                """
            ).fetchall()
        games: list[StoredGame] = []
        for row in rows:
            detail = _loads_stored_json(row, "detail_json", "detail_zlib", "detail_sha256")
            if not isinstance(detail, dict):
                continue
            games.append(
                StoredGame(
                    import_id=row["import_id"],
                    game_index=int(row["game_index"]),
                    match_id=row["match_id"],
                    detail=detail,
                    created_at=row["created_at"],
                )
            )
        return games

    def removal_input_fingerprint(
        self,
        *,
        include_untapped_meta: bool,
        include_untapped_replays: bool,
        cache_version: int,
    ) -> str:
        """Cheap content fingerprint used to skip unchanged full rebuilds."""
        with self._connection() as connection:
            games = [
                tuple(row)
                for row in connection.execute(
                    """
                    SELECT import_id, game_index, match_id, detail_sha256, detail_uncompressed_bytes
                    FROM games
                    ORDER BY import_id, game_index
                    """
                ).fetchall()
            ]
            artifacts = []
            if include_untapped_replays:
                artifacts = [
                    tuple(row)
                    for row in connection.execute(
                        """
                        SELECT artifact_id, import_id, game_index, match_id, parsed_payload_sha256
                        FROM external_replay_artifacts
                        ORDER BY artifact_id
                        """
                    ).fetchall()
                ]
            meta = None
            if include_untapped_meta:
                row = connection.execute(
                    """
                    SELECT snapshot_id, captured_at, summary_json, decklists_json
                    FROM meta_snapshots
                    WHERE format = 'standard_bo1'
                    ORDER BY captured_at DESC, snapshot_id DESC
                    LIMIT 1
                    """
                ).fetchone()
                meta = tuple(row) if row is not None else None
        payload = {
            "cache_version": cache_version,
            "include_untapped_meta": include_untapped_meta,
            "include_untapped_replays": include_untapped_replays,
            "games": games,
            "artifacts": artifacts,
            "meta": meta,
        }
        return hashlib.sha256(_dumps(payload).encode("utf-8")).hexdigest()

    def replace_removal_analytics(
        self,
        run: dict[str, Any],
        cards: list[dict[str, Any]],
        events: list[dict[str, Any]],
        meta_cards: list[dict[str, Any]],
        deck_appearances: list[dict[str, Any]],
    ) -> None:
        with self._connection() as connection:
            connection.execute("DELETE FROM removal_deck_appearances")
            connection.execute("DELETE FROM removal_meta_cards")
            connection.execute("DELETE FROM removal_game_events")
            connection.execute("DELETE FROM removal_cards")
            connection.execute("DELETE FROM removal_analytics_runs")
            connection.execute(
                """
                INSERT INTO removal_analytics_runs(
                    run_id,
                    created_at,
                    scope,
                    source_flags_json,
                    game_count,
                    event_count,
                    card_count,
                    meta_snapshot_id,
                    warnings_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run["run_id"],
                    run["created_at"],
                    run["scope"],
                    run["source_flags_json"],
                    run["game_count"],
                    run["event_count"],
                    run["card_count"],
                    run.get("meta_snapshot_id"),
                    run["warnings_json"],
                ),
            )
            connection.executemany(
                """
                INSERT INTO removal_cards(
                    run_id,
                    card_key,
                    name,
                    group_key,
                    category,
                    mana_cost,
                    mana_value,
                    type_line,
                    oracle_text,
                    colors_json,
                    scryfall_id,
                    scryfall_oracle_id,
                    legalities_json,
                    tags_json,
                    confidence,
                    reasons_json,
                    playaround,
                    aggregate_json,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        card["run_id"],
                        card["card_key"],
                        card["name"],
                        card["group_key"],
                        card["category"],
                        card.get("mana_cost"),
                        card.get("mana_value"),
                        card.get("type_line"),
                        card.get("oracle_text"),
                        card["colors_json"],
                        card.get("scryfall_id"),
                        card.get("scryfall_oracle_id"),
                        card["legalities_json"],
                        card["tags_json"],
                        card["confidence"],
                        card["reasons_json"],
                        card.get("playaround"),
                        card["aggregate_json"],
                        card["updated_at"],
                    )
                    for card in cards
                ],
            )
            connection.executemany(
                """
                INSERT INTO removal_game_events(
                    event_id,
                    card_key,
                    source,
                    import_id,
                    game_index,
                    match_id,
                    result,
                    actor,
                    actor_seat,
                    turn,
                    event_kind,
                    entry_index,
                    evidence_tier,
                    confidence,
                    effect_confirmed,
                    summary,
                    mode_text,
                    mode_confidence,
                    target_text,
                    affected_cards_json,
                    source_refs_json,
                    details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        event["event_id"],
                        event["card_key"],
                        event["source"],
                        event["import_id"],
                        event["game_index"],
                        event["match_id"],
                        event.get("result"),
                        event.get("actor"),
                        event.get("actor_seat"),
                        event.get("turn"),
                        event.get("event_kind"),
                        event.get("entry_index"),
                        event.get("evidence_tier"),
                        event.get("confidence"),
                        event.get("effect_confirmed", 0),
                        event.get("summary"),
                        event.get("mode_text"),
                        event.get("mode_confidence"),
                        event.get("target_text"),
                        event.get("affected_cards_json", "[]"),
                        event.get("source_refs_json", "[]"),
                        event.get("details_json", "{}"),
                    )
                    for event in events
                ],
            )
            connection.executemany(
                """
                INSERT INTO removal_meta_cards(
                    run_id,
                    card_key,
                    snapshot_id,
                    deck_name,
                    archetype,
                    copies,
                    matches,
                    weighted_exposure,
                    presence_weight,
                    rank_scope_note,
                    meta_captured_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        row["run_id"],
                        row["card_key"],
                        row["snapshot_id"],
                        row.get("deck_name"),
                        row.get("archetype"),
                        row.get("copies"),
                        row.get("matches"),
                        row.get("weighted_exposure"),
                        row.get("presence_weight"),
                        row.get("rank_scope_note"),
                        row.get("meta_captured_at"),
                    )
                    for row in meta_cards
                ],
            )
            connection.executemany(
                """
                INSERT INTO removal_deck_appearances(
                    appearance_id,
                    run_id,
                    card_key,
                    source,
                    deck_name,
                    archetype,
                    copies,
                    import_id,
                    game_index,
                    match_id,
                    result,
                    artifact_id,
                    snapshot_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        row["appearance_id"],
                        row["run_id"],
                        row["card_key"],
                        row["source"],
                        row.get("deck_name"),
                        row.get("archetype"),
                        row.get("copies"),
                        row.get("import_id"),
                        row.get("game_index"),
                        row.get("match_id"),
                        row.get("result"),
                        row.get("artifact_id"),
                        row.get("snapshot_id"),
                    )
                    for row in deck_appearances
                ],
            )

    def latest_removal_run(self) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT
                    run_id,
                    created_at,
                    scope,
                    source_flags_json,
                    game_count,
                    event_count,
                    card_count,
                    meta_snapshot_id,
                    warnings_json
                FROM removal_analytics_runs
                ORDER BY created_at DESC, run_id DESC
                LIMIT 1
                """
            ).fetchone()
        return dict(row) if row else None

    def list_removal_cards(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM removal_cards
                ORDER BY name COLLATE NOCASE
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def get_removal_card(self, card_key: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM removal_cards
                WHERE card_key = ?
                """,
                (card_key,),
            ).fetchone()
        return dict(row) if row else None

    def list_removal_events(
        self,
        card_key: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where = ""
        params: list[Any] = []
        if card_key:
            where = "WHERE card_key = ?"
            params.append(card_key)
        limit_clause = ""
        if limit is not None:
            limit_clause = "LIMIT ? OFFSET ?"
            params.extend([max(0, int(limit)), max(0, int(offset))])
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT *
                FROM removal_game_events
                {where}
                ORDER BY turn, entry_index, event_id
                {limit_clause}
                """,
                params,
            ).fetchall()
        events = [dict(row) for row in rows]
        for event in events:
            event["effect_confirmed"] = bool(event.get("effect_confirmed"))
        return events

    def list_removal_meta_cards(self, card_key: str | None = None) -> list[dict[str, Any]]:
        where = ""
        params: list[Any] = []
        if card_key:
            where = "WHERE card_key = ?"
            params.append(card_key)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT *
                FROM removal_meta_cards
                {where}
                ORDER BY weighted_exposure DESC, deck_name COLLATE NOCASE
                """,
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def list_removal_deck_appearances(self, card_key: str | None = None) -> list[dict[str, Any]]:
        where = ""
        params: list[Any] = []
        if card_key:
            where = "WHERE card_key = ?"
            params.append(card_key)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT *
                FROM removal_deck_appearances
                {where}
                ORDER BY source, deck_name COLLATE NOCASE
                """,
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def _initialize(self) -> None:
        with self._connection() as connection:
            current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if current_version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Replay Coach database schema {current_version} is newer than "
                    f"this app supports ({SCHEMA_VERSION})."
                )
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS imports(
                    import_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    source_path TEXT,
                    entries INTEGER NOT NULL,
                    json_entries INTEGER NOT NULL,
                    detailed_logs TEXT NOT NULL,
                    card_records INTEGER,
                    game_count INTEGER NOT NULL,
                    payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS games(
                    import_id TEXT NOT NULL,
                    game_index INTEGER NOT NULL,
                    match_id TEXT NOT NULL,
                    result TEXT NOT NULL,
                    queue TEXT,
                    max_turn INTEGER NOT NULL,
                    ranked_bo1_standard INTEGER NOT NULL,
                    detail_json TEXT NOT NULL,
                    detail_zlib BLOB,
                    detail_sha256 TEXT,
                    detail_uncompressed_bytes INTEGER,
                    parser_contract_version TEXT,
                    catalog_fingerprint TEXT,
                    source_archive_sha256s_json TEXT,
                    evidence_quality_score INTEGER,
                    reprocessed_at TEXT,
                    PRIMARY KEY(import_id, game_index),
                    FOREIGN KEY(import_id) REFERENCES imports(import_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_games_match
                ON games(import_id, match_id);

                CREATE TABLE IF NOT EXISTS game_detail_versions(
                    version_id TEXT PRIMARY KEY,
                    import_id TEXT NOT NULL,
                    game_index INTEGER NOT NULL,
                    match_id TEXT NOT NULL,
                    stored_at TEXT NOT NULL,
                    disposition TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    parser_contract_version TEXT,
                    catalog_fingerprint TEXT,
                    source_archive_sha256s_json TEXT NOT NULL,
                    evidence_quality_score INTEGER NOT NULL,
                    evidence_metrics_json TEXT NOT NULL,
                    detail_sha256 TEXT NOT NULL,
                    detail_uncompressed_bytes INTEGER NOT NULL,
                    detail_zlib BLOB NOT NULL,
                    comparison_json TEXT NOT NULL,
                    FOREIGN KEY(import_id, game_index)
                        REFERENCES games(import_id, game_index)
                        ON DELETE CASCADE
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_game_detail_versions_content
                ON game_detail_versions(import_id, game_index, detail_sha256, disposition);

                CREATE TABLE IF NOT EXISTS raw_log_archives(
                    archive_id TEXT PRIMARY KEY,
                    source_path TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    modified_time_ns INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    content_path TEXT NOT NULL,
                    compression TEXT,
                    uncompressed_size INTEGER,
                    capture_version INTEGER,
                    source_size_at_open INTEGER,
                    source_size_after_capture INTEGER,
                    source_modified_time_ns_at_open INTEGER,
                    source_modified_time_ns_after_capture INTEGER,
                    capture_consistent INTEGER,
                    session_label TEXT,
                    ingested_import_id TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_raw_log_archives_source
                ON raw_log_archives(source_path, captured_at);

                CREATE TABLE IF NOT EXISTS llm_exports(
                    export_id TEXT PRIMARY KEY,
                    import_id TEXT NOT NULL,
                    game_index INTEGER NOT NULL,
                    match_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    format TEXT NOT NULL,
                    redacted INTEGER NOT NULL,
                    token_estimate INTEGER,
                    content_id TEXT,
                    sha256 TEXT,
                    file_path TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    filename TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_llm_exports_created
                ON llm_exports(created_at, export_id);

                CREATE INDEX IF NOT EXISTS idx_llm_exports_game
                ON llm_exports(import_id, game_index);

                CREATE TABLE IF NOT EXISTS external_replay_artifacts(
                    artifact_id TEXT PRIMARY KEY,
                    import_id TEXT NOT NULL,
                    game_index INTEGER,
                    match_id TEXT,
                    source_type TEXT NOT NULL,
                    source_url TEXT,
                    captured_at TEXT NOT NULL,
                    raw_text TEXT,
                    file_path TEXT,
                    parsed_payload_json TEXT NOT NULL,
                    parsed_payload_zlib BLOB,
                    parsed_payload_sha256 TEXT,
                    parsed_payload_uncompressed_bytes INTEGER,
                    confidence TEXT,
                    privacy_notes TEXT,
                    FOREIGN KEY(import_id) REFERENCES imports(import_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_external_replay_artifacts_import
                ON external_replay_artifacts(import_id, game_index);

                CREATE TABLE IF NOT EXISTS knowledge_sources(
                    source_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    source_url TEXT,
                    license_notes TEXT,
                    downloaded_at TEXT,
                    local_path TEXT,
                    version TEXT
                );

                CREATE TABLE IF NOT EXISTS knowledge_chunks(
                    source_id TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    heading TEXT,
                    text TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    PRIMARY KEY(source_id, chunk_index),
                    FOREIGN KEY(source_id)
                        REFERENCES knowledge_sources(source_id)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_source
                ON knowledge_chunks(source_id);

                CREATE TABLE IF NOT EXISTS meta_snapshots(
                    snapshot_id TEXT PRIMARY KEY,
                    format TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    source_url TEXT,
                    captured_at TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    decklists_json TEXT NOT NULL,
                    expires_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_meta_snapshots_format
                ON meta_snapshots(format, captured_at);

                CREATE TABLE IF NOT EXISTS removal_analytics_runs(
                    run_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    source_flags_json TEXT NOT NULL,
                    game_count INTEGER NOT NULL,
                    event_count INTEGER NOT NULL,
                    card_count INTEGER NOT NULL,
                    meta_snapshot_id TEXT,
                    warnings_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS removal_cards(
                    run_id TEXT NOT NULL,
                    card_key TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    group_key TEXT NOT NULL,
                    category TEXT NOT NULL,
                    mana_cost TEXT,
                    mana_value REAL,
                    type_line TEXT,
                    oracle_text TEXT,
                    colors_json TEXT NOT NULL,
                    scryfall_id TEXT,
                    scryfall_oracle_id TEXT,
                    legalities_json TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    confidence TEXT NOT NULL,
                    reasons_json TEXT NOT NULL,
                    playaround TEXT,
                    aggregate_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES removal_analytics_runs(run_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_removal_cards_group
                ON removal_cards(group_key, confidence);

                CREATE TABLE IF NOT EXISTS removal_game_events(
                    event_id TEXT PRIMARY KEY,
                    card_key TEXT NOT NULL,
                    source TEXT NOT NULL,
                    import_id TEXT NOT NULL,
                    game_index INTEGER NOT NULL,
                    match_id TEXT NOT NULL,
                    result TEXT,
                    actor TEXT,
                    actor_seat INTEGER,
                    turn INTEGER,
                    event_kind TEXT,
                    entry_index INTEGER,
                    evidence_tier TEXT NOT NULL,
                    confidence TEXT NOT NULL,
                    effect_confirmed INTEGER NOT NULL,
                    summary TEXT,
                    mode_text TEXT,
                    mode_confidence TEXT,
                    target_text TEXT,
                    affected_cards_json TEXT NOT NULL,
                    source_refs_json TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    FOREIGN KEY(card_key) REFERENCES removal_cards(card_key) ON DELETE CASCADE,
                    FOREIGN KEY(import_id) REFERENCES imports(import_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_removal_events_card
                ON removal_game_events(card_key, turn, entry_index);

                CREATE INDEX IF NOT EXISTS idx_removal_events_import
                ON removal_game_events(import_id, game_index);

                CREATE INDEX IF NOT EXISTS idx_removal_events_tier
                ON removal_game_events(evidence_tier, effect_confirmed);

                CREATE TABLE IF NOT EXISTS removal_meta_cards(
                    run_id TEXT NOT NULL,
                    card_key TEXT NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    deck_name TEXT,
                    archetype TEXT,
                    copies INTEGER NOT NULL,
                    matches REAL,
                    weighted_exposure REAL NOT NULL,
                    presence_weight REAL NOT NULL,
                    rank_scope_note TEXT,
                    meta_captured_at TEXT,
                    FOREIGN KEY(run_id) REFERENCES removal_analytics_runs(run_id) ON DELETE CASCADE,
                    FOREIGN KEY(card_key) REFERENCES removal_cards(card_key) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_removal_meta_card
                ON removal_meta_cards(card_key, snapshot_id);

                CREATE TABLE IF NOT EXISTS removal_deck_appearances(
                    appearance_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    card_key TEXT NOT NULL,
                    source TEXT NOT NULL,
                    deck_name TEXT,
                    archetype TEXT,
                    copies INTEGER NOT NULL,
                    import_id TEXT,
                    game_index INTEGER,
                    match_id TEXT,
                    result TEXT,
                    artifact_id TEXT,
                    snapshot_id TEXT,
                    FOREIGN KEY(run_id) REFERENCES removal_analytics_runs(run_id) ON DELETE CASCADE,
                    FOREIGN KEY(card_key) REFERENCES removal_cards(card_key) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_removal_decks_card
                ON removal_deck_appearances(card_key, source);

                CREATE TABLE IF NOT EXISTS compacted_import_archives(
                    archive_id TEXT PRIMARY KEY,
                    original_import_id TEXT NOT NULL,
                    archived_at TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    original_created_at TEXT NOT NULL,
                    source_path TEXT,
                    entries INTEGER,
                    json_entries INTEGER,
                    detailed_logs TEXT,
                    card_records INTEGER,
                    game_count INTEGER,
                    payload_sha256 TEXT NOT NULL,
                    payload_bytes INTEGER NOT NULL,
                    payload_zlib BLOB NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_compacted_import_archives_original
                ON compacted_import_archives(original_import_id);

                CREATE TABLE IF NOT EXISTS compacted_game_archives(
                    archive_id TEXT PRIMARY KEY,
                    original_import_id TEXT NOT NULL,
                    original_game_index INTEGER NOT NULL,
                    match_id TEXT NOT NULL,
                    canonical_import_id TEXT NOT NULL,
                    canonical_game_index INTEGER NOT NULL,
                    archived_at TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    result TEXT,
                    queue TEXT,
                    max_turn INTEGER,
                    ranked_bo1_standard INTEGER,
                    detail_sha256 TEXT NOT NULL,
                    detail_bytes INTEGER NOT NULL,
                    detail_zlib BLOB NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_compacted_game_archives_match
                ON compacted_game_archives(match_id);

                CREATE TABLE IF NOT EXISTS compacted_external_replay_artifact_archives(
                    archive_id TEXT PRIMARY KEY,
                    original_artifact_id TEXT NOT NULL,
                    original_import_id TEXT NOT NULL,
                    original_game_index INTEGER,
                    match_id TEXT,
                    canonical_artifact_id TEXT NOT NULL,
                    canonical_import_id TEXT NOT NULL,
                    canonical_game_index INTEGER,
                    source_type TEXT NOT NULL,
                    source_url TEXT,
                    captured_at TEXT NOT NULL,
                    archived_at TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    payload_bytes INTEGER NOT NULL,
                    artifact_zlib BLOB NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_compacted_external_artifact_archives_match
                ON compacted_external_replay_artifact_archives(match_id, source_url);
                """
            )
            for target_version in range(current_version + 1, SCHEMA_VERSION + 1):
                self._apply_migration(connection, target_version)
                connection.execute(f"PRAGMA user_version = {target_version}")

    def _apply_migration(self, connection: sqlite3.Connection, target_version: int) -> None:
        if target_version == 1:
            _ensure_column(connection, "games", "detail_zlib", "BLOB")
            _ensure_column(connection, "games", "detail_sha256", "TEXT")
            _ensure_column(connection, "games", "detail_uncompressed_bytes", "INTEGER")
            _ensure_column(connection, "raw_log_archives", "compression", "TEXT")
            _ensure_column(connection, "raw_log_archives", "uncompressed_size", "INTEGER")
            _ensure_column(connection, "external_replay_artifacts", "parsed_payload_zlib", "BLOB")
            _ensure_column(connection, "external_replay_artifacts", "parsed_payload_sha256", "TEXT")
            _ensure_column(
                connection,
                "external_replay_artifacts",
                "parsed_payload_uncompressed_bytes",
                "INTEGER",
            )
            self._drop_legacy_schema(connection)
            return
        if target_version == 2:
            _create_transport_cache_schema(connection)
            return
        if target_version == 3:
            _ensure_column(connection, "raw_log_archives", "capture_version", "INTEGER")
            _ensure_column(connection, "raw_log_archives", "source_size_at_open", "INTEGER")
            _ensure_column(connection, "raw_log_archives", "source_size_after_capture", "INTEGER")
            _ensure_column(
                connection,
                "raw_log_archives",
                "source_modified_time_ns_at_open",
                "INTEGER",
            )
            _ensure_column(
                connection,
                "raw_log_archives",
                "source_modified_time_ns_after_capture",
                "INTEGER",
            )
            _ensure_column(connection, "raw_log_archives", "capture_consistent", "INTEGER")
            return
        if target_version == 4:
            _ensure_column(connection, "llm_exports", "content_id", "TEXT")
            _ensure_column(connection, "llm_exports", "sha256", "TEXT")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_llm_exports_content ON llm_exports(content_id)"
            )
            return
        if target_version == 5:
            _ensure_column(connection, "games", "parser_contract_version", "TEXT")
            _ensure_column(connection, "games", "catalog_fingerprint", "TEXT")
            _ensure_column(connection, "games", "source_archive_sha256s_json", "TEXT")
            _ensure_column(connection, "games", "evidence_quality_score", "INTEGER")
            _ensure_column(connection, "games", "reprocessed_at", "TEXT")
            _create_game_version_schema(connection)
            return
        if target_version == 6:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS game_ai_reports(
                    match_id TEXT PRIMARY KEY NOT NULL,
                    report_markdown TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute("CREATE INDEX IF NOT EXISTS idx_games_match_id ON games(match_id)")
            return
        raise RuntimeError(f"No migration is registered for schema {target_version}.")

    def _drop_legacy_schema(self, connection: sqlite3.Connection) -> None:
        # Scrub dormant tables/columns left behind by removed features
        # (in-app AI reports, profile memory) from databases created by
        # earlier versions. New databases never create them.
        connection.execute("DROP TABLE IF EXISTS ai_reports")
        connection.execute("DROP TABLE IF EXISTS player_profile_events")
        games_columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(games)").fetchall()
        }
        if "ai_prompt" in games_columns:
            connection.execute("ALTER TABLE games DROP COLUMN ai_prompt")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    @contextmanager
    def _connection(self):
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()


def _prune_game_ai_reports(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        DELETE FROM game_ai_reports
        WHERE NOT EXISTS (SELECT 1 FROM games WHERE games.match_id = game_ai_reports.match_id)
        """
    )


def _library_match_time(value: str | None) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        parsed = parse_arena_timestamp(text)
    return parsed.astimezone().isoformat(timespec="milliseconds") if parsed else None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate_database(path: str | Path, *, expected_schema: int | None = None) -> dict[str, Any]:
    """Run SQLite integrity and referential checks without mutating the database."""
    database_path = Path(path)
    if not database_path.is_file():
        raise FileNotFoundError(database_path)
    uri = database_path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        integrity_rows = [str(row[0]) for row in connection.execute("PRAGMA integrity_check").fetchall()]
        foreign_key_rows = [tuple(row) for row in connection.execute("PRAGMA foreign_key_check").fetchall()]
        schema_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    finally:
        connection.close()
    valid = integrity_rows == ["ok"] and not foreign_key_rows
    if expected_schema is not None:
        valid = valid and schema_version == expected_schema
    return {
        "valid": valid,
        "integrity": integrity_rows,
        "foreign_key_violations": len(foreign_key_rows),
        "schema_version": schema_version,
        "expected_schema": expected_schema,
    }


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def _loads(value: str) -> Any:
    return json.loads(value)


def _json_storage_values(value: Any) -> tuple[str, bytes, str, int]:
    text = _dumps(value)
    raw = text.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    return STORED_JSON_MARKER, zlib.compress(raw, JSON_COMPRESSION_LEVEL), digest, len(raw)


def _loads_stored_json(
    row: sqlite3.Row,
    text_column: str,
    blob_column: str,
    sha_column: str | None = None,
) -> Any:
    blob = _row_value(row, blob_column)
    if blob is not None:
        raw = zlib.decompress(bytes(blob))
        expected_sha = _row_value(row, sha_column) if sha_column else None
        if expected_sha:
            actual_sha = hashlib.sha256(raw).hexdigest()
            if actual_sha != expected_sha:
                raise ValueError(f"Stored JSON checksum mismatch for {blob_column}.")
        return _loads(raw.decode("utf-8"))
    return _loads(str(_row_value(row, text_column, STORED_JSON_MARKER) or STORED_JSON_MARKER))


def _game_detail_metadata(detail: dict[str, Any]) -> dict[str, Any]:
    provenance = detail.get("provenance") if isinstance(detail.get("provenance"), dict) else {}
    archive_hashes = provenance.get("source_archive_sha256s") or []
    if not isinstance(archive_hashes, list):
        archive_hashes = []
    metrics = evidence_metrics(detail)
    return {
        "parser_contract_version": str(provenance.get("parser_contract_version") or "legacy-unknown"),
        "catalog_fingerprint": str(provenance.get("catalog_fingerprint") or "unknown"),
        "source_archive_sha256s": sorted({str(item) for item in archive_hashes if item}),
        "evidence_quality_score": evidence_quality_score(metrics),
        "evidence_metrics": metrics,
    }


def _game_version_public_row(item: dict[str, Any]) -> dict[str, Any]:
    result = dict(item)
    for source_key, target_key, default in (
        ("source_archive_sha256s_json", "source_archive_sha256s", []),
        ("evidence_metrics_json", "evidence_metrics", {}),
        ("comparison_json", "comparison", {}),
    ):
        raw = result.pop(source_key, None)
        if raw is not None:
            parsed = _loads(raw or _dumps(default))
            result[target_key] = parsed if isinstance(parsed, type(default)) else default
        elif target_key not in result:
            result[target_key] = default
    result.setdefault("active", False)
    return result


def _store_game_detail_version(
    connection: sqlite3.Connection,
    row: sqlite3.Row | dict[str, Any],
    detail: dict[str, Any],
    *,
    disposition: str,
    reason: str,
    comparison: dict[str, Any],
    stored_at: str,
) -> None:
    metadata = _game_detail_metadata(detail)
    _detail_json, detail_zlib, detail_sha256, detail_bytes = _json_storage_values(detail)
    parser_version = str(
        row["parser_contract_version"]
        or metadata["parser_contract_version"]
    )
    catalog_fingerprint = str(
        row["catalog_fingerprint"]
        or metadata["catalog_fingerprint"]
    )
    archive_hashes_json = row["source_archive_sha256s_json"] or _dumps(
        metadata["source_archive_sha256s"]
    )
    score = int(row["evidence_quality_score"] or metadata["evidence_quality_score"])
    identity = "\0".join(
        (
            str(row["import_id"]),
            str(row["game_index"]),
            detail_sha256,
            disposition,
        )
    )
    version_id = "gdv_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    connection.execute(
        """
        INSERT OR IGNORE INTO game_detail_versions(
            version_id, import_id, game_index, match_id, stored_at,
            disposition, reason, parser_contract_version, catalog_fingerprint,
            source_archive_sha256s_json, evidence_quality_score,
            evidence_metrics_json, detail_sha256, detail_uncompressed_bytes,
            detail_zlib, comparison_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            version_id,
            row["import_id"],
            int(row["game_index"]),
            row["match_id"],
            stored_at,
            disposition,
            reason,
            parser_version,
            catalog_fingerprint,
            archive_hashes_json,
            score,
            _dumps(metadata["evidence_metrics"]),
            detail_sha256,
            detail_bytes,
            detail_zlib,
            _dumps(comparison),
        ),
    )


def _sync_import_game_summary(
    connection: sqlite3.Connection,
    payload_json: str,
    import_id: str,
    game_index: int,
    game_summary: dict[str, Any],
) -> None:
    payload = _loads(payload_json or "{}")
    if not isinstance(payload, dict):
        return
    games = payload.get("games")
    if not isinstance(games, list):
        return
    replacement = dict(game_summary)
    replaced = False
    for index, item in enumerate(games):
        if not isinstance(item, dict):
            continue
        if int(item.get("index") or -1) == int(game_index):
            games[index] = replacement
            replaced = True
            break
    if not replaced and 0 <= game_index < len(games):
        games[game_index] = replacement
        replaced = True
    if replaced:
        connection.execute(
            "UPDATE imports SET payload_json = ? WHERE import_id = ?",
            (_dumps(payload), import_id),
        )


def _create_game_version_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS game_detail_versions(
            version_id TEXT PRIMARY KEY,
            import_id TEXT NOT NULL,
            game_index INTEGER NOT NULL,
            match_id TEXT NOT NULL,
            stored_at TEXT NOT NULL,
            disposition TEXT NOT NULL,
            reason TEXT NOT NULL,
            parser_contract_version TEXT,
            catalog_fingerprint TEXT,
            source_archive_sha256s_json TEXT NOT NULL,
            evidence_quality_score INTEGER NOT NULL,
            evidence_metrics_json TEXT NOT NULL,
            detail_sha256 TEXT NOT NULL,
            detail_uncompressed_bytes INTEGER NOT NULL,
            detail_zlib BLOB NOT NULL,
            comparison_json TEXT NOT NULL,
            FOREIGN KEY(import_id, game_index)
                REFERENCES games(import_id, game_index)
                ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_game_detail_versions_content
        ON game_detail_versions(import_id, game_index, detail_sha256, disposition);
        """
    )


def _stored_json_text(
    row: sqlite3.Row,
    text_column: str,
    blob_column: str,
    sha_column: str | None = None,
) -> str:
    blob = _row_value(row, blob_column)
    if blob is None:
        return str(_row_value(row, text_column, STORED_JSON_MARKER) or STORED_JSON_MARKER)
    raw = zlib.decompress(bytes(blob))
    expected_sha = _row_value(row, sha_column) if sha_column else None
    if expected_sha:
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != expected_sha:
            raise ValueError(f"Stored JSON checksum mismatch for {blob_column}.")
    return raw.decode("utf-8")


def _row_value(row: sqlite3.Row, key: str | None, default: Any = None) -> Any:
    if not key:
        return default
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def _create_transport_cache_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS game_review_cache(
            import_id TEXT NOT NULL,
            game_index INTEGER NOT NULL,
            source_detail_sha256 TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            payload_zlib BLOB,
            payload_sha256 TEXT,
            payload_uncompressed_bytes INTEGER,
            PRIMARY KEY(import_id, game_index),
            FOREIGN KEY(import_id, game_index)
                REFERENCES games(import_id, game_index)
                ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS game_snapshot_cache(
            import_id TEXT NOT NULL,
            game_index INTEGER NOT NULL,
            snapshot_index INTEGER NOT NULL,
            entry_index INTEGER,
            turn INTEGER,
            phase TEXT,
            step TEXT,
            payload_json TEXT NOT NULL,
            payload_zlib BLOB,
            payload_sha256 TEXT,
            payload_uncompressed_bytes INTEGER,
            PRIMARY KEY(import_id, game_index, snapshot_index),
            FOREIGN KEY(import_id, game_index)
                REFERENCES games(import_id, game_index)
                ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_game_snapshot_cache_entry
        ON game_snapshot_cache(import_id, game_index, entry_index, snapshot_index);
        """
    )


def _replace_game_transport_cache(
    connection: sqlite3.Connection,
    import_id: str,
    game_index: int,
    detail: dict[str, Any],
    source_detail_sha256: str,
) -> None:
    snapshots = [item for item in detail.get("snapshots") or [] if isinstance(item, dict)]
    review = {
        key: value
        for key, value in detail.items()
        if key not in {"timeline", "snapshots"}
    }
    review["snapshot_index"] = [
        {
            "index": snapshot.get("index", index),
            "entry_index": snapshot.get("entry_index"),
            "timestamp": snapshot.get("timestamp"),
            "turn": snapshot.get("turn"),
            "phase": snapshot.get("phase"),
            "step": snapshot.get("step"),
            "active_player": snapshot.get("active_player"),
        }
        for index, snapshot in enumerate(snapshots)
    ]
    review["opponent_card_hints"] = _opponent_card_hints(detail, snapshots)
    review["transport"] = {
        "version": 2,
        "lazy_snapshots": True,
        "snapshot_count": len(snapshots),
        "full_evidence_preserved": True,
        "omitted_initial_sections": ["timeline", "all_but_latest_snapshot"],
    }
    payload_json, payload_zlib, payload_sha256, payload_bytes = _json_storage_values(review)
    connection.execute(
        """
        INSERT OR REPLACE INTO game_review_cache(
            import_id,
            game_index,
            source_detail_sha256,
            payload_json,
            payload_zlib,
            payload_sha256,
            payload_uncompressed_bytes
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            import_id,
            game_index,
            source_detail_sha256,
            payload_json,
            payload_zlib,
            payload_sha256,
            payload_bytes,
        ),
    )
    connection.execute(
        "DELETE FROM game_snapshot_cache WHERE import_id = ? AND game_index = ?",
        (import_id, game_index),
    )
    for index, snapshot in enumerate(snapshots):
        snapshot_index = int(snapshot.get("index", index))
        snap_json, snap_zlib, snap_sha256, snap_bytes = _json_storage_values(snapshot)
        connection.execute(
            """
            INSERT INTO game_snapshot_cache(
                import_id,
                game_index,
                snapshot_index,
                entry_index,
                turn,
                phase,
                step,
                payload_json,
                payload_zlib,
                payload_sha256,
                payload_uncompressed_bytes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                import_id,
                game_index,
                snapshot_index,
                snapshot.get("entry_index"),
                snapshot.get("turn"),
                snapshot.get("phase"),
                snapshot.get("step"),
                snap_json,
                snap_zlib,
                snap_sha256,
                snap_bytes,
            ),
        )


def _opponent_card_hints(
    detail: dict[str, Any],
    snapshots: list[dict[str, Any]],
) -> list[str]:
    game = detail.get("game") if isinstance(detail.get("game"), dict) else {}
    opponent_seat = str(game.get("opponent_seat_id") or "")
    if not opponent_seat:
        return []
    names: list[str] = []
    seen: set[str] = set()
    for snapshot in reversed(snapshots[-6:]):
        for zone in ("battlefield", "graveyards", "known_hands"):
            groups = snapshot.get(zone) if isinstance(snapshot.get(zone), dict) else {}
            cards = groups.get(opponent_seat) if isinstance(groups.get(opponent_seat), list) else []
            for card in cards:
                _append_card_hint(names, seen, card)
        for card in snapshot.get("stack") or []:
            if not isinstance(card, dict):
                continue
            owner = str(card.get("owner_seat_id") or card.get("controller_seat_id") or "")
            if owner == opponent_seat:
                _append_card_hint(names, seen, card)
    return names


def _append_card_hint(names: list[str], seen: set[str], card: Any) -> None:
    if not isinstance(card, dict):
        return
    name = str(card.get("card_name") or card.get("label") or "").strip()
    key = name.casefold()
    if name and key not in seen:
        seen.add(key)
        names.append(name)


def _ensure_column(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    declaration: str,
) -> None:
    columns = {str(row["name"]) for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in columns:
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


def _llm_export_row(row: sqlite3.Row) -> dict[str, Any]:
    export = dict(row)
    export["redacted"] = bool(export.get("redacted"))
    return export


def _external_artifact_row(row: sqlite3.Row) -> dict[str, Any]:
    artifact = dict(row)
    parsed_payload = _loads_stored_json(
        row,
        "parsed_payload_json",
        "parsed_payload_zlib",
        "parsed_payload_sha256",
    )
    artifact.pop("parsed_payload_json", None)
    artifact.pop("parsed_payload_zlib", None)
    artifact.pop("parsed_payload_sha256", None)
    artifact.pop("parsed_payload_uncompressed_bytes", None)
    artifact["parsed_payload"] = parsed_payload if isinstance(parsed_payload, dict) else {}
    return artifact


def _clear_removal_analytics_tables(connection: sqlite3.Connection) -> None:
    for table in (
        "removal_deck_appearances",
        "removal_meta_cards",
        "removal_game_events",
        "removal_cards",
        "removal_analytics_runs",
    ):
        connection.execute(f"DELETE FROM {table}")
