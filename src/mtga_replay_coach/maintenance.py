from __future__ import annotations

import hashlib
import gzip
import json
import sqlite3
import zlib
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mtga_replay_coach.paths import (
    DEFAULT_DEV_BACKUP_DIR,
    DEFAULT_STORAGE_PATH,
    app_relative_path,
    resolve_app_path,
)


JSON_COMPRESSION_LEVEL = 6
LOG_COMPRESSION = "gzip"
STORED_JSON_MARKER = "{}"


def compact_review_store(
    store_path: str | Path = DEFAULT_STORAGE_PATH,
    *,
    dry_run: bool = True,
    backup: bool = True,
    vacuum: bool = True,
) -> dict[str, Any]:
    path = Path(store_path)
    if not path.exists():
        raise FileNotFoundError(f"Replay Coach store was not found: {path}")

    backup_path = None
    before = _store_stats(path)
    with _connection(path) as connection:
        plan = _build_compaction_plan(connection)
    report: dict[str, Any] = {
        "store_path": str(path),
        "dry_run": dry_run,
        "backup_path": None,
        "before": before,
        "plan": plan["summary"],
        "applied": None,
        "after": before,
    }
    if dry_run:
        return report

    if backup:
        backup_path = _backup_store(path, label="compact")
        report["backup_path"] = str(backup_path)

    raw_paths_to_unlink: list[str] = []
    with _connection(path) as connection:
        _ensure_compaction_tables(connection)
        plan = _build_compaction_plan(connection)
        applied = _apply_compaction_plan(connection, plan)
        raw_paths_to_unlink = list(applied.get("raw_content_paths_to_unlink") or [])
        report["plan"] = plan["summary"]
        report["applied"] = {key: value for key, value in applied.items() if key != "raw_content_paths_to_unlink"}

    _unlink_unreferenced_raw_content(path, raw_paths_to_unlink)
    if vacuum:
        connection = sqlite3.connect(path)
        try:
            connection.execute("VACUUM")
        finally:
            connection.close()
    report["after"] = _store_stats(path)
    return report


def compress_review_store(
    store_path: str | Path = DEFAULT_STORAGE_PATH,
    *,
    dry_run: bool = True,
    backup: bool = True,
    vacuum: bool = True,
) -> dict[str, Any]:
    path = Path(store_path)
    if not path.exists():
        raise FileNotFoundError(f"Replay Coach store was not found: {path}")

    before = _store_stats(path)
    with _connection(path) as connection:
        plan = _build_compression_plan(connection)
    report: dict[str, Any] = {
        "store_path": str(path),
        "dry_run": dry_run,
        "backup_path": None,
        "before": before,
        "plan": plan,
        "applied": None,
        "after": before,
    }
    if dry_run:
        return report

    if backup:
        backup_path = _backup_store(path, label="compress")
        report["backup_path"] = str(backup_path)

    raw_paths_to_unlink: list[str] = []
    with _connection(path) as connection:
        _ensure_hot_storage_columns(connection)
        plan = _build_compression_plan(connection)
        applied = _apply_compression_plan(connection, path)
        raw_paths_to_unlink = list(applied.get("raw_content_paths_to_unlink") or [])
        report["plan"] = plan
        report["applied"] = {key: value for key, value in applied.items() if key != "raw_content_paths_to_unlink"}

    _unlink_unreferenced_raw_content(path, raw_paths_to_unlink)
    if vacuum:
        connection = sqlite3.connect(path)
        try:
            connection.execute("VACUUM")
        finally:
            connection.close()
    report["after"] = _store_stats(path)
    return report


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


@contextmanager
def _connection(path: Path):
    connection = _connect(path)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _backup_store(path: Path, *, label: str = "compact") -> Path:
    """Write a pre-maintenance SQLite copy outside ReplayCoach app data.

    Compact/compress backups are development safety nets, not runtime app state,
    so they live under the workspace `.dev-backups/` folder instead of
    `ReplayCoach/.data/backups/`.
    """
    backup_dir = DEFAULT_DEV_BACKUP_DIR
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    backup_path = backup_dir / f"{path.stem}-before-{label}-{timestamp}{path.suffix}"
    source = sqlite3.connect(path)
    try:
        target = sqlite3.connect(backup_path)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    return backup_path


def _build_compression_plan(connection: sqlite3.Connection) -> dict[str, Any]:
    game_zlib = _has_column(connection, "games", "detail_zlib")
    artifact_zlib = _has_column(connection, "external_replay_artifacts", "parsed_payload_zlib")
    raw_compression = _has_column(connection, "raw_log_archives", "compression")
    if game_zlib:
        game_rows = connection.execute(
            "SELECT COUNT(*) AS count FROM games WHERE detail_zlib IS NULL"
        ).fetchone()["count"]
    else:
        game_rows = connection.execute("SELECT COUNT(*) AS count FROM games").fetchone()["count"]
    if artifact_zlib:
        artifact_rows = connection.execute(
            "SELECT COUNT(*) AS count FROM external_replay_artifacts WHERE parsed_payload_zlib IS NULL"
        ).fetchone()["count"]
    else:
        artifact_rows = connection.execute("SELECT COUNT(*) AS count FROM external_replay_artifacts").fetchone()["count"]
    if raw_compression:
        raw_rows = connection.execute(
            """
            SELECT COUNT(*) AS count
            FROM raw_log_archives
            WHERE COALESCE(compression, '') != ?
            """,
            (LOG_COMPRESSION,),
        ).fetchone()["count"]
    else:
        raw_rows = connection.execute("SELECT COUNT(*) AS count FROM raw_log_archives").fetchone()["count"]
    return {
        "game_rows_to_compress": int(game_rows or 0),
        "external_artifact_rows_to_compress": int(artifact_rows or 0),
        "raw_log_archives_to_compress": int(raw_rows or 0),
    }


def _apply_compression_plan(connection: sqlite3.Connection, store_path: Path) -> dict[str, Any]:
    _ensure_hot_storage_columns(connection)
    games = _compress_game_details(connection)
    artifacts = _compress_external_replay_payloads(connection)
    raw_logs = _compress_raw_log_archives(connection)
    _clear_removal_tables(connection)
    return {
        "compressed_game_rows": games["compressed_rows"],
        "verified_game_rows": games["verified_rows"],
        "game_json_bytes": games["json_bytes"],
        "game_zlib_bytes": games["zlib_bytes"],
        "compressed_external_artifact_rows": artifacts["compressed_rows"],
        "verified_external_artifact_rows": artifacts["verified_rows"],
        "external_artifact_json_bytes": artifacts["json_bytes"],
        "external_artifact_zlib_bytes": artifacts["zlib_bytes"],
        "compressed_raw_log_archives": raw_logs["compressed_rows"],
        "verified_raw_log_archives": raw_logs["verified_rows"],
        "raw_log_bytes": raw_logs["raw_bytes"],
        "raw_log_gzip_bytes": raw_logs["gzip_bytes"],
        "raw_content_paths_to_unlink": raw_logs["raw_content_paths_to_unlink"],
    }


def _compress_game_details(connection: sqlite3.Connection) -> dict[str, Any]:
    rows = connection.execute(
        """
        SELECT
            import_id,
            game_index,
            detail_json,
            detail_zlib,
            detail_sha256,
            detail_uncompressed_bytes
        FROM games
        """
    ).fetchall()
    compressed_rows = 0
    verified_rows = 0
    json_bytes = 0
    zlib_bytes = 0
    for row in rows:
        if row["detail_zlib"] is not None:
            raw = _stored_json_bytes(row, "detail_json", "detail_zlib", "detail_sha256")
            verified_rows += 1
            json_bytes += len(raw)
            zlib_bytes += len(bytes(row["detail_zlib"]))
            continue
        text = str(row["detail_json"] or STORED_JSON_MARKER)
        raw = text.encode("utf-8")
        blob = zlib.compress(raw, JSON_COMPRESSION_LEVEL)
        _verify_zlib_round_trip(blob, raw)
        digest = hashlib.sha256(raw).hexdigest()
        connection.execute(
            """
            UPDATE games
            SET
                detail_json = ?,
                detail_zlib = ?,
                detail_sha256 = ?,
                detail_uncompressed_bytes = ?
            WHERE import_id = ? AND game_index = ?
            """,
            (
                STORED_JSON_MARKER,
                blob,
                digest,
                len(raw),
                str(row["import_id"]),
                int(row["game_index"]),
            ),
        )
        compressed_rows += 1
        verified_rows += 1
        json_bytes += len(raw)
        zlib_bytes += len(blob)
    return {
        "compressed_rows": compressed_rows,
        "verified_rows": verified_rows,
        "json_bytes": json_bytes,
        "zlib_bytes": zlib_bytes,
    }


def _compress_external_replay_payloads(connection: sqlite3.Connection) -> dict[str, Any]:
    rows = connection.execute(
        """
        SELECT
            artifact_id,
            parsed_payload_json,
            parsed_payload_zlib,
            parsed_payload_sha256,
            parsed_payload_uncompressed_bytes
        FROM external_replay_artifacts
        """
    ).fetchall()
    compressed_rows = 0
    verified_rows = 0
    json_bytes = 0
    zlib_bytes = 0
    for row in rows:
        if row["parsed_payload_zlib"] is not None:
            raw = _stored_json_bytes(row, "parsed_payload_json", "parsed_payload_zlib", "parsed_payload_sha256")
            verified_rows += 1
            json_bytes += len(raw)
            zlib_bytes += len(bytes(row["parsed_payload_zlib"]))
            continue
        text = str(row["parsed_payload_json"] or STORED_JSON_MARKER)
        raw = text.encode("utf-8")
        blob = zlib.compress(raw, JSON_COMPRESSION_LEVEL)
        _verify_zlib_round_trip(blob, raw)
        digest = hashlib.sha256(raw).hexdigest()
        connection.execute(
            """
            UPDATE external_replay_artifacts
            SET
                parsed_payload_json = ?,
                parsed_payload_zlib = ?,
                parsed_payload_sha256 = ?,
                parsed_payload_uncompressed_bytes = ?
            WHERE artifact_id = ?
            """,
            (STORED_JSON_MARKER, blob, digest, len(raw), str(row["artifact_id"])),
        )
        compressed_rows += 1
        verified_rows += 1
        json_bytes += len(raw)
        zlib_bytes += len(blob)
    return {
        "compressed_rows": compressed_rows,
        "verified_rows": verified_rows,
        "json_bytes": json_bytes,
        "zlib_bytes": zlib_bytes,
    }


def _compress_raw_log_archives(connection: sqlite3.Connection) -> dict[str, Any]:
    rows = connection.execute(
        """
        SELECT
            archive_id,
            sha256,
            content_path,
            compression,
            file_size,
            uncompressed_size
        FROM raw_log_archives
        """
    ).fetchall()
    compressed_rows = 0
    verified_rows = 0
    raw_bytes = 0
    gzip_bytes = 0
    raw_content_paths_to_unlink: list[str] = []
    for row in rows:
        content_path = str(row["content_path"] or "")
        resolved = resolve_app_path(content_path)
        if not resolved.is_file():
            raise FileNotFoundError(f"Archived log content was not found: {resolved}")
        compression = str(row["compression"] or "").lower()
        if compression == LOG_COMPRESSION or resolved.name.endswith(".gz"):
            compressed = resolved.read_bytes()
            raw = gzip.decompress(compressed)
            _verify_raw_sha(row, raw, resolved)
            connection.execute(
                """
                UPDATE raw_log_archives
                SET compression = ?, uncompressed_size = ?, file_size = ?
                WHERE archive_id = ?
                """,
                (LOG_COMPRESSION, len(raw), len(raw), str(row["archive_id"])),
            )
            verified_rows += 1
            raw_bytes += len(raw)
            gzip_bytes += len(compressed)
            continue

        raw = resolved.read_bytes()
        _verify_raw_sha(row, raw, resolved)
        target = resolved.with_name(f"{resolved.name}.gz")
        compressed = gzip.compress(raw, compresslevel=6, mtime=0)
        if target.exists():
            existing = target.read_bytes()
            if gzip.decompress(existing) != raw:
                target = resolved.with_name(f"{resolved.stem}-{row['archive_id']}.log.gz")
            else:
                compressed = existing
        if not target.exists():
            tmp = target.with_name(f"{target.name}.tmp")
            tmp.write_bytes(compressed)
            if gzip.decompress(tmp.read_bytes()) != raw:
                tmp.unlink(missing_ok=True)
                raise OSError(f"Compressed archive verification failed: {target}")
            tmp.replace(target)
        connection.execute(
            """
            UPDATE raw_log_archives
            SET content_path = ?, compression = ?, uncompressed_size = ?, file_size = ?
            WHERE archive_id = ?
            """,
            (
                app_relative_path(target),
                LOG_COMPRESSION,
                len(raw),
                len(raw),
                str(row["archive_id"]),
            ),
        )
        compressed_rows += 1
        verified_rows += 1
        raw_bytes += len(raw)
        gzip_bytes += target.stat().st_size
        raw_content_paths_to_unlink.append(content_path)
    return {
        "compressed_rows": compressed_rows,
        "verified_rows": verified_rows,
        "raw_bytes": raw_bytes,
        "gzip_bytes": gzip_bytes,
        "raw_content_paths_to_unlink": raw_content_paths_to_unlink,
    }


def _build_compaction_plan(connection: sqlite3.Connection) -> dict[str, Any]:
    game_rows = connection.execute(
        """
        SELECT
            games.import_id,
            games.game_index,
            games.match_id,
            games.result,
            games.queue,
            games.max_turn,
            games.ranked_bo1_standard,
            games.detail_json,
            games.detail_zlib,
            games.detail_sha256,
            games.detail_uncompressed_bytes,
            imports.created_at,
            (
                SELECT COUNT(*)
                FROM external_replay_artifacts
                WHERE external_replay_artifacts.match_id = games.match_id
            ) AS external_artifact_count,
            COALESCE(games.detail_uncompressed_bytes, LENGTH(games.detail_json), 0) AS detail_bytes
        FROM games
        JOIN imports ON imports.import_id = games.import_id
        ORDER BY imports.created_at DESC, games.import_id DESC, games.game_index
        """
    ).fetchall()
    games_by_match: dict[str, list[sqlite3.Row]] = defaultdict(list)
    unkeyed_games: list[sqlite3.Row] = []
    for row in game_rows:
        match_id = str(row["match_id"] or "")
        if match_id:
            games_by_match[match_id].append(row)
        else:
            unkeyed_games.append(row)

    canonical_games: dict[str, sqlite3.Row] = {}
    duplicate_games: list[sqlite3.Row] = []
    for match_id, rows in games_by_match.items():
        if len(rows) == 1:
            canonical_games[match_id] = rows[0]
            continue
        canonical = max(rows, key=_game_score)
        canonical_games[match_id] = canonical
        duplicate_games.extend(
            row
            for row in rows
            if (row["import_id"], int(row["game_index"])) != (canonical["import_id"], int(canonical["game_index"]))
        )

    canonical_game_keys = {
        (str(row["import_id"]), int(row["game_index"]))
        for row in [*canonical_games.values(), *unkeyed_games]
    }
    duplicate_game_keys = {
        (str(row["import_id"]), int(row["game_index"]))
        for row in duplicate_games
    }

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
            privacy_notes,
            COALESCE(parsed_payload_uncompressed_bytes, LENGTH(parsed_payload_json), 0) AS parsed_payload_bytes,
            LENGTH(COALESCE(raw_text, '')) AS raw_text_bytes
        FROM external_replay_artifacts
        ORDER BY captured_at DESC, artifact_id DESC
        """
    ).fetchall()
    artifact_groups: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    artifact_relinks: list[dict[str, Any]] = []
    for row in artifact_rows:
        match_id = str(row["match_id"] or "")
        source_url = str(row["source_url"] or "")
        if match_id and source_url:
            artifact_groups[(match_id, source_url)].append(row)
    canonical_artifact_ids: set[str] = set()
    duplicate_artifacts: list[dict[str, Any]] = []
    for rows in artifact_groups.values():
        canonical = max(rows, key=_artifact_score)
        canonical_artifact_ids.add(str(canonical["artifact_id"]))
        for row in rows:
            if str(row["artifact_id"]) == str(canonical["artifact_id"]):
                continue
            duplicate_artifacts.append({"row": row, "canonical": canonical})

    for row in artifact_rows:
        artifact_id = str(row["artifact_id"])
        if any(artifact_id == str(item["row"]["artifact_id"]) for item in duplicate_artifacts):
            continue
        match_id = str(row["match_id"] or "")
        canonical_game = canonical_games.get(match_id)
        if canonical_game is None:
            continue
        target = (str(canonical_game["import_id"]), int(canonical_game["game_index"]))
        current = (str(row["import_id"]), int(row["game_index"]) if row["game_index"] is not None else None)
        if current != target:
            artifact_relinks.append(
                {
                    "artifact_id": artifact_id,
                    "target_import_id": target[0],
                    "target_game_index": target[1],
                }
            )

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
    active_games_by_import: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in game_rows:
        key = (str(row["import_id"]), int(row["game_index"]))
        if key not in duplicate_game_keys:
            active_games_by_import[str(row["import_id"])].append(row)
    imports_to_archive: list[sqlite3.Row] = []
    imports_to_delete: list[sqlite3.Row] = []
    imports_to_update: list[dict[str, Any]] = []
    duplicate_import_ids = {str(row["import_id"]) for row in duplicate_games}
    for row in import_rows:
        import_id = str(row["import_id"])
        active_games = sorted(active_games_by_import.get(import_id, []), key=lambda game: int(game["game_index"]))
        if import_id in duplicate_import_ids or int(row["game_count"] or 0) != len(active_games):
            imports_to_archive.append(row)
        if import_id in duplicate_import_ids and not active_games:
            imports_to_delete.append(row)
            continue
        if int(row["game_count"] or 0) != len(active_games):
            imports_to_update.append({"row": row, "active_games": active_games})

    raw_plan = _raw_archive_compaction_plan(connection)
    duplicate_game_bytes = sum(int(row["detail_bytes"] or 0) for row in duplicate_games)
    duplicate_artifact_bytes = sum(int(item["row"]["parsed_payload_bytes"] or 0) for item in duplicate_artifacts)
    summary = {
        "game_rows_before": len(game_rows),
        "distinct_match_ids": len(games_by_match),
        "canonical_game_rows": len(canonical_game_keys),
        "duplicate_game_rows": len(duplicate_games),
        "duplicate_game_detail_bytes": duplicate_game_bytes,
        "external_artifact_rows_before": len(artifact_rows),
        "duplicate_external_artifact_rows": len(duplicate_artifacts),
        "duplicate_external_artifact_payload_bytes": duplicate_artifact_bytes,
        "external_artifact_relinks": len(artifact_relinks),
        "import_rows_before": len(import_rows),
        "import_rows_to_archive": len({str(row["import_id"]) for row in imports_to_archive}),
        "import_rows_to_delete": len(imports_to_delete),
        "import_rows_to_update": len(imports_to_update),
        "raw_archive_rows_to_repoint": len(raw_plan["updates"]),
        "raw_archive_duplicate_content_bytes": raw_plan["duplicate_content_bytes"],
    }
    return {
        "summary": summary,
        "canonical_games": canonical_games,
        "duplicate_games": duplicate_games,
        "canonical_game_keys": canonical_game_keys,
        "duplicate_game_keys": duplicate_game_keys,
        "duplicate_artifacts": duplicate_artifacts,
        "artifact_relinks": artifact_relinks,
        "imports_to_archive": imports_to_archive,
        "imports_to_delete": imports_to_delete,
        "imports_to_update": imports_to_update,
        "raw_archive": raw_plan,
    }


def _game_score(row: sqlite3.Row) -> tuple[Any, ...]:
    return (
        int(row["external_artifact_count"] or 0),
        int(row["detail_bytes"] or 0),
        str(row["created_at"] or ""),
        str(row["import_id"] or ""),
        int(row["game_index"] or 0),
    )


def _artifact_score(row: sqlite3.Row) -> tuple[Any, ...]:
    return (
        int(row["parsed_payload_bytes"] or 0),
        int(row["raw_text_bytes"] or 0),
        str(row["captured_at"] or ""),
        str(row["artifact_id"] or ""),
    )


def _raw_archive_compaction_plan(connection: sqlite3.Connection) -> dict[str, Any]:
    rows = connection.execute(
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
        ORDER BY captured_at DESC, archive_id DESC
        """
    ).fetchall()
    by_sha: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        sha = str(row["sha256"] or "")
        if sha:
            by_sha[sha].append(row)
    updates: list[dict[str, Any]] = []
    duplicate_bytes = 0
    for sha_rows in by_sha.values():
        if len(sha_rows) < 2:
            continue
        canonical = max(sha_rows, key=_raw_archive_score)
        canonical_path = str(canonical["content_path"] or "")
        for row in sha_rows:
            current_path = str(row["content_path"] or "")
            if str(row["archive_id"]) == str(canonical["archive_id"]) or current_path == canonical_path:
                continue
            duplicate_bytes += int(row["file_size"] or 0)
            updates.append(
                {
                    "archive_id": str(row["archive_id"]),
                    "old_content_path": current_path,
                    "new_content_path": canonical_path,
                    "new_compression": canonical["compression"],
                    "new_uncompressed_size": canonical["uncompressed_size"],
                    "canonical_archive_id": str(canonical["archive_id"]),
                }
            )
    return {"updates": updates, "duplicate_content_bytes": duplicate_bytes}


def _raw_archive_score(row: sqlite3.Row) -> tuple[Any, ...]:
    content_path = str(row["content_path"] or "")
    exists = resolve_app_path(content_path).exists() if content_path else False
    return (
        1 if exists else 0,
        str(row["captured_at"] or ""),
        str(row["archive_id"] or ""),
    )


def _apply_compaction_plan(connection: sqlite3.Connection, plan: dict[str, Any]) -> dict[str, Any]:
    now = _utc_now()
    _clear_removal_tables(connection)
    archived_imports = 0
    for row in _unique_rows(plan["imports_to_archive"], "import_id"):
        if _archive_import_row(connection, row, archived_at=now):
            archived_imports += 1

    archived_games = 0
    for row in plan["duplicate_games"]:
        canonical = plan["canonical_games"].get(str(row["match_id"] or ""))
        if canonical is not None and _archive_game_row(connection, row, canonical, archived_at=now):
            archived_games += 1

    archived_artifacts = 0
    for item in plan["duplicate_artifacts"]:
        if _archive_artifact_row(connection, item["row"], item["canonical"], archived_at=now):
            archived_artifacts += 1

    for relink in plan["artifact_relinks"]:
        connection.execute(
            """
            UPDATE external_replay_artifacts
            SET import_id = ?, game_index = ?
            WHERE artifact_id = ?
            """,
            (relink["target_import_id"], relink["target_game_index"], relink["artifact_id"]),
        )

    for item in plan["duplicate_artifacts"]:
        connection.execute(
            "DELETE FROM external_replay_artifacts WHERE artifact_id = ?",
            (str(item["row"]["artifact_id"]),),
        )

    for row in plan["duplicate_games"]:
        connection.execute(
            "DELETE FROM games WHERE import_id = ? AND game_index = ?",
            (str(row["import_id"]), int(row["game_index"])),
        )

    for update in plan["imports_to_update"]:
        row = update["row"]
        active_games = update["active_games"]
        payload = _json_loads(str(row["payload_json"] or "{}"))
        if not isinstance(payload, dict):
            payload = {}
        payload["games"] = [_game_summary_from_game_row(game) for game in active_games]
        payload["duplicate_game_count"] = int(payload.get("duplicate_game_count") or 0) + _duplicate_count_for_import(
            plan["duplicate_games"],
            str(row["import_id"]),
        )
        payload["compacted_at"] = now
        connection.execute(
            """
            UPDATE imports
            SET game_count = ?, payload_json = ?
            WHERE import_id = ?
            """,
            (len(active_games), _json_dumps(payload), str(row["import_id"])),
        )

    for row in plan["imports_to_delete"]:
        connection.execute("DELETE FROM imports WHERE import_id = ?", (str(row["import_id"]),))

    raw_paths_to_unlink: list[str] = []
    for update in plan["raw_archive"]["updates"]:
        connection.execute(
            """
            UPDATE raw_log_archives
            SET content_path = ?, compression = ?, uncompressed_size = ?
            WHERE archive_id = ?
            """,
            (
                update["new_content_path"],
                update.get("new_compression"),
                update.get("new_uncompressed_size"),
                update["archive_id"],
            ),
        )
        raw_paths_to_unlink.append(update["old_content_path"])

    return {
        "archived_import_rows": archived_imports,
        "archived_game_rows": archived_games,
        "archived_external_artifact_rows": archived_artifacts,
        "deleted_game_rows": len(plan["duplicate_games"]),
        "deleted_external_artifact_rows": len(plan["duplicate_artifacts"]),
        "deleted_import_rows": len(plan["imports_to_delete"]),
        "updated_import_rows": len(plan["imports_to_update"]),
        "relinked_external_artifact_rows": len(plan["artifact_relinks"]),
        "repointed_raw_archive_rows": len(plan["raw_archive"]["updates"]),
        "raw_content_paths_to_unlink": raw_paths_to_unlink,
    }


def _ensure_compaction_tables(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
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


def _archive_import_row(connection: sqlite3.Connection, row: sqlite3.Row, *, archived_at: str) -> bool:
    payload_json = str(row["payload_json"] or "{}")
    digest = _sha256_text(payload_json)
    archive_id = f"import:{row['import_id']}:{digest[:16]}"
    before = connection.total_changes
    connection.execute(
        """
        INSERT OR IGNORE INTO compacted_import_archives(
            archive_id,
            original_import_id,
            archived_at,
            reason,
            original_created_at,
            source_path,
            entries,
            json_entries,
            detailed_logs,
            card_records,
            game_count,
            payload_sha256,
            payload_bytes,
            payload_zlib
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            archive_id,
            str(row["import_id"]),
            archived_at,
            "active import payload rewritten or removed during lossless compaction",
            str(row["created_at"]),
            row["source_path"],
            int(row["entries"] or 0),
            int(row["json_entries"] or 0),
            str(row["detailed_logs"] or ""),
            row["card_records"],
            int(row["game_count"] or 0),
            digest,
            len(payload_json.encode("utf-8")),
            _zlib_text(payload_json),
        ),
    )
    return connection.total_changes > before


def _archive_game_row(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    canonical: sqlite3.Row,
    *,
    archived_at: str,
) -> bool:
    detail_json = _stored_json_text(row, "detail_json", "detail_zlib", "detail_sha256")
    digest = _sha256_text(detail_json)
    archive_id = f"game:{row['import_id']}:{int(row['game_index'])}:{digest[:16]}"
    before = connection.total_changes
    connection.execute(
        """
        INSERT OR IGNORE INTO compacted_game_archives(
            archive_id,
            original_import_id,
            original_game_index,
            match_id,
            canonical_import_id,
            canonical_game_index,
            archived_at,
            reason,
            result,
            queue,
            max_turn,
            ranked_bo1_standard,
            detail_sha256,
            detail_bytes,
            detail_zlib
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            archive_id,
            str(row["import_id"]),
            int(row["game_index"]),
            str(row["match_id"]),
            str(canonical["import_id"]),
            int(canonical["game_index"]),
            archived_at,
            "duplicate match_id superseded by canonical game row",
            row["result"],
            row["queue"],
            row["max_turn"],
            row["ranked_bo1_standard"],
            digest,
            len(detail_json.encode("utf-8")),
            _zlib_text(detail_json),
        ),
    )
    return connection.total_changes > before


def _archive_artifact_row(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    canonical: sqlite3.Row,
    *,
    archived_at: str,
) -> bool:
    artifact_json = _json_dumps(
        {
            "artifact_id": row["artifact_id"],
            "import_id": row["import_id"],
            "game_index": row["game_index"],
            "match_id": row["match_id"],
            "source_type": row["source_type"],
            "source_url": row["source_url"],
            "captured_at": row["captured_at"],
            "raw_text": row["raw_text"],
            "file_path": row["file_path"],
            "parsed_payload_json": _stored_json_text(
                row,
                "parsed_payload_json",
                "parsed_payload_zlib",
                "parsed_payload_sha256",
            ),
            "confidence": row["confidence"],
            "privacy_notes": row["privacy_notes"],
        }
    )
    digest = _sha256_text(artifact_json)
    archive_id = f"artifact:{row['artifact_id']}:{digest[:16]}"
    before = connection.total_changes
    connection.execute(
        """
        INSERT OR IGNORE INTO compacted_external_replay_artifact_archives(
            archive_id,
            original_artifact_id,
            original_import_id,
            original_game_index,
            match_id,
            canonical_artifact_id,
            canonical_import_id,
            canonical_game_index,
            source_type,
            source_url,
            captured_at,
            archived_at,
            reason,
            payload_sha256,
            payload_bytes,
            artifact_zlib
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            archive_id,
            str(row["artifact_id"]),
            str(row["import_id"]),
            row["game_index"],
            row["match_id"],
            str(canonical["artifact_id"]),
            str(canonical["import_id"]),
            canonical["game_index"],
            str(row["source_type"]),
            row["source_url"],
            str(row["captured_at"]),
            archived_at,
            "duplicate external replay artifact superseded by canonical artifact row",
            digest,
            len(artifact_json.encode("utf-8")),
            _zlib_text(artifact_json),
        ),
    )
    return connection.total_changes > before


def _unique_rows(rows: list[sqlite3.Row], key: str) -> list[sqlite3.Row]:
    seen: set[str] = set()
    result: list[sqlite3.Row] = []
    for row in rows:
        value = str(row[key])
        if value in seen:
            continue
        seen.add(value)
        result.append(row)
    return result


def _duplicate_count_for_import(rows: list[sqlite3.Row], import_id: str) -> int:
    return sum(1 for row in rows if str(row["import_id"]) == import_id)


def _game_summary_from_detail_json(detail_json: str) -> dict[str, Any]:
    detail = _json_loads(detail_json)
    if isinstance(detail, dict) and isinstance(detail.get("game"), dict):
        return detail["game"]
    return {}


def _game_summary_from_game_row(row: sqlite3.Row) -> dict[str, Any]:
    detail_json = _stored_json_text(row, "detail_json", "detail_zlib", "detail_sha256")
    return _game_summary_from_detail_json(detail_json)


def _clear_removal_tables(connection: sqlite3.Connection) -> None:
    for table in (
        "removal_deck_appearances",
        "removal_meta_cards",
        "removal_game_events",
        "removal_cards",
        "removal_analytics_runs",
    ):
        connection.execute(f"DELETE FROM {table}")


def _ensure_hot_storage_columns(connection: sqlite3.Connection) -> None:
    _ensure_column(connection, "games", "detail_zlib", "BLOB")
    _ensure_column(connection, "games", "detail_sha256", "TEXT")
    _ensure_column(connection, "games", "detail_uncompressed_bytes", "INTEGER")
    _ensure_column(connection, "external_replay_artifacts", "parsed_payload_zlib", "BLOB")
    _ensure_column(connection, "external_replay_artifacts", "parsed_payload_sha256", "TEXT")
    _ensure_column(connection, "external_replay_artifacts", "parsed_payload_uncompressed_bytes", "INTEGER")
    _ensure_column(connection, "raw_log_archives", "compression", "TEXT")
    _ensure_column(connection, "raw_log_archives", "uncompressed_size", "INTEGER")


def _ensure_column(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    declaration: str,
) -> None:
    if not _has_column(connection, table, column):
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


def _has_column(connection: sqlite3.Connection, table: str, column: str) -> bool:
    if not _table_exists(connection, table):
        return False
    return column in {str(row["name"]) for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        is not None
    )


def _stored_json_text(
    row: sqlite3.Row,
    text_column: str,
    blob_column: str,
    sha_column: str,
) -> str:
    return _stored_json_bytes(row, text_column, blob_column, sha_column).decode("utf-8")


def _stored_json_bytes(
    row: sqlite3.Row,
    text_column: str,
    blob_column: str,
    sha_column: str,
) -> bytes:
    blob = _row_value(row, blob_column)
    if blob is None:
        return str(_row_value(row, text_column, STORED_JSON_MARKER) or STORED_JSON_MARKER).encode("utf-8")
    raw = zlib.decompress(bytes(blob))
    expected_sha = str(_row_value(row, sha_column, "") or "")
    if expected_sha:
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != expected_sha:
            raise ValueError(f"Stored JSON checksum mismatch for {blob_column}.")
    return raw


def _row_value(row: sqlite3.Row, key: str, default: Any = None) -> Any:
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def _verify_zlib_round_trip(blob: bytes, raw: bytes) -> None:
    if zlib.decompress(blob) != raw:
        raise OSError("Compressed JSON verification failed.")


def _verify_raw_sha(row: sqlite3.Row, raw: bytes, path: Path) -> None:
    expected_sha = str(row["sha256"] or "")
    if not expected_sha:
        return
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected_sha:
        raise OSError(f"Archived log checksum mismatch: {path}")


def _unlink_unreferenced_raw_content(store_path: Path, content_paths: list[str]) -> None:
    if not content_paths:
        return
    unique_paths = sorted({path for path in content_paths if path})
    with _connection(store_path) as connection:
        placeholders = ", ".join("?" for _ in unique_paths)
        rows = connection.execute(
            f"""
            SELECT content_path, COUNT(*) AS count
            FROM raw_log_archives
            WHERE content_path IN ({placeholders})
            GROUP BY content_path
            """,
            unique_paths,
        ).fetchall()
    references = {str(row["content_path"]): int(row["count"] or 0) for row in rows}
    for content_path in unique_paths:
        if int(references.get(content_path) or 0) > 0:
            continue
        resolved = resolve_app_path(content_path)
        try:
            archive_root = (store_path.parent / "raw-logs").resolve()
            resolved = resolved.resolve()
            resolved.relative_to(archive_root)
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            try:
                resolved.unlink()
            except OSError:
                continue


def _store_stats(path: Path) -> dict[str, Any]:
    with _connection(path) as connection:
        table_counts = {
            table: _table_count(connection, table)
            for table in (
                "imports",
                "games",
                "external_replay_artifacts",
                "raw_log_archives",
                "llm_exports",
                "compacted_import_archives",
                "compacted_game_archives",
                "compacted_external_replay_artifact_archives",
            )
        }
        if _has_column(connection, "games", "detail_uncompressed_bytes"):
            detail_bytes = connection.execute(
                "SELECT COALESCE(SUM(COALESCE(detail_uncompressed_bytes, LENGTH(detail_json))), 0) AS bytes FROM games"
            ).fetchone()["bytes"]
        else:
            detail_bytes = connection.execute(
                "SELECT COALESCE(SUM(LENGTH(detail_json)), 0) AS bytes FROM games"
            ).fetchone()["bytes"]
        if _has_column(connection, "games", "detail_zlib"):
            detail_zlib_bytes = connection.execute(
                "SELECT COALESCE(SUM(LENGTH(detail_zlib)), 0) AS bytes FROM games"
            ).fetchone()["bytes"]
        else:
            detail_zlib_bytes = 0
        detail_text_bytes = connection.execute(
            "SELECT COALESCE(SUM(LENGTH(detail_json)), 0) AS bytes FROM games"
        ).fetchone()["bytes"]
        if _has_column(connection, "external_replay_artifacts", "parsed_payload_uncompressed_bytes"):
            artifact_bytes = connection.execute(
                """
                SELECT COALESCE(SUM(COALESCE(parsed_payload_uncompressed_bytes, LENGTH(parsed_payload_json))), 0) AS bytes
                FROM external_replay_artifacts
                """
            ).fetchone()["bytes"]
        else:
            artifact_bytes = connection.execute(
                "SELECT COALESCE(SUM(LENGTH(parsed_payload_json)), 0) AS bytes FROM external_replay_artifacts"
            ).fetchone()["bytes"]
        if _has_column(connection, "external_replay_artifacts", "parsed_payload_zlib"):
            artifact_zlib_bytes = connection.execute(
                "SELECT COALESCE(SUM(LENGTH(parsed_payload_zlib)), 0) AS bytes FROM external_replay_artifacts"
            ).fetchone()["bytes"]
        else:
            artifact_zlib_bytes = 0
        artifact_text_bytes = connection.execute(
            "SELECT COALESCE(SUM(LENGTH(parsed_payload_json)), 0) AS bytes FROM external_replay_artifacts"
        ).fetchone()["bytes"]
        raw_log_disk_bytes = _raw_log_disk_bytes(connection)
        page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
        freelist_count = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
    return {
        "file_bytes": path.stat().st_size,
        "page_bytes": page_count * page_size,
        "free_bytes": freelist_count * page_size,
        "table_counts": table_counts,
        "game_detail_json_bytes": int(detail_bytes or 0),
        "game_detail_text_bytes": int(detail_text_bytes or 0),
        "game_detail_zlib_bytes": int(detail_zlib_bytes or 0),
        "external_artifact_payload_json_bytes": int(artifact_bytes or 0),
        "external_artifact_payload_text_bytes": int(artifact_text_bytes or 0),
        "external_artifact_payload_zlib_bytes": int(artifact_zlib_bytes or 0),
        "raw_log_disk_bytes": int(raw_log_disk_bytes or 0),
    }


def _table_count(connection: sqlite3.Connection, table: str) -> int:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if exists is None:
        return 0
    return int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _raw_log_disk_bytes(connection: sqlite3.Connection) -> int:
    if not _table_exists(connection, "raw_log_archives"):
        return 0
    rows = connection.execute("SELECT DISTINCT content_path FROM raw_log_archives").fetchall()
    total = 0
    for row in rows:
        content_path = str(row["content_path"] or "")
        if not content_path:
            continue
        path = resolve_app_path(content_path)
        if path.is_file():
            total += path.stat().st_size
    return total


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _zlib_text(value: str) -> bytes:
    return zlib.compress(value.encode("utf-8"), level=9)


def _json_loads(value: str) -> Any:
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return None


def _json_dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
