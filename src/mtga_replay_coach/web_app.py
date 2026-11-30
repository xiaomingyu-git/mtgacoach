from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
import webbrowser
import zipfile
from collections import OrderedDict
from socketserver import ThreadingMixIn
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from wsgiref.simple_server import WSGIServer, make_server
from wsgiref.types import StartResponse, WSGIApplication, WSGIEnvironment

from mtga_replay_coach.archiver import archive_existing_logs, read_archived_log_text
from mtga_replay_coach.card_catalog import (
    CardCatalog,
    CardCatalogError,
    build_card_catalog,
    default_card_source,
    local_card_source_signature,
)
from mtga_replay_coach.coach_packet import (
    coach_packet_bundle_payload,
    coach_packet_export_payload,
    coach_packet_preview_payload,
)
from mtga_replay_coach.knowledge import (
    KnowledgeError,
    meta_snapshot_status,
    parse_meta_snapshot_text,
    refresh_default_meta_snapshot,
    save_meta_snapshot,
)
from mtga_replay_coach.log_parser import (
    ArenaLogParser,
    GameSummary,
    ParsedLog,
    default_log_paths,
    newest_games_first,
)
from mtga_replay_coach.meta_match import meta_match_context
from mtga_replay_coach.paths import (
    DEFAULT_CACHE_DIR,
    DEFAULT_CARD_DB_PATH,
    DEFAULT_DATA_DIR,
    app_relative_path,
    resolve_app_path,
)
from mtga_replay_coach.privacy import privacy_preview_payload
from mtga_replay_coach.reporting import report_export_payload, validation_report_export_payload
from mtga_replay_coach.removal_analytics import (
    rebuild_removal_analytics,
    removal_card_detail,
    removal_coach_packet_snapshot,
    removal_payload,
)
from mtga_replay_coach.serializers import (
    compact_review_payload,
    game_detail_payload,
    game_summary_payload,
    snapshot_payload,
)
from mtga_replay_coach.storage import SCHEMA_VERSION, ReviewStore, validate_database
from mtga_replay_coach.untapped import (
    UntappedReplayError,
    default_untapped_companion_log_paths,
    discover_untapped_companion_replays,
    fetch_untapped_replay_payload,
    untapped_deck_payloads,
    untapped_log_text,
    untapped_payload_summary,
)
from mtga_replay_coach.validation import validation_report_payload
from mtga_replay_coach.versioning import (
    PARSER_CONTRACT_VERSION,
    game_provenance,
)


def _path_modified_time_ns(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _package_modified_time_ns(path: Path) -> int | None:
    modified_times = [
        modified_time
        for source_path in path.rglob("*.py")
        if (modified_time := _path_modified_time_ns(source_path)) is not None
    ]
    return max(modified_times) if modified_times else None


APP_RUNTIME_STARTED_AT = datetime.now(timezone.utc).isoformat()
APP_RUNTIME_SOURCE_PATH = Path(__file__).resolve()
APP_RUNTIME_PACKAGE_PATH = APP_RUNTIME_SOURCE_PATH.parent
APP_RUNTIME_SOURCE_MODIFIED_TIME_NS_AT_START = _path_modified_time_ns(APP_RUNTIME_SOURCE_PATH)
APP_RUNTIME_PACKAGE_MODIFIED_TIME_NS_AT_START = _package_modified_time_ns(APP_RUNTIME_PACKAGE_PATH)
MAX_ACTIVE_IMPORT_SESSIONS = 8
MAX_CARD_CATALOG_CACHE_ENTRIES = 3
_CARD_CATALOG_CACHE: OrderedDict[tuple[str, int, int], CardCatalog] = OrderedDict()
_CARD_CATALOG_FINGERPRINT_CACHE: OrderedDict[tuple[str, int, int], str] = OrderedDict()
_CARD_CATALOG_CACHE_LOCK = threading.RLock()


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def _safe_backup_member(member: str) -> str:
    normalized = member.replace("\\", "/").lstrip("/")
    if not normalized or normalized.endswith("/") or ".." in Path(normalized).parts:
        raise AppError(f"Backup zip contains an unsafe path: {member}")
    return normalized


def _validated_backup_manifest(zip_path: Path) -> dict[str, Any]:
    try:
        with zipfile.ZipFile(zip_path, mode="r") as archive:
            bad_member = archive.testzip()
            if bad_member:
                raise AppError(f"Backup CRC verification failed for {bad_member}.")
            names: set[str] = set()
            duplicate_names: set[str] = set()
            backup_manifest_infos: list[zipfile.ZipInfo] = []
            season_manifest_infos: list[zipfile.ZipInfo] = []
            for info in archive.infolist():
                if info.is_dir():
                    continue
                member = _safe_backup_member(info.filename)
                if member in names:
                    duplicate_names.add(member)
                names.add(member)
                if member == "backup-manifest.json":
                    backup_manifest_infos.append(info)
                elif member == "season-reset-manifest.json":
                    season_manifest_infos.append(info)
            manifest_infos = backup_manifest_infos or season_manifest_infos
            if not manifest_infos:
                raise AppError("Backup manifest is missing.")
            with archive.open(manifest_infos[-1]) as source:
                manifest = json.loads(source.read().decode("utf-8"))
    except (zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError(f"Backup zip is invalid: {exc}") from exc
    if not isinstance(manifest, dict):
        raise AppError("Backup manifest is invalid.")
    schema = str(manifest.get("schema") or "")
    if schema not in {
        "replaycoach.backup.v1",
        "replaycoach.backup.v2",
        "replaycoach.backup.v3",
        "replaycoach.season_reset_backup.v1",
    }:
        raise AppError(f"Unsupported backup schema: {schema or 'missing'}.")
    payload_duplicates = duplicate_names - {
        "backup-manifest.json",
        "season-reset-manifest.json",
    }
    if payload_duplicates or (schema == "replaycoach.backup.v3" and duplicate_names):
        duplicate = sorted(payload_duplicates or duplicate_names)[0]
        raise AppError(f"Backup zip contains duplicate member {duplicate}.")
    if schema == "replaycoach.backup.v3":
        files = manifest.get("files")
        if not isinstance(files, list) or not files:
            raise AppError("Backup v3 manifest does not contain file hashes.")
        expected = {
            _safe_backup_member(str(item.get("path") or ""))
            for item in files
            if isinstance(item, dict)
        }
        payload_names = {
            name
            for name in names
            if name not in {"backup-manifest.json", "season-reset-manifest.json"}
            and not name.startswith("backups/")
            and not name.startswith("season-backups/")
        }
        if expected != payload_names:
            raise AppError("Backup v3 contents do not match its manifest.")
    return manifest


def _validate_staged_backup_hashes(
    manifest: dict[str, Any],
    staged_data: Path,
    staged_cache: Path,
) -> None:
    if str(manifest.get("schema") or "") != "replaycoach.backup.v3":
        return
    for item in manifest.get("files") or []:
        if not isinstance(item, dict):
            raise AppError("Backup v3 contains an invalid file manifest row.")
        member = _safe_backup_member(str(item.get("path") or ""))
        if member.startswith("app-cache/"):
            relative = member[len("app-cache/") :]
            target = staged_cache / relative
        else:
            target = staged_data / member
        if not target.is_file():
            raise AppError(f"Backup file is missing after staging: {member}")
        if target.stat().st_size != int(item.get("size_bytes") or -1):
            raise AppError(f"Backup file size does not match its manifest: {member}")
        if _sha256_file(target) != str(item.get("sha256") or ""):
            raise AppError(f"Backup file hash does not match its manifest: {member}")


@dataclass
class ImportSession:
    path: str
    paths: list[str]
    archives: list[dict[str, Any]]
    companion_archives: list[dict[str, Any]]
    entries: int
    json_entries: int
    detailed_logs: str
    games: list[GameSummary]
    duplicate_games: list[dict[str, Any]]
    card_records: int | None
    redact_names: bool
    validation_report: dict[str, Any]
    untapped_replay_discovery: dict[str, Any]
    game_provenance: dict[str, Any]
    persisted: bool = False


class AppError(Exception):
    def __init__(self, message: str, status: str = "400 Bad Request") -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class ReplayCoachApp:
    def __init__(
        self,
        store: ReviewStore | None = None,
    ) -> None:
        self.sessions: OrderedDict[str, ImportSession] = OrderedDict()
        self._session_lock = threading.RLock()
        # The threaded server keeps reads responsive while a packet or import is
        # being assembled, but state-changing requests must remain transactional.
        # A re-entrant lock also covers the small number of mutation handlers that
        # call another mutation handler internally.
        self._mutation_lock = threading.RLock()
        self.store = store or ReviewStore()
        self.archive_dir = self.store.path.parent / "raw-logs"
        self.export_dir = self.store.path.parent / "exports"
        self.cache_dir = (
            DEFAULT_CACHE_DIR
            if self.store.path.parent.resolve() == DEFAULT_DATA_DIR.resolve()
            else self.store.path.parent / "cache"
        )

    def _remember_session(self, import_id: str, session: ImportSession) -> None:
        with self._session_lock:
            self.sessions[import_id] = session
            self.sessions.move_to_end(import_id)
            while len(self.sessions) > MAX_ACTIVE_IMPORT_SESSIONS:
                self.sessions.popitem(last=False)

    def _get_session(self, import_id: str) -> ImportSession | None:
        with self._session_lock:
            session = self.sessions.get(import_id)
            if session is not None:
                self.sessions.move_to_end(import_id)
            return session

    def __call__(self, environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        method = environ.get("REQUEST_METHOD", "GET").upper()
        path = environ.get("PATH_INFO", "/")
        if method in {"POST", "PUT", "PATCH", "DELETE"} and not environ.get(
            "replaycoach.mutation_lock_held"
        ):
            environ["replaycoach.mutation_lock_held"] = True
            with self._mutation_lock:
                return self(environ, start_response)
        try:
            if method == "GET" and path == "/":
                return _text_response(start_response, INDEX_HTML, content_type="text/html")
            if method == "GET" and path in {"/classic", "/classic/", "/legacy", "/legacy/"}:
                return _text_response(start_response, LEGACY_INDEX_HTML, content_type="text/html")
            if method == "GET" and path == "/app.js":
                return _text_response(start_response, APP_JS, content_type="application/javascript")
            if method == "GET" and path in {"/legacy-app.js", "/legacy/app.js"}:
                return _text_response(start_response, LEGACY_APP_JS, content_type="application/javascript")
            if method == "GET" and path == "/styles.css":
                return _text_response(start_response, STYLES_CSS, content_type="text/css")
            if method == "GET" and path in {"/legacy-styles.css", "/legacy/styles.css"}:
                return _text_response(start_response, LEGACY_STYLES_CSS, content_type="text/css")
            if method == "GET" and path == "/api/runtime":
                return _json_response(start_response, _runtime_payload())
            if method == "GET" and path == "/api/setup":
                return _json_response(start_response, self._setup_payload())
            if method == "GET" and path == "/api/readiness":
                return _json_response(
                    start_response,
                    self._readiness_payload(scan_logs=_query_bool(environ, "scan_logs", False)),
                )
            if method == "POST" and path == "/api/card-db":
                return _json_response(start_response, self._build_default_card_db())
            if method == "GET" and path == "/api/log-archives":
                return _json_response(
                    start_response,
                    self._archive_payload(),
                )
            if method == "POST" and path == "/api/log-archives":
                return _json_response(
                    start_response,
                    self._archive_logs(_read_json(environ)),
                )
            if method == "DELETE" and path == "/api/log-archives":
                return _json_response(
                    start_response,
                    self._delete_archives(_read_json(environ)),
                )
            if method == "GET" and path == "/api/exports":
                return _json_response(start_response, self._export_payload())
            if method == "DELETE" and path == "/api/exports":
                return _json_response(start_response, self._delete_exports(_read_json(environ)))
            if method == "GET" and path.endswith("/file") and path.startswith("/api/exports/"):
                return self._export_binary_response(path, start_response)
            if method == "GET" and path.startswith("/api/exports/"):
                return _json_response(start_response, self._export_download_path(path))
            if method == "GET" and path in {"/api/season-backups", "/api/backups"}:
                return _json_response(start_response, self._season_backups_payload())
            if method == "POST" and path in {"/api/season-backups", "/api/backups"}:
                payload = _read_json(environ)
                if str(payload.get("action") or "").lower() in {"import", "restore"}:
                    return _json_response(start_response, self._import_season_backup(payload))
                return _json_response(start_response, self._create_season_backup(payload))
            if method == "DELETE" and path in {"/api/season-backups", "/api/backups"}:
                return _json_response(start_response, self._delete_season_backups(_read_json(environ)))
            if method == "POST" and path == "/api/season-reset":
                return _json_response(start_response, self._manual_season_reset(_read_json(environ)))
            if method == "GET" and path == "/api/default-paths":
                return _json_response(start_response, {"paths": _default_paths_payload()})
            if method == "GET" and path == "/api/reviews":
                return _json_response(start_response, {"reviews": self.store.list_imports()})
            if method == "GET" and path == "/api/library":
                return _json_response(start_response, self._game_library_payload(environ))
            if method == "GET" and path.startswith("/api/library/"):
                return _json_response(start_response, self._read_game_library_path(path))
            if method == "POST" and path == "/api/library/reprocess":
                return _json_response(start_response, self._reprocess_game(_read_json(environ)))
            if method == "DELETE" and path.startswith("/api/reviews/"):
                return _json_response(start_response, self._delete_review_path(path))
            if method == "GET" and path == "/api/meta":
                return _json_response(start_response, self._meta_payload())
            if method == "POST" and path == "/api/meta":
                return _json_response(start_response, self._save_meta(_read_json(environ)))
            if method == "GET" and path == "/api/removal":
                return _json_response(start_response, self._removal_payload(environ))
            if method == "POST" and path == "/api/removal/rebuild":
                return _json_response(start_response, self._rebuild_removal(_read_json(environ)))
            if method == "GET" and path.startswith("/api/removal/cards/"):
                return _json_response(start_response, self._removal_card_path(path, environ))
            if method == "POST" and path == "/api/context/refresh-stale":
                return _json_response(start_response, self._refresh_stale_context(_read_json(environ)))
            if method == "GET" and path.startswith("/api/reviews/"):
                return _json_response(start_response, self._read_review_path(path, environ))
            if method == "POST" and path == "/api/imports":
                return _json_response(start_response, self._create_import(_read_json(environ)))
            if method in {"GET", "POST"} and path.startswith("/api/imports/"):
                request_payload = _read_json(environ) if method == "POST" else {}
                return _json_response(
                    start_response,
                    self._read_import_path(path, environ, method, request_payload),
                )
            raise AppError("Route not found.", status="404 Not Found")
        except AppError as exc:
            return _json_response(
                start_response,
                {"error": exc.message},
                status=exc.status,
            )
        except Exception as exc:  # pragma: no cover - defensive boundary for the server.
            return _json_response(
                start_response,
                {"error": f"Unexpected server error: {exc}"},
                status="500 Internal Server Error",
            )

    def _create_import(self, payload: dict[str, Any]) -> dict[str, Any]:
        pipeline_started = time.perf_counter()
        stages: list[dict[str, Any]] = []
        stage_started = time.perf_counter()
        persist_import = payload.get("persist") is not False
        import_id = _new_token("imp")
        archive_id = _optional_str(payload.get("archive_id"))
        archive_source_path = None
        reset_result: dict[str, Any] | None = None
        if archive_id:
            archive = self.store.get_raw_log_archive(archive_id)
            if archive is None:
                raise AppError("Archived log was not found.", status="404 Not Found")
            archived_content_path = resolve_app_path(str(archive["content_path"]))
            if not _checked_exists(archived_content_path):
                raise AppError(f"Archived log content was not found: {archived_content_path}")
            paths = [archived_content_path]
            archives = [archive]
            archive_source_path = str(archive.get("source_path") or "")
        else:
            paths = _resolve_log_paths(
                _optional_str(payload.get("path")),
                include_previous_logs=bool(payload.get("include_previous_logs", False)),
            )
            archives = self._archive_path_list(
                paths,
                session_label="import",
                ingested_import_id=import_id,
            )
        stages.append(
            _pipeline_stage(
                "capture",
                stage_started,
                archive_count=len(archives),
                reused_archive=bool(archive_id),
            )
        )
        stage_started = time.perf_counter()
        card_db_source = _optional_str(payload.get("card_db"))
        use_default_card_db = bool(payload.get("use_default_card_db", True))
        refresh_error = None
        if card_db_source is None and use_default_card_db:
            card_db = _default_card_db_payload()
            if card_db["status"] != "exists":
                try:
                    _build_default_card_db(card_db["source"])
                except AppError as exc:
                    refresh_error = exc.message
                    use_default_card_db = card_db["status"] == "stale"
        card_catalog = _load_card_catalog(card_db_source, use_default=use_default_card_db)
        catalog_fingerprint = _catalog_source_fingerprint(
            card_db_source,
            use_default=use_default_card_db,
        )
        stages.append(
            _pipeline_stage(
                "card_catalog",
                stage_started,
                status="failed_optional" if refresh_error else "completed",
                card_records=len(card_catalog) if card_catalog else 0,
                refresh_error=refresh_error,
            )
        )
        stage_started = time.perf_counter()
        parsed_logs = []
        parser = ArenaLogParser(card_catalog=card_catalog)
        if archive_id:
            try:
                parsed_logs.append(
                    parser.parse_text(read_archived_log_text(archives[0]), path=archive_source_path or archived_content_path)
                )
            except OSError as exc:
                raise AppError(f"Could not read archived log {archive_id}: {exc}") from exc
        else:
            for archive in archives:
                source_path = str(archive.get("source_path") or "")
                try:
                    parsed_logs.append(
                        parser.parse_text(
                            read_archived_log_text(archive),
                            path=source_path or resolve_app_path(str(archive["content_path"])),
                        )
                    )
                except OSError as exc:
                    raise AppError(
                        f"Could not read log file {source_path} from its immutable capture: {exc}"
                    ) from exc
        stages.append(
            _pipeline_stage(
                "parse",
                stage_started,
                parsed_log_count=len(parsed_logs),
                parsed_game_count=sum(len(parsed.games) for parsed in parsed_logs),
            )
        )
        all_games = _merged_games(parsed_logs)
        games = _filtered_games(
            all_games,
            standard_ranked_only=bool(payload.get("standard_ranked_only", True)),
            losses_only=bool(payload.get("losses_only", False)),
        )
        season_reset = _season_reset_detection(parsed_logs) if persist_import and archive_id is None else None
        if season_reset and season_reset.get("detected") and not bool(payload.get("confirm_season_reset")):
            return {
                "import_id": import_id,
                "paths": [str(path) for path in paths],
                "entries": sum(len(parsed.entries) for parsed in parsed_logs),
                "json_entries": sum(parsed.json_entry_count for parsed in parsed_logs),
                "game_count": len(games),
                "persisted": False,
                "pipeline": _pipeline_payload(
                    pipeline_started,
                    stages,
                    core_evidence_committed=False,
                ),
                "season_reset": {
                    **season_reset,
                    "confirmation_required": True,
                    "confirmed": False,
                    "message": "Seasonal reset detected. Confirm before backing up and starting a fresh season.",
                },
            }
        if season_reset and season_reset.get("detected") and bool(payload.get("confirm_season_reset")):
            reset_result = self._confirm_season_reset(
                season_reset,
                preserve_archives=archives,
            )

        duplicate_games: list[dict[str, Any]] = []
        stage_started = time.perf_counter()
        if persist_import:
            games, duplicate_games = self._dedupe_import_games(
                games,
                redact_names=bool(payload.get("redact_names", True)),
                provenance=game_provenance(
                    catalog_fingerprint=catalog_fingerprint,
                    archives=archives,
                ),
            )

        validation_report = validation_report_payload(all_games, games)
        redact_names = bool(payload.get("redact_names", True))
        import_path = (
            f"archive:{archive_id} ({archive_source_path})"
            if archive_id
            else "; ".join(str(path) for path in paths)
        )
        session = ImportSession(
            path=import_path,
            paths=[str(path) for path in paths],
            archives=archives,
            companion_archives=[],
            entries=sum(len(parsed.entries) for parsed in parsed_logs),
            json_entries=sum(parsed.json_entry_count for parsed in parsed_logs),
            detailed_logs=_combined_detailed_logs(parsed_logs),
            games=games,
            duplicate_games=duplicate_games,
            card_records=len(card_catalog) if card_catalog else None,
            redact_names=redact_names,
            validation_report=validation_report,
            untapped_replay_discovery={},
            game_provenance=game_provenance(
                catalog_fingerprint=catalog_fingerprint,
                archives=archives,
            ),
        )
        self._remember_session(import_id, session)
        if persist_import and session.games:
            self._persist_session_import(import_id, session)
            if archive_id:
                self.store.link_raw_log_archives([archive_id], import_id)
                for archive in session.archives:
                    archive["ingested_import_id"] = import_id
        stages.append(
            _pipeline_stage(
                "persist",
                stage_started,
                persisted=bool(session.persisted),
                new_game_count=len(session.games),
                duplicate_game_count=len(duplicate_games),
            )
        )
        stage_started = time.perf_counter()
        if payload.get("auto_untapped_replays") is not False:
            self._auto_attach_untapped_companion_replays(
                import_id=import_id,
                session=session,
                attach_replays=persist_import,
            )
        stages.append(
            _pipeline_stage(
                "optional_replay_enrichment",
                stage_started,
                enabled=payload.get("auto_untapped_replays") is not False,
                attached_count=int((session.untapped_replay_discovery or {}).get("attached_count") or 0),
                failed_count=len((session.untapped_replay_discovery or {}).get("failed") or []),
            )
        )
        if persist_import and session.persisted:
            self.store.update_import_payload(import_id, self._session_import_payload(import_id, session))
        response = self._session_import_payload(import_id, session)
        stage_started = time.perf_counter()
        if persist_import and session.persisted:
            try:
                removal = rebuild_removal_analytics(
                    self.store,
                    force=False,
                    include_untapped_meta=True,
                    include_untapped_replays=True,
                )
                response["removal_rebuild"] = {
                    "ready": bool((removal.get("cache") or {}).get("ready")),
                    "status": (removal.get("rebuild") or {}).get("status"),
                    "game_count": (removal.get("run") or {}).get("game_count"),
                    "card_count": (removal.get("cache") or {}).get("card_count"),
                    "event_count": (removal.get("cache") or {}).get("event_count"),
                }
            except Exception as exc:
                response["removal_rebuild"] = {"ready": False, "error": str(exc)}
        removal_result = response.get("removal_rebuild") or {}
        stages.append(
            _pipeline_stage(
                "removal_index",
                stage_started,
                status="failed_optional" if removal_result.get("error") else "completed",
                enabled=bool(persist_import and session.persisted),
                outcome=removal_result.get("status"),
            )
        )
        if reset_result is not None:
            response["season_reset"] = {
                **season_reset,
                "confirmation_required": False,
                "confirmed": True,
                **reset_result,
            }
        response["pipeline"] = _pipeline_payload(
            pipeline_started,
            stages,
            core_evidence_committed=bool(session.persisted),
        )
        return response

    def _archive_logs(self, payload: dict[str, Any]) -> dict[str, Any]:
        path = _optional_str(payload.get("path"))
        include_previous_logs = bool(payload.get("include_previous_logs", True))
        paths = _resolve_log_paths(path, include_previous_logs=include_previous_logs)
        archives = self._archive_path_list(paths, session_label="app")
        return {"archives": archives, "summary": self.store.raw_log_archive_summary()}

    def _archive_payload(self) -> dict[str, Any]:
        return {
            "archives": self.store.list_raw_log_archives(),
            "summary": self.store.raw_log_archive_summary(),
        }

    def _delete_archives(self, payload: dict[str, Any]) -> dict[str, Any]:
        archive_id = _optional_str(payload.get("archive_id"))
        if archive_id:
            deleted = self.store.delete_raw_log_archives([archive_id])
        else:
            keep_latest = _bounded_int(payload.get("keep_latest"), default=25, minimum=0, maximum=10000)
            deleted = self.store.prune_raw_log_archives(keep_latest=keep_latest)
        self._unlink_archived_files(deleted)
        return {
            "deleted_archives": deleted,
            "archives": self.store.list_raw_log_archives(),
            "summary": self.store.raw_log_archive_summary(),
        }

    def _unlink_archived_files(self, archives: list[dict[str, Any]]) -> None:
        try:
            archive_root = self.archive_dir.resolve()
        except OSError:
            return
        content_paths = [
            str(archive.get("content_path"))
            for archive in archives
            if isinstance(archive.get("content_path"), str) and archive.get("content_path")
        ]
        remaining_references = self.store.raw_log_content_reference_counts(content_paths)
        for archive in archives:
            content_path = archive.get("content_path")
            if not isinstance(content_path, str) or not content_path:
                continue
            if int(remaining_references.get(content_path) or 0) > 0:
                continue
            try:
                resolved = resolve_app_path(content_path).resolve()
                resolved.relative_to(archive_root)
            except (OSError, ValueError):
                continue
            if resolved.is_file():
                try:
                    resolved.unlink()
                except OSError:
                    continue

    def _export_payload(self) -> dict[str, Any]:
        return {
            "exports": self.store.list_llm_exports(),
            "summary": self.store.llm_export_summary(),
        }

    def _delete_exports(self, payload: dict[str, Any]) -> dict[str, Any]:
        export_id = _optional_str(payload.get("export_id"))
        if export_id:
            deleted = self.store.delete_llm_exports([export_id])
        else:
            keep_latest = _bounded_int(payload.get("keep_latest"), default=25, minimum=0, maximum=10000)
            deleted = self.store.prune_llm_exports(keep_latest=keep_latest)
        self._unlink_export_files(deleted)
        return {
            "deleted_exports": deleted,
            "exports": self.store.list_llm_exports(),
            "summary": self.store.llm_export_summary(),
        }

    def _export_download_path(self, path: str) -> dict[str, Any]:
        parts = [part for part in path.split("/") if part]
        if len(parts) != 4 or parts[:2] != ["api", "exports"] or parts[3] != "download":
            raise AppError("Export was not found.", status="404 Not Found")
        export = self.store.get_llm_export(parts[2])
        if export is None:
            raise AppError("Export was not found.", status="404 Not Found")
        try:
            resolved = self._checked_export_path(str(export["file_path"]))
            raw = resolved.read_bytes()
        except (OSError, ValueError) as exc:
            raise AppError(f"Export file could not be read: {exc}", status="404 Not Found") from exc
        return {
            "export": export,
            "filename": export["filename"],
            "content_type": "application/zip" if export["format"] == "zip" else "application/octet-stream",
            "base64": base64.b64encode(raw).decode("ascii"),
        }

    def _export_binary_response(self, path: str, start_response: StartResponse) -> list[bytes]:
        parts = [part for part in path.split("/") if part]
        if len(parts) != 4 or parts[:2] != ["api", "exports"] or parts[3] != "file":
            raise AppError("Export was not found.", status="404 Not Found")
        export = self.store.get_llm_export(parts[2])
        if export is None:
            raise AppError("Export was not found.", status="404 Not Found")
        try:
            raw = self._checked_export_path(str(export["file_path"])).read_bytes()
        except (OSError, ValueError) as exc:
            raise AppError(f"Export file could not be read: {exc}", status="404 Not Found") from exc
        filename = _safe_download_filename(str(export.get("filename") or "coach-packet.zip"))
        start_response(
            "200 OK",
            [
                ("Content-Type", "application/zip"),
                ("Content-Length", str(len(raw))),
                ("Content-Disposition", f'attachment; filename="{filename}"'),
                ("Cache-Control", "no-store"),
            ],
        )
        return [raw]

    def _unlink_export_files(self, exports: list[dict[str, Any]]) -> None:
        for export in exports:
            file_path = export.get("file_path")
            if not isinstance(file_path, str) or not file_path:
                continue
            try:
                resolved = self._checked_export_path(file_path)
            except (OSError, ValueError):
                continue
            if resolved.is_file():
                try:
                    resolved.unlink()
                except OSError:
                    continue

    def _unlink_external_artifact_files(self, artifacts: list[dict[str, Any]]) -> None:
        try:
            data_root = self.store.path.parent.resolve()
        except OSError:
            return
        for artifact in artifacts:
            file_path = artifact.get("file_path")
            if not isinstance(file_path, str) or not file_path:
                continue
            try:
                resolved = resolve_app_path(file_path).resolve()
                resolved.relative_to(data_root)
            except (OSError, ValueError):
                continue
            if resolved.is_file():
                try:
                    resolved.unlink()
                except OSError:
                    continue

    def _season_backup_root(self) -> Path:
        """App data backups live under `.data/backups` (legacy: `.data/season-backups`)."""
        data_root = self.store.path.parent
        backup_root = data_root / "backups"
        legacy_root = data_root / "season-backups"
        if legacy_root.is_dir():
            if not backup_root.exists():
                try:
                    legacy_root.rename(backup_root)
                except OSError:
                    backup_root.mkdir(parents=True, exist_ok=True)
            if legacy_root.is_dir():
                try:
                    for child in legacy_root.iterdir():
                        destination = backup_root / child.name
                        if not destination.exists():
                            shutil.move(str(child), str(destination))
                    legacy_root.rmdir()
                except OSError:
                    pass
        return backup_root

    def _backup_zip_path(self, backup_dir: Path) -> Path | None:
        for name in ("replaycoach-backup.zip", "replaycoach-season-backup.zip"):
            candidate = backup_dir / name
            if candidate.is_file():
                return candidate
        return None

    def _season_backups_payload(self) -> dict[str, Any]:
        backups = self._list_season_backups()
        total_zip_bytes = sum(int(item.get("zip_size_bytes") or 0) for item in backups)
        latest = backups[0] if backups else None
        return {
            "backups": backups,
            "summary": {
                "backup_count": len(backups),
                "total_zip_size_bytes": total_zip_bytes,
                "latest_created_at": latest.get("created_at") if latest else None,
                "latest_id": latest.get("id") if latest else None,
                "backup_root": app_relative_path(self._season_backup_root()),
                "includes": [
                    "replay-coach.sqlite3 (reviews, games, meta, removal analytics)",
                    "raw-logs",
                    "exports",
                    "card database cache (.cache)",
                ],
                "excludes": [
                    "other backups in .data/backups",
                    "source code",
                    "dev-only .dev-backups outside the app",
                ],
            },
        }

    def _list_season_backups(self) -> list[dict[str, Any]]:
        backup_root = self._season_backup_root()
        if not backup_root.is_dir():
            return []
        backups: list[dict[str, Any]] = []
        try:
            children = sorted(backup_root.iterdir(), key=lambda path: path.name, reverse=True)
        except OSError:
            return []
        for path in children:
            if not path.is_dir():
                continue
            manifest: dict[str, Any] = {}
            manifest_path = path / "manifest.json"
            if manifest_path.is_file():
                try:
                    loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        manifest = loaded
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    manifest = {}
            zip_path = self._backup_zip_path(path)
            zip_size = 0
            if zip_path is not None:
                try:
                    zip_size = int(zip_path.stat().st_size)
                except OSError:
                    zip_size = 0
            created_at = manifest.get("created_at")
            if not isinstance(created_at, str) or not created_at:
                try:
                    created_at = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(
                        timespec="seconds"
                    )
                except OSError:
                    created_at = None
            backups.append(
                {
                    "id": path.name,
                    "directory": app_relative_path(path),
                    "created_at": created_at,
                    "reason": manifest.get("reason"),
                    "zip_path": app_relative_path(zip_path) if zip_path is not None else None,
                    "manifest_path": app_relative_path(manifest_path) if manifest_path.is_file() else None,
                    "zip_size_bytes": zip_size,
                    "file_count": manifest.get("file_count"),
                }
            )
        return backups

    def _create_season_backup(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        note = _optional_str(payload.get("note")) or "Manual backup from Settings"
        detection = {
            "detected": False,
            "confidence": "manual",
            "evidence": [],
            "source": "settings_manual_backup",
            "note": note,
        }
        backup = self._create_season_reset_backup(
            detection,
            reason="manual_backup_from_settings",
            label="manual-backup",
        )
        return {
            "backup": backup,
            **self._season_backups_payload(),
        }

    def _import_season_backup(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not bool(payload.get("confirm")):
            raise AppError("Importing a backup requires confirm=true.")
        backup_id = _optional_str(payload.get("backup_id"))
        backups = self._list_season_backups()
        if not backups:
            raise AppError("No backups are available to import.", status="404 Not Found")
        selected = None
        if backup_id:
            selected = next((item for item in backups if item.get("id") == backup_id), None)
            if selected is None:
                raise AppError("Backup was not found.", status="404 Not Found")
        else:
            selected = backups[0]
        selected_id = str(selected["id"])
        backup_dir = self._season_backup_root() / selected_id
        zip_path = self._backup_zip_path(backup_dir)
        if zip_path is None:
            raise AppError("Backup zip file was not found.", status="404 Not Found")

        data_root = self.store.path.parent.resolve()
        backup_root = self._season_backup_root().resolve()
        cache_root = self.cache_dir.resolve()
        archive_manifest = _validated_backup_manifest(zip_path)
        pre_restore_backup = self._create_season_reset_backup(
            {
                "detected": False,
                "confidence": "automatic",
                "evidence": [],
                "source": "pre_restore_checkpoint",
                "note": f"Automatic checkpoint before restoring {selected_id}",
            },
            reason="automatic_pre_restore_checkpoint",
            label="pre-restore",
        )
        stage_parent = data_root / ".restore-staging"
        stage_root = stage_parent / _new_token("restore")
        staged_data = stage_root / "data"
        staged_cache = stage_root / "cache"
        rollback_data = stage_root / "rollback-data"
        rollback_cache = stage_root / "rollback-cache"
        for directory in (staged_data, staged_cache, rollback_data, rollback_cache):
            directory.mkdir(parents=True, exist_ok=False)

        restored_data_files = 0
        restored_cache_files = 0
        installed_data: list[Path] = []
        installed_cache: list[Path] = []
        moved_data: list[tuple[Path, Path]] = []
        moved_cache: list[tuple[Path, Path]] = []
        try:
            with zipfile.ZipFile(zip_path, mode="r") as archive:
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    member = info.filename.replace("\\", "/").lstrip("/")
                    if not member or member.endswith("/"):
                        continue
                    if ".." in Path(member).parts:
                        raise AppError(f"Backup zip contains an unsafe path: {member}")
                    if member in {"backup-manifest.json", "season-reset-manifest.json"}:
                        continue
                    if member.startswith("app-cache/"):
                        relative = member[len("app-cache/") :]
                        if not relative or ".." in Path(relative).parts:
                            continue
                        target = (staged_cache / relative).resolve()
                        try:
                            target.relative_to(staged_cache.resolve())
                        except ValueError as exc:
                            raise AppError(f"Backup zip contains an unsafe cache path: {member}") from exc
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with archive.open(info) as source, target.open("wb") as destination:
                            shutil.copyfileobj(source, destination)
                        restored_cache_files += 1
                        continue
                    # Legacy and current data members are relative to .data/
                    if member.startswith("backups/") or member.startswith("season-backups/"):
                        continue
                    target = (staged_data / member).resolve()
                    try:
                        target.relative_to(staged_data.resolve())
                    except ValueError as exc:
                        raise AppError(f"Backup zip contains an unsafe data path: {member}") from exc
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as source, target.open("wb") as destination:
                        shutil.copyfileobj(source, destination)
                    restored_data_files += 1

            _validate_staged_backup_hashes(archive_manifest, staged_data, staged_cache)
            staged_database = staged_data / self.store.path.name
            staged_integrity = validate_database(staged_database)
            if not staged_integrity["valid"]:
                raise AppError(f"Backup database failed integrity checks: {staged_integrity}")
            # Migrate only the staged copy. The live database is untouched until
            # the migrated copy has passed another complete integrity check.
            ReviewStore(staged_database)
            migrated_integrity = validate_database(
                staged_database,
                expected_schema=SCHEMA_VERSION,
            )
            if not migrated_integrity["valid"]:
                raise AppError(f"Migrated backup database failed integrity checks: {migrated_integrity}")

            with self._session_lock:
                self.sessions.clear()
            for child in list(data_root.iterdir()):
                resolved = child.resolve()
                if resolved in {backup_root, stage_parent.resolve()}:
                    continue
                destination = rollback_data / child.name
                child.replace(destination)
                moved_data.append((destination, child))
            cache_root.mkdir(parents=True, exist_ok=True)
            for child in list(cache_root.iterdir()):
                destination = rollback_cache / child.name
                child.replace(destination)
                moved_cache.append((destination, child))
            for child in list(staged_data.iterdir()):
                destination = data_root / child.name
                child.replace(destination)
                installed_data.append(destination)
            for child in list(staged_cache.iterdir()):
                destination = cache_root / child.name
                child.replace(destination)
                installed_cache.append(destination)

            live_integrity = validate_database(
                self.store.path,
                expected_schema=SCHEMA_VERSION,
            )
            if not live_integrity["valid"]:
                raise AppError(f"Restored database failed final integrity checks: {live_integrity}")
        except zipfile.BadZipFile as exc:
            raise AppError(f"Backup zip is invalid: {exc}") from exc
        except (OSError, RuntimeError, AppError) as exc:
            for path in reversed(installed_data + installed_cache):
                _remove_path(path)
            for source, destination in reversed(moved_cache + moved_data):
                if source.exists():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    source.replace(destination)
            if isinstance(exc, AppError):
                raise
            raise AppError(f"Could not import backup: {exc}") from exc
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)
            try:
                stage_parent.rmdir()
            except OSError:
                pass

        with self._session_lock:
            self.sessions.clear()
        removal_rebuild = self._rebuild_removal_after_meta_change()
        return {
            "imported": True,
            "backup_id": selected_id,
            "restored_data_files": restored_data_files,
            "restored_cache_files": restored_cache_files,
            "backup_schema": archive_manifest.get("schema"),
            "database_integrity": live_integrity,
            "pre_restore_backup": pre_restore_backup,
            "removal_rebuild": removal_rebuild,
            "reviews": self.store.list_imports(),
            **self._season_backups_payload(),
        }

    def _delete_season_backups(self, payload: dict[str, Any]) -> dict[str, Any]:
        backup_id = _optional_str(payload.get("backup_id"))
        clear_all = bool(payload.get("clear_all"))
        if backup_id:
            deleted = [self._delete_season_backup_dir(backup_id)]
        elif clear_all:
            if not bool(payload.get("confirm")):
                raise AppError("Clearing all backups requires confirm=true.")
            deleted = []
            for item in self._list_season_backups():
                deleted.append(self._delete_season_backup_dir(str(item["id"])))
        else:
            raise AppError("Provide backup_id to delete one backup, or clear_all with confirm=true.")
        return {
            "deleted_backups": deleted,
            **self._season_backups_payload(),
        }

    def _delete_season_backup_dir(self, backup_id: str) -> dict[str, Any]:
        if not backup_id or backup_id in {".", ".."} or "/" in backup_id or "\\" in backup_id:
            raise AppError("Invalid backup id.")
        backup_root = self._season_backup_root().resolve()
        target = (self._season_backup_root() / backup_id).resolve()
        try:
            target.relative_to(backup_root)
        except ValueError as exc:
            raise AppError("Invalid backup id.") from exc
        if not target.is_dir() or target == backup_root:
            raise AppError("Backup was not found.", status="404 Not Found")
        try:
            shutil.rmtree(target)
        except OSError as exc:
            raise AppError(f"Could not delete backup: {exc}") from exc
        return {"id": backup_id, "directory": app_relative_path(target)}

    def _manual_season_reset(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not bool(payload.get("confirm")):
            raise AppError("Manual seasonal reset requires confirm=true.")
        detection = _manual_season_reset_detection()
        reset_result = self._confirm_season_reset(detection)
        response = {
            "season_reset": {
                **detection,
                "confirmation_required": False,
                "confirmed": True,
                **reset_result,
            },
            **self._season_backups_payload(),
        }
        meta_payload = (reset_result.get("meta_refresh") or {}).get("meta")
        if isinstance(meta_payload, dict):
            response["meta"] = meta_payload
        return response

    def _confirm_season_reset(
        self,
        detection: dict[str, Any],
        *,
        preserve_archives: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        reason = "seasonal_rank_reset_confirmed_by_user"
        label = "season-reset"
        if detection.get("source") == "settings_manual":
            reason = "manual_season_reset_from_settings"
            label = "manual-season-reset"
        backup = self._create_season_reset_backup(detection, reason=reason, label=label)
        cleared = self.store.clear_seasonal_history()
        with self._session_lock:
            self.sessions.clear()
        preserve_archives = preserve_archives or []
        preserved_content_paths = {
            str(archive.get("content_path") or "")
            for archive in preserve_archives
            if archive.get("content_path")
        }
        self._unlink_archived_files(
            [
                archive
                for archive in (cleared.get("raw_log_archives") or [])
                if str(archive.get("content_path") or "") not in preserved_content_paths
            ]
        )
        # The confirmed import was parsed from these exact immutable captures.
        # Re-register them after clearing the prior season so the new game's raw
        # evidence is never orphaned or deleted by the reset itself.
        for archive in preserve_archives:
            self.store.save_raw_log_archive(archive)
        self._unlink_export_files(cleared.get("llm_exports") or [])
        self._unlink_external_artifact_files(cleared.get("external_replay_artifacts") or [])
        meta_refresh = self._refresh_untapped_meta_for_season_reset()
        return {
            "backup": backup,
            "cleared": cleared.get("counts") or {},
            "meta_refresh": meta_refresh,
        }

    def _refresh_untapped_meta_for_season_reset(self) -> dict[str, Any]:
        try:
            snapshot = refresh_default_meta_snapshot(self.store)
        except KnowledgeError as exc:
            return {
                "status": "error",
                "message": str(exc),
                "meta": self._meta_payload(),
            }
        deck_count = len(snapshot.get("decklists") or [])
        return {
            "status": "refreshed",
            "message": f"Downloaded BO1 Standard meta snapshot with {deck_count} decklist(s).",
            "meta": {
                "snapshot": snapshot,
                "status": meta_snapshot_status(snapshot),
            },
        }

    def _create_season_reset_backup(
        self,
        detection: dict[str, Any],
        *,
        reason: str = "seasonal_rank_reset_confirmed_by_user",
        label: str = "season-reset",
    ) -> dict[str, Any]:
        data_root = self.store.path.parent
        backup_root = self._season_backup_root()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "-", label).strip("-") or "season-reset"
        backup_dir = backup_root / f"{stamp}-{safe_label}"
        while backup_dir.exists():
            backup_dir = backup_root / f"{stamp}-{_new_token('season')}"
        try:
            backup_dir.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise AppError(f"Could not create seasonal reset backup directory: {exc}") from exc

        manifest = {
            "schema": "replaycoach.backup.v3",
            "created_at": _utc_now(),
            "reason": reason,
            "detection": detection,
            "includes": {
                "data_root": True,
                "card_cache": True,
                "backups_folder": False,
            },
            "before_clear": {
                "imports": len(self.store.list_imports()),
                "raw_log_archives": self.store.raw_log_archive_summary(),
                "llm_exports": self.store.llm_export_summary(),
            },
        }
        try:
            base_dir = data_root.resolve()
            backup_root_resolved = backup_root.resolve()
            cache_root = self.cache_dir.resolve()
            data_files: list[Path] = []
            for file_path in sorted(base_dir.rglob("*")):
                if not file_path.is_file():
                    continue
                try:
                    file_path.resolve().relative_to(backup_root_resolved)
                    continue
                except ValueError:
                    pass
                data_files.append(file_path)
            cache_files: list[Path] = []
            if cache_root.is_dir():
                for file_path in sorted(cache_root.rglob("*")):
                    if file_path.is_file():
                        cache_files.append(file_path)

            entries = [
                (file_path, file_path.resolve().relative_to(base_dir).as_posix(), "data")
                for file_path in data_files
            ] + [
                (
                    file_path,
                    f"app-cache/{file_path.resolve().relative_to(cache_root).as_posix()}",
                    "cache",
                )
                for file_path in cache_files
            ]
            reserved_manifest_names = {
                "backup-manifest.json",
                "season-reset-manifest.json",
            }
            entries = [
                entry
                for entry in entries
                if entry[1] not in reserved_manifest_names
            ]
            file_count = len(entries)
            manifest["file_count"] = file_count
            manifest["data_file_count"] = sum(kind == "data" for _path, _name, kind in entries)
            manifest["cache_file_count"] = sum(kind == "cache" for _path, _name, kind in entries)
            zip_path = backup_dir / "replaycoach-backup.zip"
            partial_zip_path = backup_dir / "replaycoach-backup.zip.partial"
            with zipfile.ZipFile(partial_zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
                for file_path, archive_path, _kind in entries:
                    archive.write(file_path, archive_path)
            # Hash the exact payload bytes already written into the archive. This
            # prevents mutable diagnostic logs from changing between a source-file
            # hash pass and ZipFile.write(), while the request mutation lock keeps
            # application/database writes quiescent.
            with zipfile.ZipFile(partial_zip_path, mode="r") as archive:
                manifest_files = []
                for _file_path, archive_path, kind in entries:
                    digest = hashlib.sha256()
                    size_bytes = 0
                    with archive.open(archive_path) as source:
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            digest.update(chunk)
                            size_bytes += len(chunk)
                    manifest_files.append(
                        {
                            "path": archive_path,
                            "kind": kind,
                            "size_bytes": size_bytes,
                            "sha256": digest.hexdigest(),
                        }
                    )
            manifest["files"] = manifest_files
            manifest_text = json.dumps(manifest, indent=2, sort_keys=True)
            with zipfile.ZipFile(partial_zip_path, mode="a", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("backup-manifest.json", manifest_text)
                archive.writestr("season-reset-manifest.json", manifest_text)
            with zipfile.ZipFile(partial_zip_path, mode="r") as archive:
                bad_member = archive.testzip()
                if bad_member:
                    raise AppError(f"Backup verification failed for {bad_member}.")
                for item in manifest_files:
                    digest = hashlib.sha256()
                    size_bytes = 0
                    with archive.open(item["path"]) as source:
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            digest.update(chunk)
                            size_bytes += len(chunk)
                    if size_bytes != item["size_bytes"] or digest.hexdigest() != item["sha256"]:
                        raise AppError(f"Backup hash verification failed for {item['path']}.")
            partial_zip_path.replace(zip_path)
            manifest["zip_sha256"] = _sha256_file(zip_path)
            manifest_path = backup_dir / "manifest.json"
            partial_manifest_path = backup_dir / "manifest.json.partial"
            partial_manifest_path.write_text(
                json.dumps(manifest, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            partial_manifest_path.replace(manifest_path)
        except (OSError, zipfile.BadZipFile, AppError) as exc:
            shutil.rmtree(backup_dir, ignore_errors=True)
            if isinstance(exc, AppError):
                raise
            raise AppError(f"Could not create backup: {exc}") from exc

        return {
            "id": backup_dir.name,
            "directory": app_relative_path(backup_dir),
            "zip_path": app_relative_path(zip_path),
            "manifest_path": app_relative_path(manifest_path),
            "file_count": file_count,
            "zip_size_bytes": zip_path.stat().st_size if zip_path.exists() else 0,
            "reason": reason,
            "created_at": manifest["created_at"],
        }

    def _checked_export_path(self, file_path: str) -> Path:
        export_root = self.export_dir.resolve()
        resolved = resolve_app_path(file_path).resolve()
        resolved.relative_to(export_root)
        return resolved

    def _archive_path_list(
        self,
        paths: list[Path],
        session_label: str,
        ingested_import_id: str | None = None,
    ) -> list[dict[str, Any]]:
        try:
            archives = archive_existing_logs(
                paths,
                archive_dir=self.archive_dir,
                session_label=session_label,
                ingested_import_id=ingested_import_id,
            )
        except OSError as exc:
            raise AppError(f"Could not archive log file: {exc}") from exc
        archives = [self._dedupe_raw_archive_content(archive) for archive in archives]
        saved_archives = [self.store.save_raw_log_archive(archive) for archive in archives]
        return saved_archives

    def _dedupe_raw_archive_content(self, archive: dict[str, Any]) -> dict[str, Any]:
        existing = self.store.get_raw_log_archive_by_sha(str(archive.get("sha256") or ""))
        if existing is None:
            return archive
        existing_path = existing.get("content_path")
        new_path = archive.get("content_path")
        if not isinstance(existing_path, str) or not isinstance(new_path, str):
            return archive
        try:
            resolved_existing = resolve_app_path(existing_path).resolve()
            resolved_new = resolve_app_path(new_path).resolve()
        except OSError:
            return archive
        if resolved_existing == resolved_new:
            return archive
        try:
            resolved_new.relative_to(self.archive_dir.resolve())
        except (OSError, ValueError):
            return archive
        if resolved_new.is_file():
            try:
                resolved_new.unlink()
            except OSError:
                pass
        return {
            **archive,
            "content_path": existing_path,
            "compression": existing.get("compression"),
            "uncompressed_size": existing.get("uncompressed_size", existing.get("file_size")),
            "deduplicated_from_archive_id": existing.get("archive_id"),
        }

    def _save_coach_packet_export(
        self,
        import_id: str,
        game_index: int,
        match_id: str,
        bundle: dict[str, Any],
        redacted: bool,
    ) -> dict[str, Any]:
        export_id = _new_token("exp")
        filename = _safe_download_filename(str(bundle.get("zip_filename") or "coach-packet.zip"))
        try:
            raw = base64.b64decode(str(bundle.get("zip_base64") or ""), validate=True)
        except (ValueError, TypeError) as exc:
            raise AppError(f"Could not store coach packet export: {exc}") from exc
        digest = hashlib.sha256(raw).hexdigest()
        content_id = str(bundle.get("content_id") or "")
        existing = self.store.get_llm_export_by_content_id(content_id) if content_id else None
        if existing is not None:
            try:
                existing_path = self._checked_export_path(str(existing["file_path"]))
                if (
                    existing_path.is_file()
                    and existing_path.stat().st_size == len(raw)
                    and _sha256_file(existing_path) == digest
                ):
                    return {
                        **existing,
                        "deduplicated": True,
                        "download_url": f"/api/exports/{existing['export_id']}/file",
                    }
            except (OSError, ValueError):
                pass
        file_path = self.export_dir / f"{export_id}-{filename}"
        partial_path = file_path.with_name(file_path.name + ".partial")
        try:
            self.export_dir.mkdir(parents=True, exist_ok=True)
            with partial_path.open("xb") as destination:
                destination.write(raw)
                destination.flush()
                os.fsync(destination.fileno())
            partial_path.replace(file_path)
            saved = self.store.save_llm_export(
                {
                "export_id": export_id,
                "import_id": import_id,
                "game_index": game_index,
                "match_id": match_id,
                "created_at": _utc_now(),
                "format": "zip",
                "redacted": bool((bundle.get("privacy") or {}).get("safe", redacted)),
                "token_estimate": bundle.get("estimated_tokens"),
                "content_id": content_id or None,
                "sha256": digest,
                "file_path": app_relative_path(file_path),
                "file_size": len(raw),
                "filename": filename,
                }
            )
        except OSError as exc:
            partial_path.unlink(missing_ok=True)
            raise AppError(f"Could not store coach packet export: {exc}") from exc
        return {
            **saved,
            "deduplicated": False,
            "download_url": f"/api/exports/{export_id}/file",
        }

    def _setup_payload(self) -> dict[str, Any]:
        payload = _setup_payload()
        payload["runtime"] = _runtime_payload()
        payload["sidebar"] = self._sidebar_status_payload(payload)
        return payload

    def _sidebar_status_payload(self, setup: dict[str, Any]) -> dict[str, Any]:
        reviews = self.store.list_imports()
        latest_review = reviews[0] if reviews else None
        removal_run = self.store.latest_removal_run()
        meta = self._meta_payload()
        meta_status = meta.get("status") or {}
        meta_snapshot = meta.get("snapshot") if isinstance(meta.get("snapshot"), dict) else None
        backups = self._list_season_backups()
        latest_backup = backups[0] if backups else None

        paths = setup.get("paths") or []
        existing_logs = [item for item in paths if item.get("exists")]
        latest_log_ns = None
        for item in existing_logs:
            modified = item.get("modified_time_ns")
            if isinstance(modified, int) and (latest_log_ns is None or modified > latest_log_ns):
                latest_log_ns = modified

        card_db = setup.get("default_card_db") or {}
        card_ready = card_db.get("status") == "exists"
        card_status = "ready" if card_ready else ("warn" if card_db.get("status") == "stale" else "missing")

        meta_ready = bool(meta_snapshot) and not meta_status.get("expired") and not meta_status.get("stale")
        if not meta_snapshot:
            meta_row_status = "missing"
        elif meta_ready:
            meta_row_status = "ready"
        else:
            meta_row_status = "warn"

        if removal_run:
            removal_status = "ready"
        elif reviews:
            removal_status = "warn"
        else:
            removal_status = "missing"

        deck_count = int(meta_status.get("deck_count") or 0)
        if not deck_count and isinstance(meta_snapshot, dict):
            deck_count = len(meta_snapshot.get("decklists") or [])

        next_action = self._sidebar_next_action(
            has_logs=bool(existing_logs),
            card_status=card_status,
            meta_status=meta_row_status,
            review_count=len(reviews),
            latest_import_id=str(latest_review["import_id"]) if latest_review else None,
            removal_status=removal_status,
        )

        return {
            "logs": {
                "status": "ready" if existing_logs else "missing",
                "count": len(existing_logs),
                "latest_modified_time_ns": latest_log_ns,
            },
            "card_db": {
                "status": card_status,
                "exists": bool(card_db.get("exists")),
                "stale": card_db.get("status") == "stale",
            },
            "reviews": {
                "status": "ready" if reviews else "warn",
                "count": len(reviews),
                "latest_created_at": latest_review.get("created_at") if latest_review else None,
                "latest_import_id": latest_review.get("import_id") if latest_review else None,
                "latest_game_count": int(latest_review.get("game_count") or 0) if latest_review else 0,
            },
            "meta": {
                "status": meta_row_status,
                "deck_count": deck_count,
                "stale": bool(meta_status.get("stale")),
                "expired": bool(meta_status.get("expired")),
                "captured_at": meta_status.get("captured_at") or (meta_snapshot or {}).get("captured_at"),
                "source_name": (meta_snapshot or {}).get("source_name") or meta_status.get("source_name"),
            },
            "removal": {
                "status": removal_status,
                "ready": removal_run is not None,
                "game_count": int((removal_run or {}).get("game_count") or 0),
                "event_count": int((removal_run or {}).get("event_count") or 0),
                "card_count": int((removal_run or {}).get("card_count") or 0),
                "created_at": (removal_run or {}).get("created_at"),
            },
            "backups": {
                "status": "ready" if backups else "warn",
                "count": len(backups),
                "latest_created_at": latest_backup.get("created_at") if latest_backup else None,
                "latest_id": latest_backup.get("id") if latest_backup else None,
            },
            "next_action": next_action,
        }

    def _sidebar_next_action(
        self,
        *,
        has_logs: bool,
        card_status: str,
        meta_status: str,
        review_count: int,
        latest_import_id: str | None,
        removal_status: str,
    ) -> dict[str, str]:
        if not has_logs and review_count == 0:
            return {
                "id": "import_logs",
                "label": "Import Arena logs",
                "target": "dashboard",
                "detail": "No default logs or saved reviews yet.",
            }
        if not has_logs:
            return {
                "id": "check_logs",
                "label": "Open MTGA once (Detailed Logs)",
                "target": "settings",
                "detail": "Default Player.log not found.",
            }
        if card_status == "missing":
            return {
                "id": "build_card_db",
                "label": "Build card database",
                "target": "dashboard",
                "detail": "Card names are not ready yet.",
            }
        if card_status == "warn":
            return {
                "id": "refresh_card_db",
                "label": "Rebuild card database",
                "target": "dashboard",
                "detail": "Arena card data is newer than the cache.",
            }
        if meta_status in {"missing", "warn"}:
            return {
                "id": "refresh_meta",
                "label": "Refresh Untapped meta",
                "target": "settings",
                "detail": "BO1 Standard meta is missing or stale.",
            }
        if review_count == 0:
            return {
                "id": "import_logs",
                "label": "Import Arena logs",
                "target": "dashboard",
                "detail": "Logs are ready — import to create reviews.",
            }
        if removal_status != "ready":
            return {
                "id": "rebuild_removal",
                "label": "Rebuild Removal analytics",
                "target": "removal",
                "detail": "Saved games exist but Removal cache is empty.",
            }
        return {
            "id": "review_latest",
            "label": "Open latest review",
            "target": "review",
            "import_id": latest_import_id or "",
            "detail": "Everything looks ready.",
        }

    def _build_default_card_db(self) -> dict[str, Any]:
        card_db = _default_card_db_payload()
        catalog = None
        if card_db["status"] == "exists" and card_db["source_modified_time_ns"] is None:
            catalog = _load_card_catalog(None, use_default=True)
        if catalog:
            payload = {
                "path": str(DEFAULT_CARD_DB_PATH),
                "source": catalog.source or str(DEFAULT_CARD_DB_PATH),
                "record_count": len(catalog),
                "updated": False,
            }
        else:
            payload = _build_default_card_db(card_db["source"])
        payload["setup"] = self._setup_payload()
        return payload

    def _readiness_payload(self, scan_logs: bool = False) -> dict[str, Any]:
        setup = self._setup_payload()
        archives = self.store.raw_log_archive_summary()
        exports = self.store.llm_export_summary()
        reviews = self.store.list_imports()
        meta = self._meta_payload()
        meta_status = meta.get("status") or {}
        items: list[dict[str, str]] = []

        log_count = len([item for item in setup.get("paths") or [] if item.get("exists")])
        items.append(
            _readiness_item(
                "arena_logs",
                "Arena logs",
                "ready" if log_count else "missing",
                (
                    f"{log_count} default log file(s) found."
                    if log_count
                    else "No default Arena logs found. Paste a Player.log path or open MTGA once."
                ),
            )
        )

        card_db = setup.get("default_card_db") or {}
        card_db_status = card_db.get("status")
        items.append(
            _readiness_item(
                "card_db",
                "Card database",
                {"exists": "ready", "stale": "warn", "invalid": "warn"}.get(card_db_status, "missing"),
                (
                    f"The next import will refresh the card database from {card_db.get('source')}."
                    if card_db_status == "stale"
                    else f"Compact card database found at {card_db.get('path')}."
                    if card_db_status == "exists"
                    else "Build the compact card database for readable card names."
                ),
            )
        )

        meta_snapshot = meta.get("snapshot")
        meta_ready = bool(meta_snapshot) and not meta_status.get("expired") and not meta_status.get("stale")
        items.append(
            _readiness_item(
                "meta_snapshot",
                "BO1 Standard meta",
                "ready" if meta_ready else "warn",
                (
                    f"{meta_status.get('deck_count') or len(meta_snapshot.get('decklists') or [])} decklist(s) from {meta_snapshot.get('source_name') or 'meta source'}."
                    if meta_ready and isinstance(meta_snapshot, dict)
                    else "Refresh Untapped meta or paste a current BO1 Standard snapshot."
                ),
            )
        )

        items.extend(
            [
                _readiness_item(
                    "raw_archives",
                    "Raw log archives",
                    "ready" if archives.get("archive_count") else "warn",
                    (
                        f"{archives.get('archive_count', 0)} archived log(s), {archives.get('total_bytes', 0)} bytes."
                        if archives.get("archive_count")
                        else "No raw logs archived yet. Use Archive current logs or import logs once."
                    ),
                ),
                _readiness_item(
                    "saved_reviews",
                    "Saved reviews",
                    "ready" if reviews else "warn",
                    f"{len(reviews)} saved review(s) available." if reviews else "No saved reviews yet.",
                ),
                _readiness_item(
                    "coach_packet_exports",
                    "Coach packet exports",
                    "ready",
                    f"{exports.get('export_count', 0)} saved ZIP export(s), {exports.get('total_bytes', 0)} bytes.",
                ),
            ]
        )

        summaries: dict[str, Any] = {
            "setup": setup,
            "archives": archives,
            "exports": exports,
            "reviews": {"review_count": len(reviews)},
            "meta": meta_status,
        }
        if scan_logs:
            summaries["log_scan"] = self._readiness_log_scan(items)

        return {
            "generated_at": _utc_now(),
            "overall_status": _readiness_overall_status(items),
            "items": items,
            "summaries": summaries,
        }

    def _readiness_log_scan(self, items: list[dict[str, str]]) -> dict[str, Any]:
        try:
            paths = _resolve_log_paths(None, include_previous_logs=True)
            card_catalog = _load_card_catalog(None, use_default=True)
            parser = ArenaLogParser(card_catalog=card_catalog)
            parsed_logs = [parser.parse_file(path) for path in paths]
        except (AppError, OSError) as exc:
            items.append(
                _readiness_item(
                    "log_scan",
                    "Current log parse",
                    "warn",
                    f"Could not scan current logs: {exc}",
                )
            )
            return {"error": str(exc)}

        games = _merged_games(parsed_logs)
        review_games = _filtered_games(games, standard_ranked_only=True, losses_only=True)
        items.append(
            _readiness_item(
                "log_scan",
                "Current log parse",
                "ready" if review_games else "warn",
                (
                    f"Parsed {len(games)} game(s), {len(review_games)} ranked BO1 Standard loss(es)."
                    if review_games
                    else f"Parsed {len(games)} game(s), but no ranked BO1 Standard losses matched the default review filter."
                ),
            )
        )
        return {
            "paths": [str(path) for path in paths],
            "games_scanned": len(games),
            "ranked_bo1_standard_losses": len(review_games),
            "detailed_logs": _combined_detailed_logs(parsed_logs),
        }

    def _meta_payload(self) -> dict[str, Any]:
        snapshot = self.store.latest_meta_snapshot("standard_bo1")
        return {"snapshot": snapshot, "status": meta_snapshot_status(snapshot)}

    def _usable_meta_snapshot(self, refresh_stale: bool = False) -> dict[str, Any] | None:
        snapshot = self.store.latest_meta_snapshot("standard_bo1")
        status = meta_snapshot_status(snapshot)
        if refresh_stale and status.get("stale"):
            try:
                snapshot = refresh_default_meta_snapshot(self.store)
                status = meta_snapshot_status(snapshot)
            except KnowledgeError:
                if status.get("invalid"):
                    return None
        if not status.get("quality", {}).get("usable"):
            return None
        return snapshot

    def _refresh_stale_context(self, payload: dict[str, Any]) -> dict[str, Any]:
        force = bool(payload.get("force"))
        refresh_meta_enabled = payload.get("meta") is not False
        ttl_hours = _bounded_int(payload.get("ttl_hours"), default=24, minimum=1, maximum=24 * 14)
        actions: list[dict[str, Any]] = []

        if refresh_meta_enabled:
            meta_before = self._meta_payload()
            meta_status = meta_before.get("status") or {}
            if force or meta_status.get("stale"):
                try:
                    snapshot = refresh_default_meta_snapshot(self.store, ttl_hours=ttl_hours)
                    deck_count = len(snapshot.get("decklists") or [])
                    removal_rebuild = self._rebuild_removal_after_meta_change()
                    actions.append(
                        {
                            "target": "meta",
                            "status": "refreshed",
                            "message": f"Downloaded BO1 Standard meta snapshot with {deck_count} decklist(s).",
                            "removal_rebuild": removal_rebuild,
                        }
                    )
                except KnowledgeError as exc:
                    actions.append(
                        {
                            "target": "meta",
                            "status": "error",
                            "message": str(exc),
                        }
                    )
            else:
                actions.append(
                    {
                        "target": "meta",
                        "status": "fresh",
                        "message": "BO1 Standard meta snapshot is fresh.",
                    }
                )
        else:
            actions.append(
                {
                    "target": "meta",
                    "status": "skipped",
                    "message": "Meta refresh was disabled for this request.",
                }
            )

        return {
            "actions": actions,
            "meta": self._meta_payload(),
        }

    def _context_for_detail(self, detail: dict[str, Any] | None = None) -> dict[str, Any]:
        current_snapshot = self._usable_meta_snapshot(refresh_stale=True)
        meta_snapshot = current_snapshot
        game_time_text = None
        if detail is not None:
            game = detail.get("game") if isinstance(detail.get("game"), dict) else {}
            game_time_text = game.get("last_timestamp") or game.get("first_timestamp")
            game_time = _parse_context_time(game_time_text)
            candidates = [
                candidate
                for candidate in self.store.list_meta_snapshots("standard_bo1", limit=25)
                if meta_snapshot_status(candidate).get("quality", {}).get("usable")
            ]
            dated_candidates = [
                (candidate, _parse_context_time(candidate.get("captured_at")))
                for candidate in candidates
            ]
            dated_candidates = [item for item in dated_candidates if item[1] is not None]
            if game_time is not None and dated_candidates:
                prior = [item for item in dated_candidates if item[1] <= game_time]
                if prior:
                    meta_snapshot = max(prior, key=lambda item: item[1])[0]
                else:
                    meta_snapshot = min(dated_candidates, key=lambda item: abs(item[1] - game_time))[0]
        if detail is not None and meta_snapshot is not None:
            meta_snapshot = dict(meta_snapshot)
            meta_snapshot["matches"] = meta_match_context(detail, meta_snapshot)
            selected_time = _parse_context_time(meta_snapshot.get("captured_at"))
            game_time = _parse_context_time(game_time_text)
            distance_hours = (
                round(abs((selected_time - game_time).total_seconds()) / 3600, 2)
                if selected_time is not None and game_time is not None
                else None
            )
            meta_snapshot["context_scope"] = {
                "mode": (
                    "current_snapshot"
                    if current_snapshot
                    and meta_snapshot.get("snapshot_id") == current_snapshot.get("snapshot_id")
                    else "closest_game_time_snapshot"
                ),
                "game_time": game_time_text,
                "selected_snapshot_captured_at": meta_snapshot.get("captured_at"),
                "current_snapshot_captured_at": (
                    current_snapshot.get("captured_at") if isinstance(current_snapshot, dict) else None
                ),
                "distance_hours": distance_hours,
                "note": (
                    "Meta is matchup context only. It is not evidence of cards in the opponent's deck."
                ),
            }
        return {
            "meta_snapshot": meta_snapshot,
        }

    def _removal_snapshot_for_packet(
        self,
        import_id: str,
        game_index: int,
        match_id: str,
    ) -> dict[str, Any]:
        try:
            return removal_coach_packet_snapshot(
                self.store,
                import_id=import_id,
                game_index=game_index,
                match_id=match_id,
            )
        except Exception as exc:
            return {
                "schema": "replaycoach.removal_snapshot.v1",
                "generated_at": _utc_now(),
                "scope": "ranked_bo1_standard",
                "source": "removal_tab_cached_analytics",
                "import_id": import_id,
                "game_index": game_index,
                "match_id": match_id,
                "ready": False,
                "game_relevant_event_count": 0,
                "error": str(exc),
            }

    def _save_meta(self, payload: dict[str, Any]) -> dict[str, Any]:
        if bool(payload.get("refresh_default")):
            try:
                snapshot = refresh_default_meta_snapshot(
                    self.store,
                    ttl_hours=_bounded_int(payload.get("ttl_hours"), default=24, minimum=1, maximum=24 * 14),
                )
            except KnowledgeError as exc:
                raise AppError(str(exc)) from exc
            response = {"snapshot": snapshot, "status": meta_snapshot_status(snapshot)}
            response["removal_rebuild"] = self._rebuild_removal_after_meta_change()
            return response

        text = _optional_str(payload.get("text"))
        if text:
            summary, decklists = parse_meta_snapshot_text(
                text,
                source_name=_optional_str(payload.get("source_name")) or "Untapped",
                source_url=_optional_str(payload.get("source_url")),
                format_name=_optional_str(payload.get("format")) or "standard_bo1",
            )
            if not decklists:
                raise AppError(
                    _meta_import_error_message(
                        "Meta snapshot text did not include any recognizable decklists.",
                        summary.get("parse_diagnostics"),
                    )
                )
            snapshot = save_meta_snapshot(
                self.store,
                summary=summary,
                decklists=decklists,
                source_name=_optional_str(payload.get("source_name")) or "Untapped",
                source_url=_optional_str(payload.get("source_url")),
                format_name=_optional_str(payload.get("format")) or "standard_bo1",
                ttl_hours=_bounded_int(payload.get("ttl_hours"), default=24, minimum=1, maximum=24 * 14),
            )
            response = {"snapshot": snapshot, "status": meta_snapshot_status(snapshot)}
            response["removal_rebuild"] = self._rebuild_removal_after_meta_change()
            return response

        summary = payload.get("summary")
        if not isinstance(summary, dict):
            raise AppError("Meta snapshot summary must be a JSON object.")
        decklists = payload.get("decklists")
        snapshot = save_meta_snapshot(
            self.store,
            summary=summary,
            decklists=decklists if isinstance(decklists, list) else [],
            source_name=_optional_str(payload.get("source_name")) or "Untapped",
            source_url=_optional_str(payload.get("source_url")),
            format_name=_optional_str(payload.get("format")) or "standard_bo1",
            ttl_hours=_bounded_int(payload.get("ttl_hours"), default=24, minimum=1, maximum=24 * 14),
        )
        response = {"snapshot": snapshot, "status": meta_snapshot_status(snapshot)}
        response["removal_rebuild"] = self._rebuild_removal_after_meta_change()
        return response

    def _rebuild_removal_after_meta_change(self) -> dict[str, Any]:
        """Meta writes invalidate removal cache; rebuild when games still exist."""
        try:
            if not self.store.list_games_for_removal():
                return {"ready": False, "skipped": True, "reason": "no_games"}
            removal = rebuild_removal_analytics(
                self.store,
                force=False,
                include_untapped_meta=True,
                include_untapped_replays=True,
            )
            return {
                "ready": bool((removal.get("cache") or {}).get("ready")),
                "status": (removal.get("rebuild") or {}).get("status"),
                "game_count": (removal.get("run") or {}).get("game_count"),
                "card_count": (removal.get("cache") or {}).get("card_count"),
                "event_count": (removal.get("cache") or {}).get("event_count"),
            }
        except Exception as exc:
            return {"ready": False, "error": str(exc)}

    def _removal_payload(self, environ: WSGIEnvironment) -> dict[str, Any]:
        # Meta saves invalidate the removal cache. If games still exist, rebuild on
        # read so the Removal tab never stays empty after a Settings meta refresh.
        if self.store.latest_removal_run() is None and self.store.list_games_for_removal():
            self._rebuild_removal_after_meta_change()
        return removal_payload(
            self.store,
            source=_query_str(environ, "source", "all"),
            group=_query_str(environ, "group", "all"),
            actor=_query_str(environ, "actor", "all"),
            confidence=_query_str(environ, "confidence", "all"),
            result=_query_str(environ, "result", "all"),
            query=_query_str(environ, "q", ""),
            board_wipes_only=_query_bool(environ, "board_wipes_only", False),
            meta_only=_query_bool(environ, "meta_only", False),
            mode=_query_str(environ, "mode", "plays"),
            limit=_query_int(environ, "limit", default=250),
            offset=_query_int(environ, "offset", default=0),
        )

    def _rebuild_removal(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return rebuild_removal_analytics(
                self.store,
                force=bool(payload.get("force")),
                include_untapped_meta=payload.get("include_untapped_meta") is not False,
                include_untapped_replays=payload.get("include_untapped_replays") is not False,
            )
        except Exception as exc:
            raise AppError(f"Removal analytics rebuild failed: {exc}") from exc

    def _removal_card_path(self, path: str, environ: WSGIEnvironment) -> dict[str, Any]:
        prefix = "/api/removal/cards/"
        card_key = path[len(prefix):]
        if not card_key:
            raise AppError("Removal card key is required.", status="404 Not Found")
        detail = removal_card_detail(
            self.store,
            card_key,
            event_limit=_query_int(environ, "event_limit", default=25),
            event_offset=_query_int(environ, "event_offset", default=0),
        )
        if detail is None:
            raise AppError("Removal card was not found.", status="404 Not Found")
        return detail

    def _game_library_payload(self, environ: WSGIEnvironment) -> dict[str, Any]:
        return self.store.list_game_library(
            limit=_query_int(environ, "limit", default=50),
            offset=_query_int(environ, "offset", default=0),
            query=_query_str(environ, "q", ""),
            result=_query_str(environ, "result", ""),
        )

    def _read_game_library_path(self, path: str) -> dict[str, Any]:
        parts = [part for part in path.split("/") if part]
        if (
            len(parts) != 6
            or parts[:2] != ["api", "library"]
            or parts[3] != "games"
            or parts[5] != "versions"
        ):
            raise AppError("Route not found.", status="404 Not Found")
        try:
            game_index = int(parts[4])
        except ValueError as exc:
            raise AppError("Game index must be an integer.") from exc
        versions = self.store.list_game_versions(parts[2], game_index)
        if not versions:
            raise AppError("Game was not found.", status="404 Not Found")
        return {
            "schema": "replaycoach.game-detail-history.v1",
            "import_id": parts[2],
            "game_index": game_index,
            "versions": versions,
        }

    def _reprocess_game(self, payload: dict[str, Any]) -> dict[str, Any]:
        import_id = _optional_str(payload.get("import_id"))
        if not import_id:
            raise AppError("import_id is required for evidence reprocessing.")
        selector_value = payload.get("game_index")
        if selector_value is None:
            selector_value = payload.get("match_id")
        selector = str(selector_value if selector_value is not None else "").strip()
        if not selector:
            raise AppError("game_index or match_id is required for evidence reprocessing.")
        stored_game = self.store.get_game(import_id, selector)
        if stored_game is None:
            raise AppError("Game was not found.", status="404 Not Found")

        archives = self._archives_for_game(import_id, stored_game.detail)
        if not archives:
            raise AppError(
                "No immutable raw-log archive is linked to this game; reprocessing was not attempted.",
                status="409 Conflict",
            )
        card_catalog = _load_card_catalog(None, use_default=True)
        catalog_fingerprint = _catalog_source_fingerprint(None, use_default=True)
        parser = ArenaLogParser(card_catalog=card_catalog)
        parsed_logs: list[ParsedLog] = []
        for archive in archives:
            try:
                parsed_logs.append(
                    parser.parse_text(
                        read_archived_log_text(archive),
                        path=str(archive.get("source_path") or archive.get("content_path") or "archive"),
                    )
                )
            except OSError as exc:
                raise AppError(
                    f"Could not read immutable archive {archive.get('archive_id')}: {exc}"
                ) from exc
        candidates = [
            game
            for game in _merged_games(parsed_logs)
            if str(game.match_id or "") == str(stored_game.match_id or "")
        ]
        if not candidates:
            raise AppError(
                "The linked immutable archives no longer produced this match under the current parser; "
                "the stored canonical detail was left unchanged.",
                status="409 Conflict",
            )
        candidate_game = max(candidates, key=_game_reprocessing_score)
        current_summary = stored_game.detail.get("game") or {}
        redact_names = current_summary.get("player_name") == "redacted"
        candidate_detail = game_detail_payload(
            stored_game.game_index,
            candidate_game,
            max_pivots=8,
            redact_names=redact_names,
        )
        provenance = game_provenance(
            catalog_fingerprint=catalog_fingerprint,
            archives=archives,
        )
        candidate_detail["provenance"] = provenance
        result = self.store.promote_game_detail_if_richer(
            import_id,
            stored_game.game_index,
            candidate_detail,
            reason=str(payload.get("reason") or "manual_raw_archive_reprocess"),
            dry_run=bool(payload.get("dry_run")),
        )
        return {
            "schema": "replaycoach.game-reprocessing.v1",
            "import_id": import_id,
            "game_index": stored_game.game_index,
            "match_id": stored_game.match_id,
            "dry_run": bool(payload.get("dry_run")),
            "archive_ids": [archive.get("archive_id") for archive in archives],
            "source_archive_sha256s": provenance["source_archive_sha256s"],
            "parser_contract_version": PARSER_CONTRACT_VERSION,
            "catalog_fingerprint": catalog_fingerprint,
            **result,
        }

    def _archives_for_game(
        self,
        import_id: str,
        detail: dict[str, Any],
    ) -> list[dict[str, Any]]:
        archives: list[dict[str, Any]] = []
        provenance = detail.get("provenance") if isinstance(detail.get("provenance"), dict) else {}
        for source in provenance.get("source_archives") or []:
            if not isinstance(source, dict) or not source.get("archive_id"):
                continue
            archive = self.store.get_raw_log_archive(str(source["archive_id"]))
            if archive is not None:
                archives.append(archive)
        if not archives:
            archives.extend(self.store.list_raw_log_archives_for_import(import_id))
        if not archives:
            import_payload = self.store.get_import_payload(import_id) or {}
            for source in import_payload.get("archives") or []:
                if not isinstance(source, dict) or not source.get("archive_id"):
                    continue
                archive = self.store.get_raw_log_archive(str(source["archive_id"]))
                if archive is not None:
                    archives.append(archive)
        unique: dict[str, dict[str, Any]] = {}
        for archive in archives:
            key = str(archive.get("archive_id") or archive.get("sha256") or "")
            if key:
                unique[key] = archive
        return sorted(
            unique.values(),
            key=lambda item: (str(item.get("captured_at") or ""), str(item.get("archive_id") or "")),
        )

    def _dedupe_import_games(
        self,
        games: list[GameSummary],
        *,
        redact_names: bool,
        provenance: dict[str, Any],
    ) -> tuple[list[GameSummary], list[dict[str, Any]]]:
        existing = self.store.best_existing_games_for_match_ids([game.match_id for game in games])
        kept: list[GameSummary] = []
        skipped: list[dict[str, Any]] = []
        seen_in_import: set[str] = set()
        for game in games:
            match_id = str(game.match_id or "")
            if not match_id:
                kept.append(game)
                continue
            existing_game = existing.get(match_id)
            if existing_game is not None:
                candidate_detail = game_detail_payload(
                    int(existing_game["game_index"]),
                    game,
                    max_pivots=8,
                    redact_names=redact_names,
                )
                candidate_detail["provenance"] = provenance
                reprocessing = self.store.promote_game_detail_if_richer(
                    str(existing_game["import_id"]),
                    int(existing_game["game_index"]),
                    candidate_detail,
                    reason="duplicate_import_reparse",
                )
                skipped.append(
                    {
                        "reason": "already_saved",
                        "game": game_summary_payload(len(kept) + len(skipped), game, redact_names=redact_names),
                        "existing": existing_game,
                        "reprocessing": reprocessing,
                    }
                )
                continue
            if match_id in seen_in_import:
                skipped.append(
                    {
                        "reason": "duplicate_in_import",
                        "game": game_summary_payload(len(kept) + len(skipped), game, redact_names=redact_names),
                    }
                )
                continue
            seen_in_import.add(match_id)
            kept.append(game)
        return kept, skipped

    def _persist_session_import(self, import_id: str, session: ImportSession) -> None:
        if session.persisted:
            return
        session.persisted = True
        game_details = [
            {
                **game_detail_payload(
                    index,
                    game,
                    max_pivots=8,
                    redact_names=session.redact_names,
                ),
                "provenance": session.game_provenance,
            }
            for index, game in enumerate(session.games)
        ]
        try:
            self.store.save_import(
                import_id,
                self._session_import_payload(import_id, session),
                game_details,
            )
        except Exception:
            session.persisted = False
            raise

    def _read_import_path(
        self,
        path: str,
        environ: WSGIEnvironment,
        method: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        parts = [part for part in path.split("/") if part]
        if len(parts) < 3 or parts[:2] != ["api", "imports"]:
            raise AppError("Route not found.", status="404 Not Found")
        import_id = parts[2]
        session = self._get_session(import_id)
        if session is None:
            return self._read_stored_import_path(import_id, parts, method, payload, environ)

        if method == "GET" and len(parts) == 3:
            return self._session_import_payload(import_id, session)

        if method == "GET" and len(parts) == 4 and parts[3] == "validation-report":
            return validation_report_export_payload(
                self._session_import_payload(import_id, session)
            )

        if method == "GET" and len(parts) == 5 and parts[3] == "games":
            game_index = _parse_game_index(parts[4], session.games)
            max_pivots = _query_int(environ, "max_pivots", default=6)
            review_transport = _query_str(environ, "transport", "") == "review-v2"
            detail = game_detail_payload(
                game_index,
                session.games[game_index],
                max_pivots=max_pivots,
                redact_names=session.redact_names,
            )
            if review_transport:
                detail = compact_review_payload(detail)
            artifact_loader = (
                self.store.list_external_replay_artifact_summaries
                if review_transport
                else self.store.list_external_replay_artifacts
            )
            detail["external_artifacts"] = artifact_loader(import_id, game_index)
            return detail

        if (
            method == "GET"
            and len(parts) == 7
            and parts[3] == "games"
            and parts[5] == "snapshots"
        ):
            game_index = _parse_game_index(parts[4], session.games)
            snapshots = session.games[game_index].snapshots
            selector = parts[6]
            if selector == "latest" and snapshots:
                snapshot_index = len(snapshots) - 1
            elif selector.isdigit() and int(selector) < len(snapshots):
                snapshot_index = int(selector)
            else:
                raise AppError("Snapshot was not found.", status="404 Not Found")
            return {
                "snapshot": snapshot_payload(snapshots[snapshot_index], index=snapshot_index),
                "transport": {"version": 2, "lazy_snapshot": True},
            }

        if method == "GET" and len(parts) == 6 and parts[3] == "games" and parts[5] == "report":
            game_index = _parse_game_index(parts[4], session.games)
            detail = game_detail_payload(
                game_index,
                session.games[game_index],
                max_pivots=8,
                redact_names=session.redact_names,
            )
            return report_export_payload(detail)

        if method == "GET" and len(parts) == 6 and parts[3] == "games" and parts[5] == "privacy-preview":
            game_index = _parse_game_index(parts[4], session.games)
            detail = game_detail_payload(
                game_index,
                session.games[game_index],
                max_pivots=8,
                redact_names=session.redact_names,
            )
            artifacts = self.store.list_external_replay_artifacts(import_id, game_index)
            context = self._context_for_detail(detail)
            packet_preview = coach_packet_preview_payload(
                self._session_import_payload(import_id, session),
                detail,
                artifacts,
                meta_snapshot=context["meta_snapshot"],
                removal_snapshot=self._removal_snapshot_for_packet(
                    import_id,
                    game_index,
                    session.games[game_index].match_id,
                ),
                card_catalog=_load_card_catalog(None, use_default=True),
            )
            return privacy_preview_payload(
                detail,
                artifacts,
                context["meta_snapshot"],
                import_payload=self._session_import_payload(import_id, session),
                packet_preview=packet_preview,
            )

        if method == "GET" and len(parts) == 6 and parts[3] == "games" and parts[5] == "coach-packet":
            game_index = _parse_game_index(parts[4], session.games)
            detail = game_detail_payload(
                game_index,
                session.games[game_index],
                max_pivots=8,
                redact_names=session.redact_names,
            )
            artifacts = self.store.list_external_replay_artifacts(import_id, game_index)
            detail["external_artifacts"] = artifacts
            context = self._context_for_detail(detail)
            return coach_packet_export_payload(
                self._session_import_payload(import_id, session),
                detail,
                artifacts,
                meta_snapshot=context["meta_snapshot"],
                removal_snapshot=self._removal_snapshot_for_packet(
                    import_id,
                    game_index,
                    session.games[game_index].match_id,
                ),
                card_catalog=_load_card_catalog(None, use_default=True),
            )

        if method in {"GET", "POST"} and len(parts) == 6 and parts[3] == "games" and parts[5] == "coach-packet-bundle":
            game_index = _parse_game_index(parts[4], session.games)
            self._persist_session_import(import_id, session)
            detail = game_detail_payload(
                game_index,
                session.games[game_index],
                max_pivots=8,
                redact_names=session.redact_names,
            )
            artifacts = self.store.list_external_replay_artifacts(import_id, game_index)
            detail["external_artifacts"] = artifacts
            context = self._context_for_detail(detail)
            bundle = coach_packet_bundle_payload(
                self._session_import_payload(import_id, session),
                detail,
                artifacts,
                meta_snapshot=context["meta_snapshot"],
                removal_snapshot=self._removal_snapshot_for_packet(
                    import_id,
                    game_index,
                    session.games[game_index].match_id,
                ),
                card_catalog=_load_card_catalog(None, use_default=True),
            )
            bundle["export"] = self._save_coach_packet_export(
                import_id,
                game_index,
                session.games[game_index].match_id,
                bundle,
                redacted=True,
            )
            return bundle

        if method == "POST" and len(parts) == 6 and parts[3] == "games" and parts[5] == "untapped-replay":
            game_index = _parse_game_index(parts[4], session.games)
            self._persist_session_import(import_id, session)
            return self._attach_untapped_replay(
                import_id=import_id,
                game_index=game_index,
                match_id=session.games[game_index].match_id,
                local_game=game_summary_payload(
                    game_index,
                    session.games[game_index],
                    redact_names=True,
                ),
                payload=payload,
            )

        raise AppError("Route not found.", status="404 Not Found")

    def _read_stored_import_path(
        self,
        import_id: str,
        parts: list[str],
        method: str,
        payload: dict[str, Any],
        environ: WSGIEnvironment,
    ) -> dict[str, Any]:
        if method == "GET" and len(parts) == 3:
            stored_import = self.store.get_import_payload(import_id)
            if stored_import is None:
                raise AppError("Import was not found.", status="404 Not Found")
            return stored_import

        if method == "GET" and len(parts) == 4 and parts[3] == "validation-report":
            stored_import = self.store.get_import_payload(import_id)
            if stored_import is None:
                raise AppError("Import was not found.", status="404 Not Found")
            return validation_report_export_payload(stored_import)

        if method == "GET" and len(parts) == 5 and parts[3] == "games":
            review_transport = _query_str(environ, "transport", "") == "review-v2"
            if review_transport:
                stored_game = self.store.get_game_review(import_id, parts[4])
            else:
                stored_game = self.store.get_game(import_id, parts[4])
            if stored_game is None:
                raise AppError("Game was not found.", status="404 Not Found")
            artifact_loader = (
                self.store.list_external_replay_artifact_summaries
                if review_transport
                else self.store.list_external_replay_artifacts
            )
            stored_game.detail["external_artifacts"] = artifact_loader(
                import_id, stored_game.game_index
            )
            return stored_game.detail

        if (
            method == "GET"
            and len(parts) == 7
            and parts[3] == "games"
            and parts[5] == "snapshots"
        ):
            snapshot = self.store.get_game_snapshot(import_id, parts[4], parts[6])
            if snapshot is None:
                raise AppError("Snapshot was not found.", status="404 Not Found")
            return {
                "snapshot": snapshot,
                "transport": {"version": 2, "lazy_snapshot": True},
            }

        if method == "GET" and len(parts) == 6 and parts[3] == "games" and parts[5] == "report":
            stored_game = self.store.get_game(import_id, parts[4])
            if stored_game is None:
                raise AppError("Game was not found.", status="404 Not Found")
            return report_export_payload(stored_game.detail)

        if method == "GET" and len(parts) == 6 and parts[3] == "games" and parts[5] == "privacy-preview":
            stored_game = self.store.get_game(import_id, parts[4])
            if stored_game is None:
                raise AppError("Game was not found.", status="404 Not Found")
            artifacts = self.store.list_external_replay_artifacts(
                import_id,
                stored_game.game_index,
            )
            context = self._context_for_detail(stored_game.detail)
            stored_import = self.store.get_import_payload(import_id) or {}
            packet_preview = coach_packet_preview_payload(
                stored_import,
                stored_game.detail,
                artifacts,
                meta_snapshot=context["meta_snapshot"],
                removal_snapshot=self._removal_snapshot_for_packet(
                    import_id,
                    stored_game.game_index,
                    stored_game.match_id,
                ),
                card_catalog=_load_card_catalog(None, use_default=True),
            )
            return privacy_preview_payload(
                stored_game.detail,
                artifacts,
                context["meta_snapshot"],
                import_payload=stored_import,
                packet_preview=packet_preview,
            )

        if method == "GET" and len(parts) == 6 and parts[3] == "games" and parts[5] == "coach-packet":
            stored_import = self.store.get_import_payload(import_id)
            stored_game = self.store.get_game(import_id, parts[4])
            if stored_import is None or stored_game is None:
                raise AppError("Game was not found.", status="404 Not Found")
            artifacts = self.store.list_external_replay_artifacts(
                import_id,
                stored_game.game_index,
            )
            stored_game.detail["external_artifacts"] = artifacts
            context = self._context_for_detail(stored_game.detail)
            return coach_packet_export_payload(
                stored_import,
                stored_game.detail,
                artifacts,
                meta_snapshot=context["meta_snapshot"],
                removal_snapshot=self._removal_snapshot_for_packet(
                    import_id,
                    stored_game.game_index,
                    stored_game.match_id,
                ),
                card_catalog=_load_card_catalog(None, use_default=True),
            )

        if method in {"GET", "POST"} and len(parts) == 6 and parts[3] == "games" and parts[5] == "coach-packet-bundle":
            stored_import = self.store.get_import_payload(import_id)
            stored_game = self.store.get_game(import_id, parts[4])
            if stored_import is None or stored_game is None:
                raise AppError("Game was not found.", status="404 Not Found")
            artifacts = self.store.list_external_replay_artifacts(
                import_id,
                stored_game.game_index,
            )
            stored_game.detail["external_artifacts"] = artifacts
            context = self._context_for_detail(stored_game.detail)
            bundle = coach_packet_bundle_payload(
                stored_import,
                stored_game.detail,
                artifacts,
                meta_snapshot=context["meta_snapshot"],
                removal_snapshot=self._removal_snapshot_for_packet(
                    import_id,
                    stored_game.game_index,
                    stored_game.match_id,
                ),
                card_catalog=_load_card_catalog(None, use_default=True),
            )
            bundle["export"] = self._save_coach_packet_export(
                import_id,
                stored_game.game_index,
                stored_game.match_id,
                bundle,
                redacted=True,
            )
            return bundle

        if method == "POST" and len(parts) == 6 and parts[3] == "games" and parts[5] == "untapped-replay":
            stored_game = self.store.get_game(import_id, parts[4])
            if stored_game is None:
                raise AppError("Game was not found.", status="404 Not Found")
            return self._attach_untapped_replay(
                import_id=import_id,
                game_index=stored_game.game_index,
                match_id=stored_game.match_id,
                local_game=stored_game.detail.get("game") or {},
                payload=payload,
            )

        raise AppError("Import was not found.", status="404 Not Found")

    def _auto_attach_untapped_companion_replays(
        self,
        import_id: str,
        session: ImportSession,
        attach_replays: bool,
    ) -> None:
        paths = default_untapped_companion_log_paths()
        archives: list[dict[str, Any]] = []
        warnings: list[str] = []
        if paths:
            try:
                archives = self._archive_path_list(
                    paths,
                    session_label="untapped-companion",
                    ingested_import_id=import_id,
                )
            except AppError as exc:
                warnings.append(str(exc))
        session.companion_archives = archives

        discovery = discover_untapped_companion_replays(paths)
        reference_by_match_id = discovery.by_match_id()
        candidates = self._untapped_attach_candidates(
            import_id=import_id,
            session=session,
            reference_by_match_id=reference_by_match_id,
        )

        matched: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        attached_count = 0
        skipped_already_attached = 0
        privacy_notes = (
            "Replay URL was discovered from local Untapped Companion text logs; "
            "no Untapped credentials, cookies, or browser storage were read or stored."
        )
        for candidate in candidates:
            match_id = str(candidate.get("match_id") or "")
            reference = reference_by_match_id.get(match_id)
            if reference is None or not match_id:
                continue
            matched.append(
                {
                    "import_id": candidate.get("import_id"),
                    "game_index": candidate.get("game_index"),
                    "match_id": match_id,
                    "short_id": reference.short_id,
                    "replay_url": reference.replay_url,
                    "upload_timestamp": reference.upload_timestamp,
                    "candidate_source": candidate.get("source"),
                }
            )
            if not attach_replays:
                continue
            if self.store.has_external_replay_for_match_id(match_id):
                skipped_already_attached += 1
                continue
            try:
                self._attach_untapped_replay_from_url(
                    import_id=str(candidate["import_id"]),
                    game_index=int(candidate["game_index"]),
                    match_id=match_id,
                    local_game=candidate.get("local_game") if isinstance(candidate.get("local_game"), dict) else {},
                    url=reference.replay_url,
                    source_type="untapped_companion_local_log",
                    privacy_notes=privacy_notes,
                )
                attached_count += 1
            except AppError as exc:
                failed.append(
                    {
                        "match_id": match_id,
                        "import_id": str(candidate.get("import_id") or ""),
                        "game_index": str(candidate.get("game_index")),
                        "replay_url": reference.replay_url,
                        "error": exc.message,
                        "candidate_source": str(candidate.get("source") or ""),
                    }
                )

        session.untapped_replay_discovery = {
            "enabled": True,
            "source": "untapped_companion_logs",
            "log_paths": [str(path) for path in paths],
            "scanned_log_count": len(discovery.scanned_paths),
            "archived_log_count": len(archives),
            "reference_count": len(discovery.references),
            "candidate_count": len(candidates),
            "matched_count": len(matched),
            "attached_count": attached_count,
            "skipped_already_attached": skipped_already_attached,
            "matched": matched,
            "failed": failed,
            "warnings": [*discovery.warnings, *warnings],
            "missing_log_paths": discovery.missing_paths,
        }

    def _untapped_attach_candidates(
        self,
        *,
        import_id: str,
        session: ImportSession,
        reference_by_match_id: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Build unique attach targets: new games, saved duplicates, stored missing-artifact games."""
        candidates: list[dict[str, Any]] = []
        seen_match_ids: set[str] = set()

        def add_candidate(
            *,
            target_import_id: str,
            game_index: int,
            match_id: str,
            local_game: dict[str, Any],
            source: str,
        ) -> None:
            mid = str(match_id or "").strip()
            if not mid or mid not in reference_by_match_id or mid in seen_match_ids:
                return
            seen_match_ids.add(mid)
            candidates.append(
                {
                    "import_id": target_import_id,
                    "game_index": int(game_index),
                    "match_id": mid,
                    "local_game": local_game,
                    "source": source,
                }
            )

        # 1) Newly imported session games.
        for game_index, game in enumerate(session.games):
            add_candidate(
                target_import_id=import_id,
                game_index=game_index,
                match_id=str(game.match_id or ""),
                local_game=game_summary_payload(game_index, game, redact_names=True),
                source="import_session",
            )

        # 2) Duplicates already saved: still attach if that match has no artifact yet.
        for duplicate in session.duplicate_games:
            if not isinstance(duplicate, dict) or duplicate.get("reason") != "already_saved":
                continue
            existing = duplicate.get("existing") if isinstance(duplicate.get("existing"), dict) else {}
            mid = str(existing.get("match_id") or "")
            if not mid or mid not in reference_by_match_id:
                continue
            if int(existing.get("external_artifact_count") or 0) > 0:
                continue
            existing_import_id = str(existing.get("import_id") or "")
            if not existing_import_id or existing.get("game_index") is None:
                continue
            local_game = duplicate.get("game") if isinstance(duplicate.get("game"), dict) else {}
            add_candidate(
                target_import_id=existing_import_id,
                game_index=int(existing["game_index"]),
                match_id=mid,
                local_game=local_game,
                source="duplicate_existing",
            )

        # 3) Backfill any stored games missing artifacts when Companion knows the match.
        try:
            missing_rows = self.store.list_games_missing_external_replay_artifacts(limit=500)
        except Exception:
            missing_rows = []
        for row in missing_rows:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("match_id") or "")
            if not mid or mid not in reference_by_match_id or mid in seen_match_ids:
                continue
            row_import_id = str(row.get("import_id") or "")
            if not row_import_id or row.get("game_index") is None:
                continue
            local_game: dict[str, Any] = {}
            stored = self.store.get_game(row_import_id, str(int(row["game_index"])))
            if stored is not None and isinstance(stored.detail, dict):
                game_block = stored.detail.get("game")
                if isinstance(game_block, dict):
                    local_game = game_block
            add_candidate(
                target_import_id=row_import_id,
                game_index=int(row["game_index"]),
                match_id=mid,
                local_game=local_game,
                source="stored_backfill",
            )

        return candidates

    def _attach_untapped_replay(
        self,
        import_id: str,
        game_index: int,
        match_id: str,
        local_game: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        url = _optional_str(payload.get("url"))
        if not url:
            raise AppError("Untapped replay URL is required.")
        return self._attach_untapped_replay_from_url(
            import_id=import_id,
            game_index=game_index,
            match_id=match_id,
            local_game=local_game,
            url=url,
            source_type="untapped_url",
            privacy_notes="Fetched from a user-submitted public Untapped replay URL; no Untapped credentials were stored.",
        )

    def _attach_untapped_replay_from_url(
        self,
        import_id: str,
        game_index: int,
        match_id: str,
        local_game: dict[str, Any],
        url: str,
        source_type: str,
        privacy_notes: str,
    ) -> dict[str, Any]:
        try:
            replay = fetch_untapped_replay_payload(url)
        except UntappedReplayError as exc:
            raise AppError(str(exc)) from exc
        card_catalog = _load_card_catalog(None, use_default=True)
        try:
            parsed = ArenaLogParser(card_catalog=card_catalog).parse_text(
                untapped_log_text(replay),
                path=f"untapped:{replay.short_id}",
            )
        except Exception as exc:  # Defensive boundary for frontend-discovered third-party replay payloads.
            raise AppError(f"Untapped replay log could not be parsed: {exc}") from exc
        summaries = [
            game_summary_payload(index, game, redact_names=True)
            for index, game in enumerate(parsed.games)
        ]
        corroboration = _corroborate_untapped_games(match_id, parsed.games)
        matched_detail = None
        matched_index = corroboration.get("matched_game_index")
        if isinstance(matched_index, int) and 0 <= matched_index < len(parsed.games):
            matched_detail = game_detail_payload(
                matched_index,
                parsed.games[matched_index],
                max_pivots=6,
                redact_names=True,
            )
        replay_summary = untapped_payload_summary(replay)
        artifact = {
            "artifact_id": _new_token("art"),
            "import_id": import_id,
            "game_index": game_index,
            "match_id": match_id,
            "source_type": source_type,
            "source_url": replay.source_url,
            "captured_at": _utc_now(),
            "raw_text": None,
            "file_path": None,
            "parsed_payload": {
                "summary": replay_summary,
                "schema_diagnostics": replay_summary.get("schema_diagnostics") or {},
                "parse_diagnostics": _untapped_parse_diagnostics(parsed),
                "decks": untapped_deck_payloads(replay),
                "parsed_games": summaries,
                "matched_game_detail": matched_detail,
                "corroboration": corroboration,
                "comparison": _replay_comparison(local_game, matched_detail),
                "quarantined_from_coaching": corroboration.get("status") != "matched",
            },
            "confidence": corroboration["confidence"],
            "privacy_notes": privacy_notes,
        }
        saved = self.store.save_external_replay_artifact(artifact)
        return {"artifact": saved}

    def _read_review_path(self, path: str, environ: WSGIEnvironment) -> dict[str, Any]:
        parts = [part for part in path.split("/") if part]
        if len(parts) < 3 or parts[:2] != ["api", "reviews"]:
            raise AppError("Route not found.", status="404 Not Found")
        import_id = parts[2]
        translated_parts = ["api", "imports", *parts[2:]]
        return self._read_stored_import_path(import_id, translated_parts, "GET", {}, environ)

    def _delete_review_path(self, path: str) -> dict[str, Any]:
        parts = [part for part in path.split("/") if part]
        if len(parts) != 3 or parts[:2] != ["api", "reviews"]:
            raise AppError("Route not found.", status="404 Not Found")
        import_id = parts[2]
        deleted = self.store.delete_import(import_id)
        if deleted is None:
            raise AppError("Saved review was not found.", status="404 Not Found")
        with self._session_lock:
            self.sessions.pop(import_id, None)
        self._unlink_export_files(deleted.get("llm_exports") or [])
        self._unlink_external_artifact_files(deleted.get("external_replay_artifacts") or [])
        return {
            "deleted_review": deleted,
            "reviews": self.store.list_imports(),
            "exports": self.store.list_llm_exports(),
            "export_summary": self.store.llm_export_summary(),
        }

    def _session_import_payload(
        self,
        import_id: str,
        session: ImportSession,
    ) -> dict[str, Any]:
        return {
            "import_id": import_id,
            "path": session.path,
            "paths": session.paths,
            "archives": session.archives,
            "untapped_companion": {
                "archives": session.companion_archives,
                "discovery": session.untapped_replay_discovery,
            },
            "entries": session.entries,
            "json_entries": session.json_entries,
            "detailed_logs": session.detailed_logs,
            "card_records": session.card_records,
            "persisted": session.persisted,
            "validation_report": session.validation_report,
            "backend_provenance": session.game_provenance,
            "duplicate_games": session.duplicate_games,
            "duplicate_game_count": len(session.duplicate_games),
            "games": [
                game_summary_payload(
                    index,
                    game,
                    redact_names=session.redact_names,
                )
                for index, game in enumerate(session.games)
            ],
        }


def create_app(
    store: ReviewStore | None = None,
) -> WSGIApplication:
    return ReplayCoachApp(store=store)


def run_app(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = False) -> None:
    app = create_app()
    with make_server(host, port, app, server_class=ThreadingWSGIServer) as server:
        url = f"http://{host}:{port}"
        print(f"MTG Arena Replay Coach running at {url}")
        print("Press Ctrl+C to stop.")
        if open_browser:
            webbrowser.open(url + "/")
        server.serve_forever()


SEASON_RESET_PATTERNS = (
    re.compile(r"\brank(?:ed)?\b.{0,100}\bseason\b.{0,100}\breset\b", re.IGNORECASE),
    re.compile(r"\bseason\b.{0,100}\brank(?:ed)?\b.{0,100}\breset\b", re.IGNORECASE),
    re.compile(r"\bseason\b.{0,100}\breset\b.{0,100}\b(?:rank|ladder|constructed|limited)\b", re.IGNORECASE),
    re.compile(r"\b(?:rank|ladder|constructed|limited)\b.{0,100}\bseason\b.{0,100}\breset\b", re.IGNORECASE),
)
SEASON_RESET_COMPACT_MARKERS = {
    "rankedseasonreset",
    "rankseasonreset",
    "rankedseasonended",
    "seasonresetnotification",
    "seasonresetmessage",
}


def _season_reset_detection(parsed_logs: list[ParsedLog]) -> dict[str, Any]:
    evidence: list[dict[str, Any]] = []
    for parsed in parsed_logs:
        for entry in parsed.entries:
            candidate = _season_reset_candidate_text(entry.body, entry.payload)
            matched_pattern = _season_reset_pattern(candidate)
            if matched_pattern is None:
                continue
            evidence.append(
                {
                    "path": str(parsed.path),
                    "entry_index": entry.index,
                    "raw_time": entry.raw_time,
                    "source": entry.source,
                    "match": matched_pattern,
                    "excerpt": _excerpt(entry.body, matched_pattern),
                }
            )
            if len(evidence) >= 5:
                break
        if len(evidence) >= 5:
            break
    return {
        "detected": bool(evidence),
        "confidence": "explicit" if evidence else "none",
        "evidence": evidence,
        "requires_confirmation": bool(evidence),
        "action": "backup_and_clear_app_history_before_import",
        "clears": [
            "saved_reviews",
            "raw_log_archives",
            "coach_packet_exports",
            "external_replay_artifacts",
            "removal_analytics_cache",
        ],
        "keeps": ["card_database", "app_settings", "backups"],
        "refreshes": ["untapped_meta"],
    }


def _manual_season_reset_detection() -> dict[str, Any]:
    return {
        "detected": True,
        "confidence": "manual",
        "evidence": [],
        "requires_confirmation": True,
        "action": "manual_backup_and_clear_app_history",
        "clears": [
            "saved_reviews",
            "raw_log_archives",
            "coach_packet_exports",
            "external_replay_artifacts",
            "removal_analytics_cache",
        ],
        "keeps": ["card_database", "app_settings", "backups"],
        "refreshes": ["untapped_meta"],
        "source": "settings_manual",
    }


def _season_reset_candidate_text(body: str, payload: Any) -> str:
    parts = [body]
    if payload is not None:
        try:
            parts.append(json.dumps(payload, sort_keys=True))
        except TypeError:
            parts.append(str(payload))
        parts.extend(_json_key_paths(payload))
    text = "\n".join(part for part in parts if part)
    return re.sub(r"([a-z])([A-Z])", r"\1 \2", text)


def _season_reset_pattern(text: str) -> str | None:
    compact = re.sub(r"[^a-z0-9]+", "", text.lower())
    for marker in SEASON_RESET_COMPACT_MARKERS:
        if marker in compact:
            return marker
    for pattern in SEASON_RESET_PATTERNS:
        if pattern.search(text):
            return pattern.pattern
    return None


def _json_key_paths(value: Any, prefix: str = "", limit: int = 80) -> list[str]:
    if limit <= 0:
        return []
    if isinstance(value, dict):
        result: list[str] = []
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            result.append(path)
            result.extend(_json_key_paths(item, path, limit=limit - len(result)))
            if len(result) >= limit:
                return result[:limit]
        return result
    if isinstance(value, list):
        result = []
        for index, item in enumerate(value[:12]):
            result.extend(_json_key_paths(item, f"{prefix}[{index}]" if prefix else f"[{index}]", limit=limit - len(result)))
            if len(result) >= limit:
                return result[:limit]
        return result
    return []


def _excerpt(text: str, pattern_text: str, radius: int = 140) -> str:
    normalized = " ".join(str(text or "").split())
    if not normalized:
        return ""
    match = None
    if pattern_text in SEASON_RESET_COMPACT_MARKERS:
        lowered = re.sub(r"([a-z])([A-Z])", r"\1 \2", normalized).lower()
        match = re.search(r"season.{0,80}(reset|ended)|rank.{0,80}season", lowered)
    else:
        try:
            match = re.compile(pattern_text, re.IGNORECASE).search(normalized)
        except re.error:
            match = None
    if match is None:
        return normalized[: radius * 2].strip()
    start = max(0, match.start() - radius)
    end = min(len(normalized), match.end() + radius)
    prefix = "..." if start else ""
    suffix = "..." if end < len(normalized) else ""
    return f"{prefix}{normalized[start:end].strip()}{suffix}"


def _filtered_games(
    games: list[GameSummary],
    standard_ranked_only: bool,
    losses_only: bool,
) -> list[GameSummary]:
    filtered = games
    if standard_ranked_only:
        filtered = [game for game in filtered if game.ranked_bo1_standard_candidate]
    if losses_only:
        filtered = [game for game in filtered if game.result == "lost"]
    return newest_games_first(filtered)


def _resolve_log_path(path_arg: str | None) -> Path:
    return _resolve_log_paths(path_arg, include_previous_logs=False)[0]


def _resolve_log_paths(
    path_arg: str | None,
    include_previous_logs: bool,
) -> list[Path]:
    default_paths = default_log_paths()
    if path_arg:
        path = Path(os.path.expanduser(path_arg))
        if not _checked_exists(path):
            raise AppError(f"Log file was not found: {path}")
        paths = [path]
        if include_previous_logs and default_paths and _same_path(path, default_paths[0]):
            for default_path in default_paths[1:]:
                if _checked_exists(default_path) and not any(
                    _same_path(default_path, existing) for existing in paths
                ):
                    paths.append(default_path)
        return paths

    existing_defaults = [path for path in default_paths if _checked_exists(path)]
    if existing_defaults:
        return existing_defaults if include_previous_logs else [existing_defaults[0]]
    checked = ", ".join(str(path) for path in default_paths)
    raise AppError(f"No default MTG Arena log was found. Checked: {checked}")


def _checked_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError as exc:
        raise AppError(f"Could not access log file {path}: {exc}") from exc


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _merged_games(parsed_logs: list[ParsedLog]) -> list[GameSummary]:
    games: list[GameSummary] = []
    seen_match_ids: set[str] = set()
    for parsed in parsed_logs:
        for game in parsed.games:
            if game.match_id in seen_match_ids:
                continue
            seen_match_ids.add(game.match_id)
            games.append(game)
    return games


def _combined_detailed_logs(parsed_logs: list[ParsedLog]) -> str:
    values = {parsed.detailed_logs for parsed in parsed_logs}
    if not values:
        return "unknown"
    if len(values) == 1:
        return next(iter(values))
    if "enabled" in values and values <= {"enabled", "unknown"}:
        return "enabled"
    return "mixed"


def _corroborate_untapped_games(match_id: str, games: list[GameSummary]) -> dict[str, Any]:
    notes: list[str] = []
    for index, game in enumerate(games):
        if game.match_id == match_id:
            return {
                "status": "matched",
                "confidence": "high",
                "matched_game_index": index,
                "matched_match_id": game.match_id,
                "usable_for_coaching": True,
                "notes": ["Untapped replay log contained the same match ID as the local Arena log."],
            }
    if len(games) == 1:
        game = games[0]
        if game.match_id != match_id:
            notes.append(
                "Untapped replay log contained one parsed game, but its match ID did not match the selected local game."
            )
        return {
            "status": "single_game_mismatch",
            "confidence": "low",
            "matched_game_index": None,
            "matched_match_id": game.match_id,
            "usable_for_coaching": False,
            "notes": notes,
        }
    return {
        "status": "not_matched",
        "confidence": "none",
        "matched_game_index": None,
        "matched_match_id": None,
        "usable_for_coaching": False,
        "notes": [
            "Untapped replay log did not contain a game with the selected local match ID.",
            f"Parsed {len(games)} game(s) from the Untapped replay payload.",
        ],
    }


def _untapped_parse_diagnostics(parsed: ParsedLog) -> dict[str, Any]:
    match_ids = [game.match_id for game in parsed.games if game.match_id]
    warnings = []
    if not parsed.games:
        warnings.append("The replay log parsed successfully but did not produce any completed game records.")
    if parsed.detailed_logs != "enabled":
        warnings.append(f"Replay log detailed logging status was {parsed.detailed_logs}.")
    return {
        "parser": "ArenaLogParser",
        "status": "parsed" if parsed.games else "no_games_parsed",
        "path": str(parsed.path),
        "entries": len(parsed.entries),
        "json_entries": parsed.json_entry_count,
        "detailed_logs": parsed.detailed_logs,
        "game_count": len(parsed.games),
        "match_ids": match_ids[:20],
        "warnings": warnings,
    }


def _meta_import_error_message(message: str, diagnostics: Any) -> str:
    if not isinstance(diagnostics, dict):
        return message
    parts = [
        f"{diagnostics.get('line_count', 0)} non-empty line(s)",
        f"{diagnostics.get('json_payload_count', 0)} JSON payload(s)",
        f"{diagnostics.get('metadata_line_count', 0)} metadata line(s)",
        f"{diagnostics.get('ignored_line_count', 0)} ignored line(s)",
    ]
    warnings = diagnostics.get("warnings") if isinstance(diagnostics.get("warnings"), list) else []
    warning_text = "; ".join(str(warning) for warning in warnings if warning)
    suffix = f" Parsed source shape: {', '.join(parts)}."
    if warning_text:
        suffix += f" {warning_text}"
    return message + suffix


def _replay_comparison(
    local_game: dict[str, Any],
    replay_detail: dict[str, Any] | None,
) -> dict[str, list[str]]:
    confirmed: list[str] = []
    arena_only: list[str] = []
    untapped_only: list[str] = []
    conflicts: list[str] = []
    replay_game = replay_detail.get("game") if isinstance(replay_detail, dict) else None
    if not isinstance(replay_game, dict):
        arena_only.append("Local Arena log parsed, but no matching Untapped replay game was parsed.")
        return {
            "confirmed_by_both": confirmed,
            "arena_log_only": arena_only,
            "untapped_replay_only": untapped_only,
            "conflicts": conflicts,
        }

    _compare_field("match_id", "Match ID", local_game, replay_game, confirmed, conflicts)
    _compare_field("result", "Result", local_game, replay_game, confirmed, conflicts)
    _compare_queue_field(local_game, replay_game, confirmed, conflicts)
    _compare_field("max_turn", "Turn count", local_game, replay_game, confirmed, conflicts)
    _compare_count_field("snapshot_count", "Board snapshots", local_game, replay_game, confirmed, conflicts)
    _compare_count_field("reduced_timeline_count", "Game timeline events", local_game, replay_game, confirmed, conflicts)
    if local_game.get("deck_card_count"):
        confirmed.append(f"Arena log contains local deck with {local_game['deck_card_count']} cards.")
    else:
        arena_only.append("Local Arena log did not recover the full local deck list.")
    if replay_game.get("deck_card_count"):
        untapped_only.append(f"Untapped replay parser recovered {replay_game['deck_card_count']} local deck cards from replay log.")
    return {
        "confirmed_by_both": confirmed,
        "arena_log_only": arena_only,
        "untapped_replay_only": untapped_only,
        "conflicts": conflicts,
    }


def _compare_field(
    key: str,
    label: str,
    left: dict[str, Any],
    right: dict[str, Any],
    confirmed: list[str],
    conflicts: list[str],
) -> None:
    left_value = left.get(key)
    right_value = right.get(key)
    if left_value in (None, "") or right_value in (None, ""):
        return
    if left_value == right_value:
        confirmed.append(f"{label}: {left_value}")
    else:
        conflicts.append(f"{label}: Arena log has {left_value}; Untapped replay has {right_value}.")


def _compare_count_field(
    key: str,
    label: str,
    left: dict[str, Any],
    right: dict[str, Any],
    confirmed: list[str],
    conflicts: list[str],
) -> None:
    left_value = left.get(key)
    right_value = right.get(key)
    if not isinstance(left_value, int) or not isinstance(right_value, int):
        return
    if left_value == right_value:
        confirmed.append(f"{label}: {left_value}")
    else:
        conflicts.append(f"{label}: Arena log has {left_value}; Untapped replay has {right_value}.")


def _queue_match_tokens(value: Any) -> set[str]:
    text = str(value or "").lower()
    tokens: set[str] = set()
    current = ""
    for char in text:
        if char.isalnum():
            current += char
        elif current:
            tokens.add(current)
            current = ""
    if current:
        tokens.add(current)
    # Generic words that do not distinguish ranked BO1 Standard queue labels.
    return tokens - {"event", "constructed", "best", "of", "one", "bo1", "ranked", "queue"}


def _compare_queue_field(
    local_game: dict[str, Any],
    replay_game: dict[str, Any],
    confirmed: list[str],
    conflicts: list[str],
) -> None:
    left_value = local_game.get("queue")
    right_value = replay_game.get("queue")
    if left_value in (None, "") or right_value in (None, ""):
        return
    if left_value == right_value:
        confirmed.append(f"Queue: {left_value}")
        return
    left_tokens = _queue_match_tokens(left_value)
    right_tokens = _queue_match_tokens(right_value)
    # Treat e.g. "Ladder" and "Ladder Standard" as the same queue, not a conflict.
    if left_tokens and right_tokens and (
        left_tokens <= right_tokens
        or right_tokens <= left_tokens
        or (left_tokens & right_tokens)
    ):
        confirmed.append(f"Queue: {left_value} (matches Untapped \"{right_value}\")")
    else:
        conflicts.append(f"Queue: Arena log has {left_value}; Untapped replay has {right_value}.")


def _new_token(prefix: str) -> str:
    token = secrets.token_urlsafe(12).strip("-_") or secrets.token_hex(8)
    return f"{prefix}_{token}"


def _pipeline_stage(
    name: str,
    started: float,
    *,
    status: str = "completed",
    **details: Any,
) -> dict[str, Any]:
    return {
        "name": name,
        "status": status,
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        **details,
    }


def _pipeline_payload(
    started: float,
    stages: list[dict[str, Any]],
    *,
    core_evidence_committed: bool,
) -> dict[str, Any]:
    return {
        "schema": "replaycoach.import_pipeline.v1",
        "status": (
            "completed_with_optional_errors"
            if any(stage.get("status") == "failed_optional" for stage in stages)
            else "completed"
        ),
        "total_duration_ms": round((time.perf_counter() - started) * 1000, 2),
        "stages": stages,
        "retryable_optional_stages": ["optional_replay_enrichment", "removal_index"],
        "core_evidence_committed_before_optional_stages": core_evidence_committed,
    }


def _safe_download_filename(value: str) -> str:
    cleaned = "".join(
        character if character.isalnum() or character in {"-", "_", "."} else "-"
        for character in Path(value).name
    ).strip(".-_")
    return cleaned or "coach-packet.zip"


def _load_card_catalog(source: str | None, use_default: bool) -> CardCatalog | None:
    card_source = source
    if card_source is None and use_default and DEFAULT_CARD_DB_PATH.exists():
        card_source = str(DEFAULT_CARD_DB_PATH)
    if card_source is None:
        return None
    source_path = Path(card_source)
    try:
        stat = source_path.stat()
        fingerprint = (str(source_path.resolve()), int(stat.st_size), int(stat.st_mtime_ns))
    except OSError:
        fingerprint = None
    if fingerprint is not None:
        with _CARD_CATALOG_CACHE_LOCK:
            cached = _CARD_CATALOG_CACHE.get(fingerprint)
            if cached is not None:
                _CARD_CATALOG_CACHE.move_to_end(fingerprint)
                return cached
    try:
        catalog = CardCatalog.from_source(card_source)
    except (OSError, ValueError, EOFError, CardCatalogError) as exc:
        raise AppError(f"Could not load card database: {exc}") from exc
    if fingerprint is not None:
        with _CARD_CATALOG_CACHE_LOCK:
            _CARD_CATALOG_CACHE[fingerprint] = catalog
            _CARD_CATALOG_CACHE.move_to_end(fingerprint)
            while len(_CARD_CATALOG_CACHE) > MAX_CARD_CATALOG_CACHE_ENTRIES:
                _CARD_CATALOG_CACHE.popitem(last=False)
    return catalog


def _catalog_source_fingerprint(source: str | None, use_default: bool) -> str:
    card_source = source
    if card_source is None and use_default and DEFAULT_CARD_DB_PATH.exists():
        card_source = str(DEFAULT_CARD_DB_PATH)
    if card_source is None:
        return "none"
    source_path = Path(card_source)
    try:
        stat = source_path.stat()
        fingerprint = (str(source_path.resolve()), int(stat.st_size), int(stat.st_mtime_ns))
    except OSError:
        return "source-id-sha256:" + hashlib.sha256(str(card_source).encode("utf-8")).hexdigest()
    with _CARD_CATALOG_CACHE_LOCK:
        cached = _CARD_CATALOG_FINGERPRINT_CACHE.get(fingerprint)
        if cached is not None:
            _CARD_CATALOG_FINGERPRINT_CACHE.move_to_end(fingerprint)
            return cached
    value = "sha256:" + _sha256_file(source_path)
    with _CARD_CATALOG_CACHE_LOCK:
        _CARD_CATALOG_FINGERPRINT_CACHE[fingerprint] = value
        _CARD_CATALOG_FINGERPRINT_CACHE.move_to_end(fingerprint)
        while len(_CARD_CATALOG_FINGERPRINT_CACHE) > MAX_CARD_CATALOG_CACHE_ENTRIES:
            _CARD_CATALOG_FINGERPRINT_CACHE.popitem(last=False)
    return value


def _game_reprocessing_score(game: GameSummary) -> tuple[int, ...]:
    return (
        int(game.raw_event_count or 0),
        len(game.snapshots),
        len(game.reduced_timeline),
        len(game.timeline),
        sum(int(item.count or 0) for item in game.deck),
        len(game.deck),
    )


def _parse_game_index(selector: str, games: list[GameSummary]) -> int:
    try:
        index = int(selector)
    except ValueError:
        for index, game in enumerate(games):
            if game.match_id == selector:
                return index
        raise AppError(f"No game matched selector: {selector}", status="404 Not Found")
    if index < 0 or index >= len(games):
        raise AppError(f"No game matched index: {index}", status="404 Not Found")
    return index


def _default_paths_payload() -> list[dict[str, Any]]:
    payload = []
    for path in default_log_paths():
        item: dict[str, Any] = {
            "path": str(path),
            "status": "missing",
            "exists": False,
            "size": None,
            "modified_time_ns": None,
        }
        try:
            exists = path.exists()
        except OSError:
            item["status"] = "permission denied"
        else:
            item["exists"] = exists
            item["status"] = "exists" if exists else "missing"
            if exists:
                try:
                    stat = path.stat()
                except OSError:
                    item["status"] = "inaccessible"
                else:
                    item["size"] = stat.st_size
                    item["modified_time_ns"] = stat.st_mtime_ns
        payload.append(item)
    return payload


def _setup_payload() -> dict[str, Any]:
    card_db = _default_card_db_payload()
    return {
        "paths": _default_paths_payload(),
        "default_card_db": card_db,
    }


def _default_card_db_payload() -> dict[str, Any]:
    source = default_card_source()
    try:
        signature = local_card_source_signature(source)
    except OSError:
        signature = None
    try:
        card_db_modified = DEFAULT_CARD_DB_PATH.stat().st_mtime_ns
    except FileNotFoundError:
        card_db_modified = None
        card_db_status = "missing"
    except OSError:
        card_db_modified = None
        card_db_status = "inaccessible"
    else:
        try:
            catalog = _load_card_catalog(None, use_default=True)
        except AppError:
            catalog = None
        if not catalog:
            card_db_status = "invalid"
        elif signature is not None and signature != catalog.source_signature:
            card_db_status = "stale"
        else:
            card_db_status = "exists"
    return {
        "path": str(DEFAULT_CARD_DB_PATH),
        "exists": card_db_modified is not None,
        "status": card_db_status,
        "source": source,
        "modified_time_ns": card_db_modified,
        "source_modified_time_ns": signature["mtime_ns"] if signature else None,
    }


def _build_default_card_db(source: str) -> dict[str, Any]:
    try:
        catalog = build_card_catalog(source, DEFAULT_CARD_DB_PATH)
    except (OSError, ValueError, EOFError, CardCatalogError) as exc:
        raise AppError(f"Could not build card database: {exc}") from exc
    return {
        "path": str(DEFAULT_CARD_DB_PATH),
        "source": str(source),
        "record_count": len(catalog),
        "updated": True,
    }


def _read_json(environ: WSGIEnvironment) -> dict[str, Any]:
    length = int(environ.get("CONTENT_LENGTH") or "0")
    raw = environ["wsgi.input"].read(length) if length else b"{}"
    try:
        payload = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise AppError(f"Request body was not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise AppError("Request body must be a JSON object.")
    return payload


def _query_int(environ: WSGIEnvironment, key: str, default: int) -> int:
    query = parse_qs(environ.get("QUERY_STRING", ""))
    values = query.get(key)
    if not values:
        return default
    try:
        return int(values[0])
    except ValueError:
        return default


def _query_str(environ: WSGIEnvironment, key: str, default: str) -> str:
    query = parse_qs(environ.get("QUERY_STRING", ""))
    values = query.get(key)
    if not values:
        return default
    value = values[0]
    return value if isinstance(value, str) else default


def _query_bool(environ: WSGIEnvironment, key: str, default: bool) -> bool:
    query = parse_qs(environ.get("QUERY_STRING", ""))
    values = query.get(key)
    if not values:
        return default
    value = values[0].strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return default


def _readiness_item(identifier: str, label: str, status: str, detail: str) -> dict[str, str]:
    return {
        "id": identifier,
        "label": label,
        "status": status,
        "detail": detail,
    }


def _readiness_overall_status(items: list[dict[str, str]]) -> str:
    statuses = {item.get("status") for item in items}
    if "missing" in statuses:
        return "action_needed"
    if "warn" in statuses:
        return "warning"
    return "ready"


def _runtime_payload() -> dict[str, Any]:
    source_modified_current = _path_modified_time_ns(APP_RUNTIME_SOURCE_PATH)
    package_modified_current = _package_modified_time_ns(APP_RUNTIME_PACKAGE_PATH)
    return {
        "Status": "started",
        "app": "mtga_replay_coach",
        "runtime_contract_version": 1,
        "process_started_at": APP_RUNTIME_STARTED_AT,
        "source_path": str(APP_RUNTIME_SOURCE_PATH),
        "package_path": str(APP_RUNTIME_PACKAGE_PATH),
        "source_modified_time_ns_at_start": APP_RUNTIME_SOURCE_MODIFIED_TIME_NS_AT_START,
        "source_modified_time_ns_current": source_modified_current,
        "package_modified_time_ns_at_start": APP_RUNTIME_PACKAGE_MODIFIED_TIME_NS_AT_START,
        "package_modified_time_ns_current": package_modified_current,
        "source_stale": (
            APP_RUNTIME_SOURCE_MODIFIED_TIME_NS_AT_START is not None
            and source_modified_current is not None
            and APP_RUNTIME_SOURCE_MODIFIED_TIME_NS_AT_START != source_modified_current
        ),
        "package_stale": (
            APP_RUNTIME_PACKAGE_MODIFIED_TIME_NS_AT_START is not None
            and package_modified_current is not None
            and APP_RUNTIME_PACKAGE_MODIFIED_TIME_NS_AT_START != package_modified_current
        ),
        "required_ui_markers": {
            "workflow_nav": "workflow-nav" in INDEX_HTML,
            "untapped_replay": "Import Untapped replay" in INDEX_HTML,
            "meta_settings": 'id="meta-summary"' in INDEX_HTML,
            "removal_tab": 'data-workflow-target="removal"' in INDEX_HTML
            and 'id="removal-card-table"' in INDEX_HTML,
            "coach_packet": 'id="export-packet-button"' in INDEX_HTML,
        },
    }


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def _optional_str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_context_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return parsed.astimezone(timezone.utc)


def _json_response(
    start_response: StartResponse,
    payload: dict[str, Any],
    status: str = "200 OK",
) -> list[bytes]:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    start_response(
        status,
        [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
        ],
    )
    return [body]


def _text_response(
    start_response: StartResponse,
    text: str,
    content_type: str,
    status: str = "200 OK",
) -> list[bytes]:
    body = text.encode("utf-8")
    start_response(
        status,
        [
            ("Content-Type", f"{content_type}; charset=utf-8"),
            ("Content-Length", str(len(body))),
            # The UI is generated from these module strings and changes on every
            # server restart; never let the browser serve a stale cached copy.
            ("Cache-Control", "no-store, must-revalidate"),
        ],
    )
    return [body]


INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>MTG Arena Replay Coach</title>
  <link rel="stylesheet" href="/styles.css">
</head>
<body data-workflow-view="dashboard">
  <main class="app-shell">
    <aside class="sidebar">
      <div class="brand">
        <div class="brand-text">
          <h1>Replay Coach</h1>
        </div>
      </div>
      <nav class="workflow-nav" aria-label="Workflow">
        <button type="button" class="workflow-step active" data-workflow-target="dashboard"><span class="step-index">1</span><span class="step-label">Import</span></button>
        <button type="button" class="workflow-step" data-workflow-target="review"><span class="step-index">2</span><span class="step-label">Review</span></button>
        <button type="button" class="workflow-step" data-workflow-target="download"><span class="step-index">3</span><span class="step-label">Download</span></button>
        <button type="button" class="workflow-step" data-workflow-target="removal"><span class="step-index">4</span><span class="step-label">Removal</span></button>
        <button type="button" class="workflow-step" data-workflow-target="settings"><span class="step-index">5</span><span class="step-label">Settings</span></button>
      </nav>
      <div class="sidebar-health">
        <div class="pane-title">Status</div>
        <div id="setup-status" class="setup-status"></div>
      </div>
    </aside>

    <section class="stage">
      <section class="dashboard-detail workflow-panel" data-workflow-panel="dashboard" data-workflow-section="dashboard" aria-label="Import">
        <div class="hero">
          <div class="hero-text">
            <h2>Coach my ranked BO1 Standard games</h2>
            <p>Import your MTG Arena logs, review a game turn by turn, then download a packet to feed to a chatbot. Logs are archived automatically.</p>
          </div>
          <form id="import-form" class="import-form hero-import">
            <button type="submit" class="primary hero-cta">Import Arena logs</button>
          </form>
        </div>
        <div id="import-progress" class="import-progress" hidden>
          <div class="import-progress-head">
            <strong id="import-progress-title">Preparing import</strong>
            <span id="import-progress-percent">0%</span>
          </div>
          <div id="import-progress-track" class="progress-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0" aria-label="Import progress">
            <div id="import-progress-bar" class="progress-fill"></div>
          </div>
          <small id="import-progress-detail">Checking local setup...</small>
        </div>
        <div id="import-meta" class="meta"></div>
        <div class="dashboard-reviews">
          <div class="card reviews-search-card">
            <input id="saved-search" class="saved-search" type="text" autocomplete="off" placeholder="Search saved reviews">
          </div>
          <div class="card reviews-list-card">
            <div class="pane-title">Saved Logs</div>
            <div id="saved-list" class="saved-list"></div>
          </div>
        </div>
        <div class="hidden-inputs" hidden aria-hidden="true">
          <input id="card-db" name="card_db" type="text">
          <input id="use-default-card-db" type="checkbox" checked>
          <input id="include-previous-logs" type="checkbox" checked>
          <input id="standard-ranked-only" type="checkbox" checked>
          <input id="losses-only" type="checkbox">
          <button id="build-card-db-button" type="button">Build card database</button>
          <div id="validation-summary"></div>
          <div id="dashboard-summary"></div>
        </div>
      </section>

      <header class="topbar workflow-panel" data-workflow-panel="review download">
        <div class="topbar-main">
          <h2 id="game-title">No game loaded</h2>
          <div id="game-meta" class="meta"></div>
        </div>
        <div class="topbar-actions">
          <button id="clear-game-button" type="button" class="secondary topbar-clear">Change game</button>
        </div>
      </header>

      <section class="screen workflow-panel" data-workflow-panel="review" data-workflow-section="review" aria-label="Review">
        <div class="review-layout">
          <aside class="game-picker">
            <div class="pane-title">Games in this import</div>
            <div id="game-list" class="game-list"><div class="empty">Import logs to list your games.</div></div>
          </aside>
          <div class="review-main">
            <div class="panel">
              <div class="pane-head">
                <div class="pane-title">What happened</div>
              </div>
              <div id="analysis-view" class="analysis empty">Select a parsed game to see the report.</div>
            </div>
            <div class="panel">
              <div class="pane-head board-state-head">
                <div class="pane-title">Board state</div>
                <div class="snapshot-control">
                  <label for="snapshot-select">Snapshot</label>
                  <select id="snapshot-select" disabled></select>
                </div>
              </div>
              <div id="snapshot-view" class="snapshot empty">Import a log and pick a game to inspect the board.</div>
            </div>
            <div class="panel timeline-panel">
              <div class="pane-title">Game timeline</div>
              <div id="timeline-view" class="timeline empty">No timeline loaded. Click an event to jump the board to that moment.</div>
            </div>
          </div>
        </div>
      </section>

      <section class="screen workflow-panel" data-workflow-panel="download" data-workflow-section="download" aria-label="Download">
        <div class="card download-card">
          <div class="pane-head">
            <div class="pane-title">Coach packet</div>
            <button id="export-packet-button" class="primary" type="button" disabled>Export</button>
          </div>
          <div id="download-replay-link" class="download-replay-link empty">Pick a game to see its replay link.</div>
        </div>
        <div class="card">
          <div class="pane-title">Packet contents</div>
          <div id="privacy-preview" class="privacy-preview empty">Pick a game in Review to see what the packet includes.</div>
        </div>
        <div class="card untapped-card">
          <div class="pane-head">
            <div class="pane-title">Untapped replay</div>
            <span id="untapped-attached-badge" class="attach-badge" hidden>Attached</span>
          </div>
          <p class="muted">Add information from the Untapped replay of this game to the packet.</p>
          <label>
            <span>Untapped replay URL</span>
            <input id="untapped-url" type="text" autocomplete="off" placeholder="https://mtga.untapped.gg/replay/...">
          </label>
          <button id="untapped-import-button" class="secondary" type="button" disabled>Import Untapped replay</button>
          <div id="untapped-replay-helper" class="replay-helper empty">Select a game to see its replay match.</div>
          <div id="external-evidence-view" class="external-evidence empty"></div>
        </div>
      </section>

      <section class="screen workflow-panel removal-screen" data-workflow-panel="removal" data-workflow-section="removal" aria-label="Removal">
        <div class="screen-head removal-head">
          <div>
            <h2>Removal Radar</h2>
            <p>Top opponent interaction to expect in ranked BO1 Standard.</p>
            <div id="removal-status" class="meta">Removal analytics have not been loaded yet.</div>
          </div>
          <div class="button-row">
            <button id="removal-rebuild-button" class="secondary" type="button">Refresh</button>
          </div>
        </div>
        <div id="removal-progress" class="import-progress removal-progress" hidden>
          <div class="import-progress-head">
            <strong id="removal-progress-title">Building removal analytics</strong>
            <span id="removal-progress-percent">0%</span>
          </div>
          <div id="removal-progress-track" class="progress-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0" aria-label="Removal analytics progress">
            <div id="removal-progress-bar" class="progress-fill"></div>
          </div>
          <small id="removal-progress-detail">Reading stored games, replay artifacts, and meta snapshots.</small>
        </div>
        <div class="card removal-filters-card">
          <div class="removal-filters">
            <label class="removal-search-field">
              <span>Search</span>
              <input id="removal-search" type="text" autocomplete="off" placeholder="Card, deck, archetype">
            </label>
            <div class="removal-mode-control" aria-label="Graph mode">
              <span>Graph</span>
              <div class="segmented-control" id="removal-mode-buttons">
                <button type="button" class="active" data-removal-mode="plays">Plays</button>
                <button type="button" data-removal-mode="decks">Decks</button>
              </div>
            </div>
            <div class="removal-category-control" aria-label="Category">
              <span>Category</span>
              <div class="chip-row" id="removal-category-buttons">
                <button type="button" class="active" data-removal-group="all">All</button>
                <button type="button" data-removal-group="bounce_tempo">Bounce</button>
                <button type="button" data-removal-group="counterspell">Counters</button>
                <button type="button" data-removal-group="removal">Removal</button>
                <button type="button" data-removal-group="board_wipe">Wipes</button>
              </div>
            </div>
            <label class="removal-archetype-field">
              <span>Archetype</span>
              <select id="removal-archetype-filter">
                <option value="all">All archetypes</option>
              </select>
            </label>
            <select id="removal-group-filter" hidden aria-hidden="true">
              <option value="all">All groups</option>
              <option value="bounce_tempo">Bounce/tempo</option>
              <option value="counterspell">Counterspells</option>
              <option value="removal">Removal</option>
              <option value="board_wipe">Board wipes</option>
            </select>
          </div>
          <div class="removal-filter-timing">
            <div id="removal-timing-strip" class="removal-timing-strip empty">No local timing yet.</div>
          </div>
        </div>
        <div class="card removal-graph-card">
          <div class="pane-head">
            <div>
              <div class="pane-title">Top cards to play around</div>
            </div>
            <small id="removal-graph-count">0 cards</small>
          </div>
          <div id="removal-threat-chart" class="removal-threat-chart empty">Build removal analytics to populate the graph.</div>
        </div>

        <div class="card removal-table-card">
          <div class="pane-head">
            <div class="pane-title">Card list</div>
            <small id="removal-table-count">0 cards</small>
          </div>
          <div class="removal-table-wrap">
            <table class="removal-table">
              <thead>
                <tr>
                  <th>Card</th>
                  <th>Category</th>
                  <th>Cost</th>
                  <th>Untapped</th>
                  <th>Opponent</th>
                  <th>Turns</th>
                  <th>Archetypes</th>
                  <th>Evidence</th>
                </tr>
              </thead>
              <tbody id="removal-card-table">
                <tr><td colspan="8" class="empty">Build removal analytics to populate this table.</td></tr>
              </tbody>
            </table>
          </div>
        </div>
        <div id="removal-detail-overlay" class="removal-drawer-overlay" hidden>
          <aside class="removal-drawer" role="dialog" aria-modal="true" aria-labelledby="removal-detail-name">
            <div id="removal-card-detail" class="removal-card-detail empty">Select a removal card to inspect opponent timing and Untapped context.</div>
          </aside>
        </div>
      </section>

      <section class="screen workflow-panel" data-workflow-panel="settings" data-workflow-section="settings" aria-label="Settings">
        <div class="screen-head">
          <h2>Settings</h2>
        </div>
        <div class="settings-grid">
          <div class="card">
            <div class="pane-title">Local readiness</div>
            <div id="settings-readiness" class="settings-readiness empty">Loading local readiness...</div>
          </div>
          <div class="card">
            <div class="pane-head">
              <div class="pane-title">BO1 Standard meta</div>
              <button id="meta-refresh-button" class="secondary setup-action" type="button">Refresh Untapped meta</button>
            </div>
            <div id="meta-summary" class="meta-summary empty">No BO1 Standard meta snapshot yet.</div>
            <div class="hidden-inputs" hidden aria-hidden="true">
              <textarea id="meta-text" class="meta-text"></textarea>
              <button id="meta-import-button" type="button">Save pasted meta snapshot</button>
            </div>
          </div>
          <div class="card">
            <div class="pane-title">Arena log path</div>
            <p class="muted">Blank uses the auto-detected <code>Player.log</code>. Change this only if your logs live somewhere unusual.</p>
            <label>
              <span>Custom Player.log path</span>
              <input id="log-path" name="path" type="text" autocomplete="off" placeholder="Auto-detected Player.log">
            </label>
          </div>
          <div class="card">
            <div class="pane-title">Backups and season reset</div>
            <p class="muted">Create a restore point of local app data (reviews, analytics, logs, card names). Import on a backup row to put that snapshot back. Seasonal Reset backs up first, then clears history and refreshes Untapped meta.</p>
            <div id="season-backup-summary" class="meta-summary empty">Loading backups...</div>
            <div id="season-backup-list" class="readiness-list"></div>
            <div class="settings-inline-actions">
              <button id="create-season-backup-button" class="secondary setup-action" type="button">Create Backup</button>
              <button id="clear-season-backups-button" class="secondary setup-action" type="button">Clear Backups</button>
              <button id="manual-season-reset-button" class="secondary setup-action" type="button">Seasonal Reset</button>
            </div>
            <div id="season-backup-status" class="meta" aria-live="polite"></div>
          </div>
        </div>
      </section>
    </section>
  </main>
  <script src="/app.js"></script>
</body>
</html>
"""


APP_JS = r"""const state = {
  importId: null,
  games: [],
  savedReviews: [],
  meta: {snapshot: null},
  readiness: null,
  setup: {},
  seasonBackups: {backups: [], summary: {}},
  selectedGame: null,
  selectedTimelineEventKey: null,
  importBusy: false,
  importProgressTimers: [],
  removal: null,
  selectedRemovalCardKey: null,
  removalGraphMode: "plays",
  removalArchetype: "all",
  selectedRemovalTurn: null,
  removalBusy: false,
  removalProgressTimers: [],
};

const els = {
  form: document.getElementById("import-form"),
  logPath: document.getElementById("log-path"),
  cardDb: document.getElementById("card-db"),
  useDefaultCardDb: document.getElementById("use-default-card-db"),
  includePreviousLogs: document.getElementById("include-previous-logs"),
  standardRankedOnly: document.getElementById("standard-ranked-only"),
  lossesOnly: document.getElementById("losses-only"),
  setupStatus: document.getElementById("setup-status"),
  buildCardDbButton: document.getElementById("build-card-db-button"),
  importMeta: document.getElementById("import-meta"),
  importProgress: document.getElementById("import-progress"),
  importProgressTitle: document.getElementById("import-progress-title"),
  importProgressPercent: document.getElementById("import-progress-percent"),
  importProgressTrack: document.getElementById("import-progress-track"),
  importProgressBar: document.getElementById("import-progress-bar"),
  importProgressDetail: document.getElementById("import-progress-detail"),
  validationSummary: document.getElementById("validation-summary"),
  settingsReadiness: document.getElementById("settings-readiness"),
  seasonBackupSummary: document.getElementById("season-backup-summary"),
  seasonBackupList: document.getElementById("season-backup-list"),
  seasonBackupStatus: document.getElementById("season-backup-status"),
  createSeasonBackupButton: document.getElementById("create-season-backup-button"),
  clearSeasonBackupsButton: document.getElementById("clear-season-backups-button"),
  manualSeasonResetButton: document.getElementById("manual-season-reset-button"),
  metaSummary: document.getElementById("meta-summary"),
  metaText: document.getElementById("meta-text"),
  metaImportButton: document.getElementById("meta-import-button"),
  metaRefreshButton: document.getElementById("meta-refresh-button"),
  savedSearch: document.getElementById("saved-search"),
  savedList: document.getElementById("saved-list"),
  gameList: document.getElementById("game-list"),
  gameTitle: document.getElementById("game-title"),
  gameMeta: document.getElementById("game-meta"),
  dashboardSummary: document.getElementById("dashboard-summary"),
  snapshotSelect: document.getElementById("snapshot-select"),
  clearGameButton: document.getElementById("clear-game-button"),
  exportPacketButton: document.getElementById("export-packet-button"),
  downloadReplayLink: document.getElementById("download-replay-link"),
  privacyPreview: document.getElementById("privacy-preview"),
  untappedUrl: document.getElementById("untapped-url"),
  untappedReplayHelper: document.getElementById("untapped-replay-helper"),
  untappedImportButton: document.getElementById("untapped-import-button"),
  externalEvidenceView: document.getElementById("external-evidence-view"),
  untappedAttachedBadge: document.getElementById("untapped-attached-badge"),
  snapshotView: document.getElementById("snapshot-view"),
  analysisView: document.getElementById("analysis-view"),
  timelineView: document.getElementById("timeline-view"),
  removalStatus: document.getElementById("removal-status"),
  removalRebuildButton: document.getElementById("removal-rebuild-button"),
  removalProgress: document.getElementById("removal-progress"),
  removalProgressTitle: document.getElementById("removal-progress-title"),
  removalProgressPercent: document.getElementById("removal-progress-percent"),
  removalProgressTrack: document.getElementById("removal-progress-track"),
  removalProgressBar: document.getElementById("removal-progress-bar"),
  removalProgressDetail: document.getElementById("removal-progress-detail"),
  removalGraphCount: document.getElementById("removal-graph-count"),
  removalThreatChart: document.getElementById("removal-threat-chart"),
  removalTimingStrip: document.getElementById("removal-timing-strip"),
  removalModeButtons: document.getElementById("removal-mode-buttons"),
  removalCategoryButtons: document.getElementById("removal-category-buttons"),
  removalSearch: document.getElementById("removal-search"),
  removalGroupFilter: document.getElementById("removal-group-filter"),
  removalArchetypeFilter: document.getElementById("removal-archetype-filter"),
  removalTableCount: document.getElementById("removal-table-count"),
  removalCardTable: document.getElementById("removal-card-table"),
  removalDetailOverlay: document.getElementById("removal-detail-overlay"),
  removalCardDetail: document.getElementById("removal-card-detail"),
};

for (const button of document.querySelectorAll("[data-workflow-target]")) {
  button.addEventListener("click", () => activateWorkflow(button.dataset.workflowTarget));
}

function activateWorkflow(target) {
  if (!target) return;
  document.body.dataset.workflowView = target;
  for (const button of document.querySelectorAll(".workflow-step")) {
    button.classList.toggle("active", button.dataset.workflowTarget === target);
    button.setAttribute("aria-current", button.dataset.workflowTarget === target ? "step" : "false");
  }
  if (target === "settings") {
    loadReadiness();
    loadSeasonBackups();
  }
  if (target === "removal") loadRemoval();
  window.scrollTo({top: 0, behavior: "smooth"});
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: {"Content-Type": "application/json"},
    ...options,
  });
  const payload = await response.json();
  if (!response.ok) {
    throw new Error(payload.error || `Request failed: ${response.status}`);
  }
  return payload;
}

function delay(ms) {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

function waitForPaint() {
  return new Promise((resolve) => window.requestAnimationFrame(() => resolve()));
}

function showImportProgress() {
  if (!els.importProgress) return;
  els.importProgress.hidden = false;
  els.importProgress.classList.remove("error");
}

function hideImportProgress() {
  if (!els.importProgress) return;
  els.importProgress.hidden = true;
  els.importProgress.classList.remove("error");
}

function setImportProgress(percent, title, detail, tone = "") {
  if (!els.importProgress || !els.importProgressBar) return;
  const value = Math.max(0, Math.min(100, Math.round(Number(percent) || 0)));
  showImportProgress();
  els.importProgress.classList.toggle("error", tone === "error");
  els.importProgressTitle.textContent = title;
  els.importProgressPercent.textContent = `${value}%`;
  els.importProgressTrack.setAttribute("aria-valuenow", String(value));
  els.importProgressBar.style.width = `${value}%`;
  els.importProgressDetail.textContent = detail;
}

function stopImportProgressDrift() {
  for (const timer of state.importProgressTimers) {
    window.clearTimeout(timer);
  }
  state.importProgressTimers = [];
}

function startImportProgressDrift(start, ceiling, title, detail) {
  stopImportProgressDrift();
  const steps = [
    [450, 0.18],
    [1100, 0.38],
    [1900, 0.62],
    [3100, 0.82],
    [4300, 1],
  ];
  state.importProgressTimers = steps.map(([ms, ratio]) => window.setTimeout(() => {
    const value = Math.min(ceiling, Math.round(start + ((ceiling - start) * ratio)));
    setImportProgress(value, title, detail);
  }, ms));
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function classToken(value) {
  const token = String(value ?? "")
    .toLowerCase()
    .replaceAll(/[^a-z0-9_-]+/g, "-")
    .replaceAll(/^-+|-+$/g, "");
  return token || "unknown";
}

function turnLabel(value) {
  return value ? `T${value}` : "--";
}

function seatLabel(seat, game) {
  if (Number(seat) === game.player_seat_id) return "Player";
  if (Number(seat) === game.opponent_seat_id) return "Opponent";
  return `Seat ${seat}`;
}

function numberLabel(value) {
  const number = Number(value || 0);
  if (!Number.isFinite(number)) return "0";
  return Math.round(number).toLocaleString("en-US");
}

async function loadDefaultPaths() {
  try {
    const payload = await api("/api/setup");
    state.setup = payload;
    renderSetupStatus(payload);
    const firstExisting = payload.paths.find((item) => item.exists);
    if (firstExisting && els.logPath && !els.logPath.value) {
      els.logPath.value = firstExisting.path;
    }
  } catch (error) {
    els.importMeta.textContent = error.message;
  }
}

function renderSetupStatus(setup) {
  if (setup) state.setup = setup;
  if (!els.setupStatus) return;
  const sidebar = (state.setup || {}).sidebar || {};
  const logs = sidebar.logs || {};
  const reviews = sidebar.reviews || {};
  const meta = sidebar.meta || {};
  const removal = sidebar.removal || {};
  const backups = sidebar.backups || {};

  const logDetail = logs.status === "ready"
    ? (relativeTimeLabel(logs.latest_modified_time_ns) || `${logs.count || 0} file(s)`)
    : "missing";
  const reviewDetail = reviews.count
    ? `${numberLabel(reviews.count)} · ${relativeTimeLabel(reviews.latest_created_at) || "saved"}`
    : "none yet";
  const metaDetail = meta.status === "missing"
    ? "none"
    : meta.status === "ready"
      ? `fresh · ${numberLabel(meta.deck_count)} deck(s)`
      : `stale · refresh`;
  const removalDetail = removal.ready
    ? `${numberLabel(removal.event_count)} plays · ${numberLabel(removal.game_count)} games`
    : (reviews.count ? "rebuild needed" : "no games yet");
  const backupDetail = backups.count
    ? `${numberLabel(backups.count)} · ${relativeTimeLabel(backups.latest_created_at) || "saved"}`
    : "none";

  els.setupStatus.innerHTML = [
    statusSidebarRow({label: "Logs", status: logs.status || "unknown", detail: logDetail}),
    statusSidebarRow({label: "Reviews", status: reviews.status || "warn", detail: reviewDetail}),
    statusSidebarRow({label: "Meta", status: meta.status || "missing", detail: metaDetail}),
    statusSidebarRow({label: "Removal", status: removal.status || "missing", detail: removalDetail}),
    statusSidebarRow({label: "Backups", status: backups.status || "warn", detail: backupDetail}),
  ].join("");
  renderSettingsReadiness();
}

function statusSidebarRow({label, status, detail}) {
  return `
    <div class="status-row">
      <span class="status-dot ${classToken(status)}"></span>
      <span class="status-line"><span class="status-label">${escapeHtml(label)}</span> ${escapeHtml(detail || "")}</span>
    </div>
  `;
}

function relativeTimeLabel(value) {
  if (value == null || value === "") return "";
  let date = null;
  if (typeof value === "number") {
    // Arena/setup paths use ns; ISO strings use Date parse.
    const ms = value > 1e15 ? Math.floor(value / 1e6) : value;
    date = new Date(ms);
  } else {
    date = new Date(String(value));
  }
  if (Number.isNaN(date.getTime())) return "";
  const deltaSec = Math.round((Date.now() - date.getTime()) / 1000);
  if (deltaSec < 60) return "just now";
  if (deltaSec < 3600) return `${Math.floor(deltaSec / 60)}m ago`;
  if (deltaSec < 86400) return `${Math.floor(deltaSec / 3600)}h ago`;
  if (deltaSec < 86400 * 7) return `${Math.floor(deltaSec / 86400)}d ago`;
  return date.toLocaleDateString();
}

async function refreshSidebarStatus() {
  try {
    const payload = await api("/api/setup");
    state.setup = payload;
    renderSetupStatus(payload);
  } catch (_error) {
    renderSetupStatus();
  }
}

async function loadReadiness() {
  if (!els.settingsReadiness) return;
  try {
    const payload = await api("/api/readiness");
    state.readiness = payload;
    const summaries = payload.summaries || {};
    if (summaries.setup) {
      state.setup = summaries.setup;
      renderSetupStatus(state.setup);
    }
  } catch (error) {
    els.settingsReadiness.innerHTML = `<div class="error">Readiness check failed: ${escapeHtml(error.message)}</div>`;
    return;
  }
  renderSettingsReadiness();
}

function renderSettingsReadiness() {
  if (!els.settingsReadiness) return;
  const payload = state.readiness;
  if (!payload) {
    els.settingsReadiness.innerHTML = '<div class="empty">Loading local readiness...</div>';
    return;
  }
  const items = payload.items || [];
  els.settingsReadiness.innerHTML = `
    <div class="readiness-list">
      ${items.map((item) => readinessRow({
        label: item.label || item.id || "Check",
        state: item.status || "unknown",
        value: item.status || "unknown",
        detail: item.detail || "",
      })).join("")}
    </div>
  `;
}

function readinessRow({label, state, value, detail}) {
  return `
    <div class="readiness-row">
      <span>${escapeHtml(label)}</span>
      <strong class="readiness-state ${classToken(state)}">${escapeHtml(value)}</strong>
      <small>${escapeHtml(detail || "")}</small>
    </div>
  `;
}

function setSeasonBackupStatus(message, isError = false) {
  if (!els.seasonBackupStatus) return;
  if (!message) {
    els.seasonBackupStatus.className = "meta";
    els.seasonBackupStatus.textContent = "";
    return;
  }
  if (isError) {
    els.seasonBackupStatus.className = "error";
    els.seasonBackupStatus.textContent = message;
    return;
  }
  els.seasonBackupStatus.className = "meta";
  els.seasonBackupStatus.textContent = message;
}

function renderSeasonBackups() {
  if (!els.seasonBackupSummary || !els.seasonBackupList) return;
  const payload = state.seasonBackups || {};
  const summary = payload.summary || {};
  const backups = payload.backups || [];
  const count = Number(summary.backup_count || backups.length || 0);
  const sizeLabel = formatByteSize(summary.total_zip_size_bytes || 0);
  const latest = summary.latest_created_at || (backups[0] && backups[0].created_at) || "none";
  els.seasonBackupSummary.classList.toggle("empty", count === 0);
  if (!count) {
    els.seasonBackupSummary.innerHTML = "No backups yet.";
  } else {
    els.seasonBackupSummary.innerHTML = `
      <strong>${count} backup(s)</strong>
      <span>${escapeHtml(sizeLabel)} total</span>
      <small>Latest: ${escapeHtml(String(latest))}</small>
    `;
  }
  if (!backups.length) {
    els.seasonBackupList.innerHTML = "";
    return;
  }
  els.seasonBackupList.innerHTML = backups.map((backup) => {
    const sizeText = formatByteSize(backup.zip_size_bytes || 0);
    const fileText = backup.file_count != null ? `${backup.file_count} file(s)` : "snapshot";
    const detail = [
      backup.created_at || "unknown time",
      humanizeBackupReason(backup.reason),
      sizeText,
      fileText,
    ].filter(Boolean).join(" · ");
    return `
      <div class="readiness-row" data-backup-id="${escapeHtml(backup.id || "")}">
        <span>${escapeHtml(backup.id || "backup")}</span>
        <div class="settings-inline-actions">
          <button type="button" class="secondary season-backup-import" data-backup-id="${escapeHtml(backup.id || "")}">Import</button>
          <button type="button" class="secondary season-backup-delete" data-backup-id="${escapeHtml(backup.id || "")}">Delete</button>
        </div>
        <small>${escapeHtml(detail)}</small>
      </div>
    `;
  }).join("");
  for (const button of els.seasonBackupList.querySelectorAll(".season-backup-import")) {
    button.addEventListener("click", () => importSeasonBackup(button.dataset.backupId));
  }
  for (const button of els.seasonBackupList.querySelectorAll(".season-backup-delete")) {
    button.addEventListener("click", () => deleteSeasonBackup(button.dataset.backupId));
  }
}

function humanizeBackupReason(reason) {
  const value = String(reason || "").trim();
  if (!value) return "backup";
  if (value === "manual_backup_from_settings") return "manual backup";
  if (value === "manual_season_reset_from_settings") return "manual season reset";
  if (value === "seasonal_rank_reset_confirmed_by_user") return "season reset";
  return value.replace(/_/g, " ");
}

function formatByteSize(bytes) {
  const value = Number(bytes || 0);
  if (!Number.isFinite(value) || value <= 0) return "0 B";
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / (1024 * 1024)).toFixed(1)} MB`;
}

async function loadSeasonBackups() {
  if (!els.seasonBackupSummary) return;
  try {
    const payload = await api("/api/backups");
    state.seasonBackups = payload;
    renderSeasonBackups();
    await refreshSidebarStatus();
  } catch (error) {
    if (els.seasonBackupSummary) {
      els.seasonBackupSummary.classList.add("empty");
      els.seasonBackupSummary.textContent = `Could not load backups: ${error.message}`;
    }
    if (els.seasonBackupList) {
      els.seasonBackupList.innerHTML = "";
    }
    setSeasonBackupStatus(error.message, true);
  }
}

async function createSeasonBackup() {
  if (!els.createSeasonBackupButton) return;
  els.createSeasonBackupButton.disabled = true;
  setSeasonBackupStatus("Creating backup...");
  try {
    const payload = await api("/api/backups", {
      method: "POST",
      body: JSON.stringify({note: "Manual backup from Settings"}),
    });
    state.seasonBackups = payload;
    renderSeasonBackups();
    const backupId = payload.backup?.id || payload.summary?.latest_id || "backup";
    setSeasonBackupStatus(`Backup created: ${backupId}`);
    await refreshSidebarStatus();
  } catch (error) {
    setSeasonBackupStatus(error.message, true);
  } finally {
    els.createSeasonBackupButton.disabled = false;
  }
}

async function importSeasonBackup(backupId) {
  const backups = state.seasonBackups?.backups || [];
  const targetId = backupId || state.seasonBackups?.summary?.latest_id || (backups[0] && backups[0].id);
  if (!targetId) {
    setSeasonBackupStatus("No backups available to import.");
    return;
  }
  const confirmed = window.confirm(
    [
      `Import backup "${targetId}"?`,
      "",
      "This replaces current app data (reviews, games, raw logs, exports, Removal analytics, meta) and the card DB cache with the snapshot from that backup.",
      "Existing backups in .data/backups stay. This cannot be undone unless you have another backup.",
    ].join("\n")
  );
  if (!confirmed) return;
  const doubleConfirm = window.confirm("Replace current app data with the selected backup?");
  if (!doubleConfirm) return;
  if (els.createSeasonBackupButton) els.createSeasonBackupButton.disabled = true;
  if (els.clearSeasonBackupsButton) els.clearSeasonBackupsButton.disabled = true;
  if (els.manualSeasonResetButton) els.manualSeasonResetButton.disabled = true;
  setSeasonBackupStatus(`Importing backup ${targetId}...`);
  try {
    const payload = await api("/api/backups", {
      method: "POST",
      body: JSON.stringify({action: "import", backup_id: targetId, confirm: true}),
    });
    state.seasonBackups = payload;
    state.importId = null;
    state.games = [];
    state.selectedGame = null;
    state.selectedTimelineEventKey = null;
    state.removal = null;
    renderSeasonBackups();
    renderGames();
    clearGameViews("Backup imported. Pick a saved review or import Arena logs.");
    if (els.importMeta) {
      els.importMeta.textContent = `Imported backup ${targetId}.`;
    }
    await loadSavedReviews();
    await loadMeta();
    await loadReadiness();
    await loadRemoval();
    await refreshSidebarStatus();
    const restored = `${payload.restored_data_files || 0} data file(s), ${payload.restored_cache_files || 0} cache file(s)`;
    setSeasonBackupStatus(`Imported backup ${targetId} (${restored}).`);
  } catch (error) {
    setSeasonBackupStatus(error.message, true);
  } finally {
    if (els.createSeasonBackupButton) els.createSeasonBackupButton.disabled = false;
    if (els.clearSeasonBackupsButton) els.clearSeasonBackupsButton.disabled = false;
    if (els.manualSeasonResetButton) els.manualSeasonResetButton.disabled = false;
  }
}

async function deleteSeasonBackup(backupId) {
  if (!backupId) return;
  const confirmed = window.confirm(`Delete backup "${backupId}"? This cannot be undone.`);
  if (!confirmed) return;
  setSeasonBackupStatus(`Deleting backup ${backupId}...`);
  try {
    const payload = await api("/api/backups", {
      method: "DELETE",
      body: JSON.stringify({backup_id: backupId}),
    });
    state.seasonBackups = payload;
    renderSeasonBackups();
    setSeasonBackupStatus(`Deleted backup ${backupId}.`);
  } catch (error) {
    setSeasonBackupStatus(error.message, true);
  }
}

async function clearAllSeasonBackups() {
  if (!els.clearSeasonBackupsButton) return;
  const count = Number(state.seasonBackups?.summary?.backup_count || state.seasonBackups?.backups?.length || 0);
  if (!count) {
    setSeasonBackupStatus("No backups to clear.");
    return;
  }
  const confirmed = window.confirm(
    `Delete all ${count} backup(s)? This only removes folders under .data/backups and cannot be undone.`
  );
  if (!confirmed) return;
  els.clearSeasonBackupsButton.disabled = true;
  setSeasonBackupStatus("Clearing all backups...");
  try {
    const payload = await api("/api/backups", {
      method: "DELETE",
      body: JSON.stringify({clear_all: true, confirm: true}),
    });
    state.seasonBackups = payload;
    renderSeasonBackups();
    setSeasonBackupStatus("All backups cleared.");
  } catch (error) {
    setSeasonBackupStatus(error.message, true);
  } finally {
    els.clearSeasonBackupsButton.disabled = false;
  }
}

async function runManualSeasonReset() {
  if (!els.manualSeasonResetButton) return;
  const confirmed = window.confirm(
    [
      "Start seasonal reset?",
      "",
      "This will:",
      "1. Create a backup (appears in the list below — use Import to undo)",
      "2. Clear reviews, archives, exports, replay artifacts, and Removal analytics",
      "3. Refresh Untapped BO1 Standard meta",
      "",
      "Card database, app settings, and backup folders stay.",
    ].join("\n")
  );
  if (!confirmed) return;
  const doubleConfirm = window.confirm("Clear season history now? You can restore later with Import on the backup row.");
  if (!doubleConfirm) return;
  els.manualSeasonResetButton.disabled = true;
  if (els.createSeasonBackupButton) els.createSeasonBackupButton.disabled = true;
  if (els.clearSeasonBackupsButton) els.clearSeasonBackupsButton.disabled = true;
  setSeasonBackupStatus("Running seasonal reset: creating backup, clearing history, refreshing Untapped meta...");
  try {
    const payload = await api("/api/season-reset", {
      method: "POST",
      body: JSON.stringify({confirm: true}),
    });
    state.seasonBackups = payload;
    state.importId = null;
    state.games = [];
    state.selectedGame = null;
    state.selectedTimelineEventKey = null;
    renderSeasonBackups();
    renderGames();
    clearGameViews("Seasonal reset complete. Import Arena logs to start the new season.");
    if (els.importMeta) {
      els.importMeta.textContent = "Seasonal reset complete. Import Arena logs to start the new season.";
    }
    const metaPayload = payload.meta || payload.season_reset?.meta_refresh?.meta;
    if (metaPayload) {
      state.meta = metaPayload;
      renderMetaSummary(metaPayload.snapshot);
    } else {
      await loadMeta();
    }
    await loadSavedReviews();
    await loadReadiness();
    await refreshSidebarStatus();
    const cleared = payload.season_reset?.cleared || {};
    const backupId = payload.season_reset?.backup?.id || payload.backup?.id || "backup";
    const metaRefresh = payload.season_reset?.meta_refresh || {};
    const metaNote = metaRefresh.status === "refreshed"
      ? " Untapped meta refreshed."
      : metaRefresh.status === "error"
        ? ` Untapped meta refresh failed: ${metaRefresh.message || "unknown error"}`
        : "";
    setSeasonBackupStatus(
      `Seasonal reset complete. Backup ${backupId}. Cleared ${cleared.imports || 0} review(s), ${cleared.games || 0} game(s).${metaNote}`
    );
  } catch (error) {
    setSeasonBackupStatus(error.message, true);
  } finally {
    els.manualSeasonResetButton.disabled = false;
    if (els.createSeasonBackupButton) els.createSeasonBackupButton.disabled = false;
    if (els.clearSeasonBackupsButton) els.clearSeasonBackupsButton.disabled = false;
  }
}

function renderDashboardSummary() {
  if (!els.dashboardSummary) return;
  const reviews = state.savedReviews || [];
  const reviewCount = reviews.length;
  const gameCount = sumBy(reviews, "game_count");
  const recentReviews = reviews.slice(0, 4);
  els.dashboardSummary.innerHTML = `
    <div class="dashboard-metrics">
      ${dashboardMetric("Saved reviews", `${reviewCount}`, `${gameCount} game(s) imported`)}
    </div>
    <div class="dashboard-recent">
      <div class="pane-title">Recent reviews</div>
      ${recentReviews.length ? recentReviews.map((review) => `
        <button type="button" class="dashboard-review" data-import-id="${escapeHtml(review.import_id)}">
          <strong>${escapeHtml(review.created_at || review.import_id)}</strong>
          <span>${review.game_count || 0} game(s)</span>
          <small>${escapeHtml(review.source_path || "")}</small>
        </button>
      `).join("") : '<div class="empty">No saved reviews yet. Import your Arena logs to begin.</div>'}
    </div>
  `;
  for (const button of els.dashboardSummary.querySelectorAll(".dashboard-review")) {
    button.addEventListener("click", () => loadSavedReview(button.dataset.importId));
  }
}

function dashboardMetric(label, value, detail) {
  return `
    <div class="dashboard-metric">
      <span>${escapeHtml(label)}</span>
      <strong>${escapeHtml(value)}</strong>
      <small>${escapeHtml(detail || "")}</small>
    </div>
  `;
}

function sumBy(items, key) {
  return (items || []).reduce((total, item) => total + Number(item?.[key] || 0), 0);
}

async function loadSavedReviews() {
  try {
    const payload = await api("/api/reviews");
    state.savedReviews = payload.reviews;
    renderSavedReviews();
    renderDashboardSummary();
    renderSettingsReadiness();
    await refreshSidebarStatus();
  } catch (error) {
    els.savedList.innerHTML = `<div class="empty">${escapeHtml(error.message)}</div>`;
  }
}

function isCardDbReady(cardDb) {
  return cardDb?.status === "exists";
}

function truncateText(text, limit) {
  const value = String(text || "").trim();
  if (value.length <= limit) return value;
  return `${value.slice(0, limit - 1).trim()}...`;
}

async function loadMeta() {
  try {
    const payload = await api("/api/meta");
    state.meta = payload;
    renderMetaSummary(payload.snapshot);
    renderSettingsReadiness();
    await refreshSidebarStatus();
  } catch (error) {
    els.metaSummary.innerHTML = `<div class="error">${escapeHtml(error.message)}</div>`;
  }
}

function renderMetaSummary(snapshot) {
  const status = state.meta.status || {};
  if (!snapshot) {
    els.metaSummary.innerHTML = '<div class="empty">No BO1 Standard meta snapshot yet. Paste or refresh a meta source before relying on matchup context.</div>';
    renderSettingsReadiness();
    return;
  }
  const deckCount = status.deck_count ?? (snapshot.decklists || []).length;
  const sourceVersion = snapshot.summary?.source_version;
  const quality = status.quality || snapshot.quality || {};
  const totals = snapshot.summary?.totals || {};
  const archetypeCount = totals.archetype_count ?? quality.archetype_count ?? snapshot.summary?.archetype_count ?? 0;
  const decodedDeckCount = totals.decoded_deck_count ?? quality.decoded_deck_count ?? 0;
  els.metaSummary.innerHTML = `
    <strong>${escapeHtml(snapshot.source_name || "Meta source")}</strong>
    <span>${escapeHtml(snapshot.captured_at || "unknown capture time")}</span>
    <span>${deckCount} deck variant(s), ${archetypeCount} archetype(s), ${decodedDeckCount} decoded deck(s), ${status.stale ? "refresh recommended" : "fresh"}</span>
    ${snapshot.source_url ? `<small>Source: ${escapeHtml(snapshot.source_url)}</small>` : ""}
    ${sourceVersion ? `<small>Version: ${escapeHtml(sourceVersion)}</small>` : ""}
    ${status.expires_at ? `<small>Expires: ${escapeHtml(status.expires_at)}</small>` : ""}
    ${status.invalid ? `<div class="error">${escapeHtml((quality.errors || []).join(" ") || "Meta snapshot is not usable.")}</div>` : ""}
    ${metaDiagnosticsBlock(snapshot.summary?.parse_diagnostics)}
    ${renderMetaArchetypes(snapshot.summary?.top_archetypes || snapshot.summary?.tier_list || [])}
    ${renderMetaDecklists(snapshot.decklists || [])}
  `;
  renderSettingsReadiness();
}

function metaDiagnosticsBlock(diagnostics) {
  if (!diagnostics) return "";
  const warnings = diagnostics.warnings || [];
  const fields = [
    diagnostics.source ? `source: ${diagnostics.source}` : `${diagnostics.line_count || 0} source line(s)`,
    diagnostics.schema_version ? `schema: ${diagnostics.schema_version}` : `${diagnostics.json_payload_count || 0} JSON payload(s)`,
    diagnostics.raw_archetype_count != null ? `${diagnostics.raw_archetype_count} raw archetype(s)` : `${diagnostics.metadata_line_count || 0} metadata line(s)`,
    diagnostics.raw_deck_count != null ? `${diagnostics.raw_deck_count} raw deck variant(s)` : `${diagnostics.line_deck_count || 0} row deck(s)`,
    diagnostics.decoded_deck_count != null ? `${diagnostics.decoded_deck_count} decoded deck(s)` : `${diagnostics.json_deck_count || 0} JSON deck(s)`,
    diagnostics.card_title_count != null ? `${diagnostics.card_title_count} card title(s)` : `${diagnostics.ignored_line_count || 0} ignored line(s)`,
  ];
  return `
    <details class="meta-diagnostics">
      <summary>Meta import diagnostics</summary>
      <small>${fields.map((item) => escapeHtml(item)).join(" | ")}</small>
      ${warnings.length ? `<ul>${warnings.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>` : '<p class="muted">No meta import warnings.</p>'}
    </details>
  `;
}

function renderMetaArchetypes(archetypes) {
  const rows = Array.isArray(archetypes) ? archetypes.slice(0, 8) : [];
  if (!rows.length) return "";
  return `
    <details class="meta-decklists">
      <summary>Top archetypes</summary>
      ${rows.map((archetype) => {
        const keyCards = Array.isArray(archetype.key_cards) ? archetype.key_cards.slice(0, 5) : [];
        const keyNames = keyCards
          .map((card) => typeof card === "string" ? card : (card.name || ""))
          .filter(Boolean);
        return `
          <article class="meta-decklist">
            <strong>#${escapeHtml(archetype.rank || "?")} ${escapeHtml(archetype.name || "Unknown archetype")}</strong>
            <small>${archetype.tier ? `Tier: ${escapeHtml(archetype.tier)} | ` : ""}${archetype.winrate != null ? `Win rate: ${escapeHtml(archetype.winrate)}% | ` : ""}${archetype.winrate_lower_bound != null ? `Confidence floor: ${escapeHtml(archetype.winrate_lower_bound)}% | ` : ""}${archetype.metagame_share != null ? `Share: ${escapeHtml(archetype.metagame_share)}% | ` : ""}${archetype.matches != null ? `${escapeHtml(archetype.matches)} matches` : ""}</small>
            ${keyNames.length ? `<p>${keyNames.map((name) => escapeHtml(name)).join(", ")}</p>` : ""}
          </article>
        `;
      }).join("")}
    </details>
  `;
}

function renderMetaDecklists(decklists) {
  const rows = decklists.slice(0, 8);
  if (!rows.length) {
    return '<p class="muted">No decklists are attached to this meta snapshot.</p>';
  }
  return `
    <details class="meta-decklists">
      <summary>Representative deck variants</summary>
      ${rows.map((deck) => {
        const cardSource = Array.isArray(deck.cards)
          ? deck.cards
          : (Array.isArray(deck.mainboard) ? deck.mainboard : (Array.isArray(deck.deck) ? deck.deck : []));
        const cards = cardSource.slice(0, 8);
        const cardNames = cards
          .map((card) => typeof card === "string" ? card : (card.name || card.card_name || card.label || ""))
          .filter(Boolean);
        return `
          <article class="meta-decklist">
            <strong>${escapeHtml(deck.name || deck.archetype || "Unknown archetype")}</strong>
            <small>${deck.metagame_share != null ? `Share: ${escapeHtml(deck.metagame_share)}% | ` : ""}${deck.meta_share != null ? `Meta share: ${escapeHtml(deck.meta_share)} | ` : ""}${deck.winrate != null ? `Win rate: ${escapeHtml(deck.winrate)}% | ` : ""}${deck.winrate_lower_bound != null ? `Confidence floor: ${escapeHtml(deck.winrate_lower_bound)}% | ` : ""}${deck.matches != null ? `${escapeHtml(deck.matches)} matches | ` : ""}${escapeHtml(deck.source || deck.source_name || "")}</small>
            ${cardNames.length ? `<p>${cardNames.map((name) => escapeHtml(name)).join(", ")}</p>` : ""}
          </article>
        `;
      }).join("")}
    </details>
  `;
}

function removalQueryParams() {
  const params = new URLSearchParams();
  if (els.removalSearch?.value) params.set("q", els.removalSearch.value.trim());
  if (els.removalGroupFilter?.value) params.set("group", els.removalGroupFilter.value);
  params.set("mode", state.removalGraphMode || "plays");
  params.set("limit", "250");
  return params;
}

async function loadRemoval() {
  if (!els.removalCardTable) return;
  try {
    const params = removalQueryParams();
    const payload = await api(`/api/removal?${params.toString()}`);
    state.removal = payload;
    renderRemoval(payload);
    await refreshSidebarStatus();
  } catch (error) {
    els.removalStatus.innerHTML = `<span class="error">Removal analytics failed: ${escapeHtml(error.message)}</span>`;
  }
}

function showRemovalProgress() {
  if (!els.removalProgress) return;
  els.removalProgress.hidden = false;
  els.removalProgress.classList.remove("error");
}

function hideRemovalProgress() {
  if (!els.removalProgress) return;
  els.removalProgress.hidden = true;
  els.removalProgress.classList.remove("error");
}

function setRemovalProgress(percent, title, detail, tone = "") {
  if (!els.removalProgress || !els.removalProgressBar) return;
  const value = Math.max(0, Math.min(100, Math.round(Number(percent) || 0)));
  showRemovalProgress();
  els.removalProgress.classList.toggle("error", tone === "error");
  els.removalProgressTitle.textContent = title;
  els.removalProgressPercent.textContent = `${value}%`;
  els.removalProgressTrack.setAttribute("aria-valuenow", String(value));
  els.removalProgressBar.style.width = `${value}%`;
  els.removalProgressDetail.textContent = detail;
}

function stopRemovalProgressDrift() {
  for (const timer of state.removalProgressTimers) {
    window.clearTimeout(timer);
  }
  state.removalProgressTimers = [];
}

function startRemovalProgressDrift() {
  stopRemovalProgressDrift();
  const steps = [
    [300, 12, "Reading stored games"],
    [900, 28, "Classifying removal cards"],
    [1700, 48, "Merging Untapped replay evidence"],
    [2800, 68, "Adding Untapped meta context"],
    [4300, 84, "Caching analytics"],
  ];
  state.removalProgressTimers = steps.map(([ms, percent, title]) => window.setTimeout(() => {
    setRemovalProgress(percent, title, "Processing local logs, replay artifacts, and meta snapshots.");
  }, ms));
}

async function refreshRemoval() {
  if (!els.removalRebuildButton) return;
  state.removalBusy = true;
  els.removalRebuildButton.disabled = true;
  els.removalRebuildButton.textContent = "Refreshing...";
  let metaWarning = "";
  setRemovalProgress(5, "Refreshing Untapped", "Downloading the latest BO1 Standard meta snapshot.");
  try {
    const metaPayload = await api("/api/meta", {
      method: "POST",
      body: JSON.stringify({refresh_default: true}),
    });
    state.meta = metaPayload;
    renderMetaSummary(metaPayload.snapshot);
  } catch (error) {
    metaWarning = error.message;
  }

  setRemovalProgress(
    34,
    "Rebuilding local logs",
    metaWarning
      ? "Untapped refresh failed; rebuilding with the existing meta snapshot."
      : "Reading stored games and attached replay evidence."
  );
  startRemovalProgressDrift();
  try {
    const payload = await api("/api/removal/rebuild", {
      method: "POST",
      body: JSON.stringify({force: true, include_untapped_meta: true, include_untapped_replays: true}),
    });
    stopRemovalProgressDrift();
    setRemovalProgress(
      100,
      "Removal analytics ready",
      metaWarning
        ? `Updated local analytics. Untapped refresh failed: ${metaWarning}`
        : "Updated Untapped meta and cached card, event, deck, and meta rows."
    );
    state.removal = payload;
    renderRemoval(payload);
    if (metaWarning) {
      els.removalStatus.innerHTML += ` <small>Untapped refresh failed; rebuilt with existing meta: ${escapeHtml(metaWarning)}</small>`;
    }
    await refreshSidebarStatus();
    await delay(250);
    hideRemovalProgress();
  } catch (error) {
    stopRemovalProgressDrift();
    setRemovalProgress(100, "Refresh failed", error.message, "error");
  } finally {
    state.removalBusy = false;
    els.removalRebuildButton.disabled = false;
    els.removalRebuildButton.textContent = "Refresh";
  }
}

function renderRemoval(payload) {
  const run = payload.run || {};
  const cache = payload.cache || {};
  const meta = payload.meta_status || {};
  populateRemovalArchetypes(payload);
  const cards = activeRemovalCards(payload);
  els.removalStatus.innerHTML = cache.ready ? [
    `Untapped: ${meta.stale ? "stale" : (meta.snapshot_id || meta.deck_count ? "ready" : "missing")}`,
    run.game_count != null ? `Local games: ${numberLabel(run.game_count)}` : "",
    run.created_at ? `Rebuilt: ${escapeHtml(run.created_at)}` : "",
  ].filter(Boolean).map((item) => `<span>${item}</span>`).join(" ") : "Build removal analytics to populate Removal Radar.";
  if (payload.warnings?.length) {
    els.removalStatus.innerHTML += ` <small>${payload.warnings.map((item) => escapeHtml(item)).join(" ")}</small>`;
  }
  if (!cache.ready) {
    renderRemovalThreatChart(payload, []);
    renderRemovalTimingStrip([]);
    renderRemovalTable([], false, 0);
    return;
  }
  const timingCards = activeRemovalCards(payload, {includeTurnFilter: false});
  renderRemovalThreatChart(payload, cards);
  renderRemovalTimingStrip(timingCards);
  renderRemovalTable(cards, true, cards.length);
}

function activeRemovalCards(payload, options = {}) {
  // Timing strip passes includeTurnFilter:false so selecting a turn does not
  // rebuild turn totals from only cards that match that turn.
  const includeTurnFilter = options.includeTurnFilter !== false;
  let cards = [...(payload.cards || [])];
  if (state.removalGraphMode === "decks") {
    cards = cards.filter((card) => Number(card.meta_deck_count || 0) > 0);
  } else if (includeTurnFilter) {
    // Chart/table: respect selected turn for play counts.
    cards = cards.filter((card) => removalPlayCount(card) > 0);
  } else {
    // Timing baseline: always use total observed uses (not turn-scoped counts).
    cards = cards.filter((card) => Number(card.uses || 0) > 0);
  }
  if (state.removalArchetype && state.removalArchetype !== "all") {
    cards = cards.filter((card) => cardMatchesArchetype(card, state.removalArchetype));
  }
  if (includeTurnFilter && state.selectedRemovalTurn != null && state.removalGraphMode !== "decks") {
    cards = cards.filter((card) => cardMatchesTurn(card, state.selectedRemovalTurn));
  }
  return sortRemovalCards(cards);
}

function sortRemovalCards(cards) {
  const mode = state.removalGraphMode || "plays";
  return [...cards].sort((a, b) => {
    const diff = removalGraphValue(b, mode) - removalGraphValue(a, mode);
    if (diff) return diff;
    return String(a.name || "").localeCompare(String(b.name || ""));
  });
}

function cardMatchesArchetype(card, archetype) {
  return (card.top_meta_archetypes || []).some((row) => String(row.name || "") === archetype);
}

function cardMatchesTurn(card, turn) {
  return playCountForTurn(card, turn) > 0;
}

function populateRemovalArchetypes(payload) {
  if (!els.removalArchetypeFilter) return;
  const options = (payload.top_archetypes || []).slice(0, 40);
  const current = state.removalArchetype || els.removalArchetypeFilter.value || "all";
  els.removalArchetypeFilter.innerHTML = [
    '<option value="all">All archetypes</option>',
    ...options.map((row) => `<option value="${escapeHtml(row.name)}">${escapeHtml(row.name)}</option>`),
  ].join("");
  els.removalArchetypeFilter.value = options.some((row) => row.name === current) ? current : "all";
  state.removalArchetype = els.removalArchetypeFilter.value;
}

function renderRemovalThreatChart(payload, cards) {
  if (!els.removalThreatChart) return;
  const mode = state.removalGraphMode || "plays";
  const rows = removalGraphRows(payload, cards).slice(0, removalGraphLimit());
  if (els.removalGraphCount) els.removalGraphCount.textContent = removalGraphCountLabel(cards, mode);
  if (!rows.length) {
    els.removalThreatChart.innerHTML = '<div class="empty">No cards match the current Removal Radar filters.</div>';
    return;
  }
  const max = Math.max(...rows.map((row) => removalGraphValue(row, mode)), 1);
  els.removalThreatChart.innerHTML = rows.map((row) => {
    const value = removalGraphValue(row, mode);
    const width = Math.max(3, Math.round((value / max) * 100));
    const archetypes = archetypeSummary(row);
    return `
      <button type="button" class="removal-threat-row" data-card-key="${escapeHtml(row.card_key)}" title="${escapeHtml(removalThreatTitle(row))}">
        <span class="threat-card">
          <strong>${escapeHtml(row.name || "Unknown card")}</strong>
          <small>${escapeHtml(cardCostSummary(row))} | ${escapeHtml(groupLabel(row.group))}${archetypes ? ` | ${escapeHtml(archetypes)}` : ""}</small>
        </span>
        <span class="threat-track" aria-hidden="true"><span class="threat-fill ${classToken(row.group)}" style="width: ${width}%"></span></span>
        <span class="threat-value">${escapeHtml(removalGraphLabel(row, mode))}</span>
      </button>
    `;
  }).join("");
  for (const row of els.removalThreatChart.querySelectorAll(".removal-threat-row")) {
    row.addEventListener("click", () => selectRemovalCard(row.dataset.cardKey));
  }
}

function removalGraphLimit() {
  if (window.innerWidth <= 560) return 6;
  if (window.innerWidth <= 920) return 10;
  return 15;
}

function removalGraphRows(payload, cards) {
  const barsByKey = new Map((payload.top_threat_bars || []).map((row) => [row.card_key, row]));
  return sortRemovalCards(cards.map((card) => ({...card, ...(barsByKey.get(card.card_key) || {})})));
}

function removalGraphCountLabel(cards, mode) {
  if (mode === "decks") {
    const deckAppearances = cards.reduce((total, card) => total + Number(card.meta_deck_count || 0), 0);
    return `${numberLabel(deckAppearances)} deck appearance(s)`;
  }
  const totalPlays = cards.reduce((total, card) => total + removalPlayCount(card), 0);
  return `${numberLabel(totalPlays)} play(s)`;
}

function removalGraphValue(row, mode) {
  if (mode === "decks") return Number(row.meta_deck_count || 0);
  return removalPlayCount(row);
}

function removalGraphLabel(row, mode) {
  if (mode === "decks") return `${numberLabel(row.meta_deck_count)} deck(s)`;
  const plays = removalPlayCount(row);
  return `${numberLabel(plays)} play(s)`;
}

function removalPlayCount(row) {
  if (state.selectedRemovalTurn == null || state.removalGraphMode === "decks") {
    return Number(row.uses || 0);
  }
  return playCountForTurn(row, state.selectedRemovalTurn);
}

function playCountForTurn(card, turn) {
  const histogram = card.turn_histogram || [];
  if (turn === "10plus") {
    return histogram.reduce((total, row) => {
      const rowTurn = Number(row.turn || 0);
      return rowTurn >= 10 ? total + Number(row.uses || 0) : total;
    }, 0);
  }
  const numericTurn = Number(turn || 0);
  if (!numericTurn) return Number(card.uses || 0);
  return histogram.reduce((total, row) => (
    Number(row.turn || 0) === numericTurn ? total + Number(row.uses || 0) : total
  ), 0);
}

function selectedRemovalTurnLabel() {
  if (state.selectedRemovalTurn == null || state.removalGraphMode === "decks") return "";
  return state.selectedRemovalTurn === "10plus" ? "T10+" : `T${state.selectedRemovalTurn}`;
}

function removalThreatTitle(row) {
  const turnLabel = selectedRemovalTurnLabel();
  const parts = [
    `${row.name || "Unknown card"}`,
    turnLabel ? `${turnLabel} plays: ${numberLabel(removalPlayCount(row))}` : `Plays: ${numberLabel(row.uses)}`,
    turnLabel ? `Total plays: ${numberLabel(row.uses)}` : "",
    `Decks: ${numberLabel(row.meta_deck_count)} deck(s)`,
    row.observed_turn_range?.label ? `Turns: ${row.observed_turn_range.label}` : "",
  ];
  return parts.filter(Boolean).join(" | ");
}

function renderRemovalTimingStrip(cards) {
  if (!els.removalTimingStrip) return;
  const timingShell = els.removalTimingStrip.closest(".removal-filter-timing");
  const showTiming = state.removalGraphMode !== "decks";
  if (timingShell) timingShell.hidden = !showTiming;
  if (!showTiming) {
    els.removalTimingStrip.innerHTML = "";
    return;
  }
  const buckets = buildRemovalTurnBuckets(cards);
  if (!buckets.some((bucket) => bucket.uses > 0)) {
    els.removalTimingStrip.innerHTML = '<div class="empty">No local turn data for the current filters.</div>';
    return;
  }
  const max = Math.max(...buckets.map((bucket) => bucket.uses), 1);
  els.removalTimingStrip.innerHTML = buckets.map((bucket) => {
    const active = String(state.selectedRemovalTurn) === String(bucket.key) ? " active" : "";
    const value = bucket.uses;
    const intensity = Math.max(8, Math.round((value / max) * 100));
    const disabled = value <= 0 ? " disabled" : "";
    return `
      <button type="button" class="turn-risk${active}" data-turn="${escapeHtml(bucket.key)}"${disabled}>
        <strong>${escapeHtml(bucket.label)}</strong>
        <span class="turn-risk-bar" style="height: ${intensity}%"></span>
        <small>${numberLabel(bucket.uses)} seen</small>
      </button>
    `;
  }).join("");
  for (const button of els.removalTimingStrip.querySelectorAll(".turn-risk")) {
    button.addEventListener("click", () => {
      if (button.disabled) return;
      const nextTurn = button.dataset.turn === "10plus" ? "10plus" : Number(button.dataset.turn);
      state.selectedRemovalTurn = String(state.selectedRemovalTurn) === String(nextTurn) ? null : nextTurn;
      renderRemoval(state.removal || {});
    });
  }
}

function buildRemovalTurnBuckets(cards) {
  const buckets = Array.from({length: 10}, (_item, index) => ({
    key: index === 9 ? "10plus" : index + 1,
    label: index === 9 ? "10+" : `T${index + 1}`,
    uses: 0,
  }));
  for (const card of cards) {
    for (const row of card.turn_histogram || []) {
      const turn = Number(row.turn || 0);
      if (!turn) continue;
      const bucket = buckets[turn >= 10 ? 9 : turn - 1];
      bucket.uses += Number(row.uses || 0);
    }
  }
  return buckets;
}

function renderRemovalTable(cards, cacheReady, totalCount) {
  if (!els.removalCardTable) return;
  if (els.removalTableCount) {
    const turnSuffix = state.selectedRemovalTurn != null ? `, turn ${state.selectedRemovalTurn === "10plus" ? "10+" : state.selectedRemovalTurn}` : "";
    els.removalTableCount.textContent = `${numberLabel(totalCount || cards.length)} card(s)${turnSuffix}`;
  }
  if (!cacheReady) {
    els.removalCardTable.innerHTML = '<tr><td colspan="8" class="empty">Build removal analytics to populate this table.</td></tr>';
    return;
  }
  if (!cards.length) {
    els.removalCardTable.innerHTML = '<tr><td colspan="8" class="empty">No removal cards match the current filters.</td></tr>';
  } else {
    els.removalCardTable.innerHTML = cards.map((card) => `
      <tr class="removal-row ${card.card_key === state.selectedRemovalCardKey ? "selected" : ""}" data-card-key="${escapeHtml(card.card_key)}">
        <td>
          <strong>${escapeHtml(card.name)}</strong>
        </td>
        <td>${escapeHtml(groupLabel(card.group))}</td>
        <td>${escapeHtml(cardCostSummary(card))}</td>
        <td>${metaCell(card)}</td>
        <td>${numberLabel(removalPlayCount(card))}</td>
        <td>${escapeHtml(turnRangeLabel(card))}</td>
        <td>${escapeHtml(archetypeSummary(card) || "--")}</td>
        <td>${evidenceBadge(card)}</td>
      </tr>
    `).join("");
    for (const row of els.removalCardTable.querySelectorAll(".removal-row")) {
      row.addEventListener("click", () => selectRemovalCard(row.dataset.cardKey));
    }
  }
}

function groupLabel(group) {
  return {
    spot_removal: "Removal",
    board_wipe: "Wipe",
    bounce_tempo: "Bounce",
    counterspell: "Counter",
    narrow_answer: "Removal",
  }[group] || "Removal";
}

function metaCell(card) {
  if (card.meta_deck_count) return `${numberLabel(card.meta_deck_count)} deck(s)`;
  return "--";
}

function turnRangeLabel(card) {
  if (card.observed_turn_range?.label) return card.observed_turn_range.label;
  if (card.first_respect_turn) return `T${card.first_respect_turn}`;
  return "--";
}

function archetypeSummary(card) {
  const rows = card.top_archetypes || card.top_meta_archetypes || [];
  return rows.slice(0, 2).map((row) => row.name).filter(Boolean).join(", ");
}

function formatDecimal(value, digits = 1) {
  const number = Number(value || 0);
  if (!Number.isFinite(number)) return "0";
  return number.toFixed(digits);
}

function evidenceBadge(card) {
  const tiers = card.evidence_tiers || {};
  if (tiers.confirmed_effect) return `<span class="evidence-badge high">confirmed</span>`;
  if (tiers.confirmed_cast) return `<span class="evidence-badge medium">cast</span>`;
  if (card.meta_deck_count) return `<span class="evidence-badge meta">untapped</span>`;
  return `<span class="evidence-badge low">review</span>`;
}

async function selectRemovalCard(cardKey) {
  if (!cardKey) return;
  openRemovalDrawer();
  els.removalCardDetail.innerHTML = '<div class="empty">Loading card detail...</div>';
  try {
    const detail = await api(`/api/removal/cards/${cardKey}?event_limit=20`);
    renderRemovalCardDetail(detail);
  } catch (error) {
    els.removalCardDetail.innerHTML = `<div class="error">${escapeHtml(error.message)}</div>`;
  }
}

function openRemovalDrawer() {
  if (!els.removalDetailOverlay) return;
  els.removalDetailOverlay.hidden = false;
}

function closeRemovalDrawer() {
  if (!els.removalDetailOverlay) return;
  els.removalDetailOverlay.hidden = true;
}

function renderRemovalCardDetail(detail) {
  const card = detail.card || {};
  const metadata = detail.metadata || {};
  const events = (detail.events || []).filter((event) => event.actor !== "player");
  const meta = detail.meta || [];
  els.removalCardDetail.innerHTML = `
    <div class="removal-detail-head">
      <div class="removal-detail-title">
        <h3 id="removal-detail-name">${escapeHtml(card.name || "Unknown card")}</h3>
        <span class="detail-type">${escapeHtml(cardDetailSubline(metadata))}</span>
      </div>
      <div class="removal-detail-actions">
        <span class="mana-cost">${escapeHtml(metadata.mana_cost || "--")}</span>
        <button id="removal-drawer-close" class="ghost tiny-button" type="button">Close</button>
      </div>
    </div>
    ${metadata.oracle_text ? `<p class="oracle-text">${escapeHtml(metadata.oracle_text)}</p>` : ""}
    ${metadata.scryfall_id ? `<a href="https://scryfall.com/card/${escapeHtml(metadata.scryfall_id)}" target="_blank" rel="noreferrer">Open on Scryfall</a>` : ""}
    <div class="detail-stat-grid">
      ${removalDetailStat("Opponent", card.opponent_uses)}
      ${removalDetailStat("Untapped", card.meta_deck_count ? `${numberLabel(card.meta_deck_count)} deck(s)` : "--")}
      ${removalDetailStat("Turns", turnRangeLabel(card))}
    </div>
    <details>
      <summary>Opponent evidence</summary>
      ${events.length ? events.map(removalEventRow).join("") : '<div class="empty">No opponent events recorded for this card.</div>'}
    </details>
    <details>
      <summary>Untapped</summary>
      ${meta.length ? meta.slice(0, 12).map((row) => `
        <div class="evidence-row">
          <strong>${escapeHtml(row.deck_name || row.archetype || "Untapped deck")}</strong>
          <span>${escapeHtml(row.archetype || "")}</span>
          <small>${numberLabel(row.copies)} copie(s)</small>
        </div>
      `).join("") : '<div class="empty">This card was not found in the current Untapped snapshot.</div>'}
    </details>
  `;
  els.removalCardDetail.querySelector("#removal-drawer-close")?.addEventListener("click", closeRemovalDrawer);
}

function compactTypeLine(typeLine) {
  const raw = String(typeLine || "").split("—")[0].split("-")[0].trim();
  const labels = ["Instant", "Sorcery", "Enchantment", "Artifact", "Creature", "Planeswalker", "Battle"];
  return labels.find((label) => raw.includes(label)) || raw || "--";
}

function cardDetailSubline(metadata) {
  return [
    compactTypeLine(metadata.type_line),
    colorSummary(metadata.colors),
    manaValueLabel(metadata.mana_value),
  ].filter(Boolean).join(" | ");
}

function cardCostSummary(card) {
  return [
    card.mana_cost || "--",
    manaValueLabel(card.mana_value),
  ].filter(Boolean).join(" | ");
}

function manaValueLabel(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "";
  return `Cost ${Number.isInteger(number) ? number : formatDecimal(number, 1)}`;
}

function colorSummary(colors) {
  const colorNames = {
    W: "White",
    U: "Blue",
    B: "Black",
    R: "Red",
    G: "Green",
    C: "Colorless",
  };
  const values = Array.isArray(colors) ? colors : [];
  if (!values.length) return "Colorless";
  return values.map((color) => colorNames[String(color).toUpperCase()] || String(color)).join("/");
}

function removalDetailStat(label, value) {
  return `
    <div class="detail-stat">
      <span>${escapeHtml(label)}</span>
      <strong>${escapeHtml(value ?? "--")}</strong>
    </div>
  `;
}

function removalEventRow(event) {
  const refs = event.source_refs || [];
  const replayRef = refs.find((ref) => ref.source_url);
  return `
    <div class="evidence-row">
      <strong>${escapeHtml(turnLabel(event.turn))} ${escapeHtml(event.actor || "unknown")}</strong>
      <span>${escapeHtml(event.summary || "")}</span>
      <small>${escapeHtml(event.source || "")} | ${escapeHtml(event.evidence_tier || "")}${event.effect_confirmed ? " | confirmed" : ""}</small>
      ${event.target_text ? `<small>Target: ${escapeHtml(event.target_text)}</small>` : ""}
      ${replayRef?.source_url ? `<a href="${escapeHtml(replayRef.source_url)}" target="_blank" rel="noreferrer">Untapped replay</a>` : ""}
    </div>
  `;
}

els.metaImportButton.addEventListener("click", async () => {
  const text = els.metaText.value.trim();
  if (!text) {
    els.metaSummary.innerHTML = '<div class="error">Paste meta rows or JSON first.</div>';
    return;
  }
  els.metaImportButton.disabled = true;
  els.metaImportButton.textContent = "Saving...";
  try {
    const payload = await api("/api/meta", {
      method: "POST",
      body: JSON.stringify({text, source_name: "Untapped", source_url: "manual"}),
    });
    state.meta = payload;
    els.metaText.value = "";
    renderMetaSummary(payload.snapshot);
    if (state.selectedGame) {
      await loadPrivacyPreview(state.selectedGame.game.index);
    }
  } catch (error) {
    els.metaSummary.innerHTML = `<div class="error">${escapeHtml(error.message)}</div>`;
  } finally {
    els.metaImportButton.disabled = false;
    els.metaImportButton.textContent = "Save pasted meta snapshot";
  }
});

if (els.createSeasonBackupButton) {
  els.createSeasonBackupButton.addEventListener("click", () => createSeasonBackup());
}
if (els.clearSeasonBackupsButton) {
  els.clearSeasonBackupsButton.addEventListener("click", () => clearAllSeasonBackups());
}
if (els.manualSeasonResetButton) {
  els.manualSeasonResetButton.addEventListener("click", () => runManualSeasonReset());
}

if (els.metaRefreshButton) {
  els.metaRefreshButton.addEventListener("click", async () => {
    els.metaRefreshButton.disabled = true;
    els.metaRefreshButton.textContent = "Refreshing...";
    try {
      const payload = await api("/api/meta", {
        method: "POST",
        body: JSON.stringify({refresh_default: true}),
      });
      state.meta = payload;
      renderMetaSummary(payload.snapshot);
      await loadReadiness();
      // Meta writes invalidate Removal cache; reload if that tab is open / warm.
      if (document.body.dataset.workflowView === "removal" || state.removal) {
        await loadRemoval();
      } else {
        await refreshSidebarStatus();
      }
      if (state.selectedGame) {
        await loadPrivacyPreview(state.selectedGame.game.index);
      }
    } catch (error) {
      els.metaSummary.innerHTML = `<div class="error">${escapeHtml(error.message)}</div>`;
    } finally {
      els.metaRefreshButton.disabled = false;
      els.metaRefreshButton.textContent = "Refresh Untapped meta";
    }
  });
}

if (els.removalRebuildButton) {
  els.removalRebuildButton.addEventListener("click", refreshRemoval);
}

for (const control of [
  els.removalGroupFilter,
]) {
  if (control) {
    control.addEventListener("change", () => {
      state.selectedRemovalTurn = null;
      loadRemoval();
    });
  }
}

if (els.removalModeButtons) {
  for (const button of els.removalModeButtons.querySelectorAll("[data-removal-mode]")) {
    button.addEventListener("click", () => {
      state.removalGraphMode = button.dataset.removalMode || "plays";
      if (state.removalGraphMode === "decks") {
        state.selectedRemovalTurn = null;
      }
      for (const item of els.removalModeButtons.querySelectorAll("[data-removal-mode]")) {
        item.classList.toggle("active", item === button);
      }
      loadRemoval();
    });
  }
}

if (els.removalCategoryButtons) {
  for (const button of els.removalCategoryButtons.querySelectorAll("[data-removal-group]")) {
    button.addEventListener("click", () => {
      const group = button.dataset.removalGroup || "all";
      if (els.removalGroupFilter) els.removalGroupFilter.value = group;
      state.selectedRemovalTurn = null;
      for (const item of els.removalCategoryButtons.querySelectorAll("[data-removal-group]")) {
        item.classList.toggle("active", item === button);
      }
      loadRemoval();
    });
  }
}

if (els.removalArchetypeFilter) {
  els.removalArchetypeFilter.addEventListener("change", () => {
    state.removalArchetype = els.removalArchetypeFilter.value || "all";
    state.selectedRemovalTurn = null;
    renderRemoval(state.removal || {});
  });
}

if (els.removalDetailOverlay) {
  els.removalDetailOverlay.addEventListener("click", (event) => {
    if (event.target === els.removalDetailOverlay) closeRemovalDrawer();
  });
}

if (els.removalSearch) {
  els.removalSearch.addEventListener("input", () => {
    state.selectedRemovalTurn = null;
    loadRemoval();
  });
}

els.buildCardDbButton.addEventListener("click", async () => {
  els.buildCardDbButton.disabled = true;
  try {
    const payload = await api("/api/card-db", {method: "POST", body: JSON.stringify({})});
    state.setup = payload.setup;
    renderSetupStatus(payload.setup);
    els.importMeta.textContent = payload.updated
      ? `Built card DB with ${payload.record_count} records from ${payload.source}`
      : `Kept the cached card DB with ${payload.record_count} records.`;
  } catch (error) {
    els.importMeta.textContent = error.message;
  } finally {
    els.buildCardDbButton.disabled = isCardDbReady(state.setup.default_card_db);
  }
});

els.savedSearch.addEventListener("input", () => renderSavedReviews());

els.clearGameButton.addEventListener("click", () => {
  state.selectedGame = null;
  clearGameViews("Pick a game from the list to see the board.");
});

function importRequestPayload({defaultLogs = false, persist = true, confirmSeasonReset = false} = {}) {
  return {
    path: defaultLogs ? "" : (els.logPath?.value || ""),
    card_db: els.cardDb.value,
    use_default_card_db: els.useDefaultCardDb.checked,
    include_previous_logs: els.includePreviousLogs.checked,
    standard_ranked_only: els.standardRankedOnly.checked,
    losses_only: els.lossesOnly ? els.lossesOnly.checked : false,
    redact_names: false,
    persist,
    confirm_season_reset: confirmSeasonReset,
  };
}

async function importLogs({defaultLogs = false, reason = "manual", confirmSeasonReset = false} = {}) {
  setBusy(true);
  stopImportProgressDrift();
  els.importMeta.textContent = "";
  els.importMeta.hidden = true;
  setImportProgress(5, "Preparing import", "Checking local paths and app settings.");
  try {
    await waitForPaint();
    setImportProgress(35, "Importing Arena logs", "Checking the card database, parsing games, and saving replay evidence.");
    startImportProgressDrift(35, 82, "Importing Arena logs", "Reading logs, parsing games, and saving replay evidence.");
    const payload = await api("/api/imports", {
      method: "POST",
      body: JSON.stringify(importRequestPayload({defaultLogs, persist: true, confirmSeasonReset})),
    });
    stopImportProgressDrift();
    if (payload.season_reset?.confirmation_required) {
      setImportProgress(
        100,
        "Seasonal reset detected",
        "Confirm whether to back up the old season and start fresh."
      );
      const confirmed = window.confirm(seasonResetPrompt(payload.season_reset));
      if (confirmed) {
        setImportProgress(12, "Starting season reset", "Creating a backup, clearing history, and refreshing Untapped meta.");
        return await importLogs({defaultLogs, reason, confirmSeasonReset: true});
      }
      await delay(250);
      hideImportProgress();
      els.importMeta.hidden = false;
      els.importMeta.textContent = "Seasonal reset detected. Nothing was cleared because you did not confirm.";
      return;
    }
    if (payload.season_reset?.confirmed) {
      const metaPayload = payload.season_reset?.meta_refresh?.meta || payload.meta;
      if (metaPayload) {
        state.meta = metaPayload;
        renderMetaSummary(metaPayload.snapshot);
      } else {
        await loadMeta();
      }
      await loadSeasonBackups();
    }
    setImportProgress(84, "Saving games", "Updating the local review history.");
    state.importId = payload.import_id;
    state.games = payload.games;
    renderImportSummary(payload, {});
    renderGames();
    if (payload.persisted) {
      setImportProgress(92, "Refreshing saved logs", "Loading saved review history.");
      await loadSavedReviews();
    } else {
      await refreshSidebarStatus();
    }
    let emptyMessage = "No filtered games found.";
    if (payload.detailed_logs === "disabled" && payload.validation_report?.summary?.games_scanned === 0) {
      emptyMessage = "Detailed Logs is off. Enable it in Arena Settings → Account, restart Arena, and play a match before importing again.";
      els.importMeta.textContent = emptyMessage;
    }
    setImportProgress(
      100,
      "Import complete",
      payload.games.length ? `Found ${payload.games.length} game(s) matching the filters.` : emptyMessage
    );
    await delay(250);
    hideImportProgress();
    els.importMeta.hidden = false;
    if (payload.games.length > 0) {
      state.selectedGame = null;
      clearGameViews("Pick a game from the list to see the board.");
      activateWorkflow("review");
    } else {
      clearGameViews(emptyMessage);
    }
  } catch (error) {
    stopImportProgressDrift();
    setImportProgress(100, "Import failed", error.message, "error");
    clearGameViews(error.message);
    els.importMeta.textContent = error.message;
    await delay(250);
    hideImportProgress();
    els.importMeta.hidden = false;
  } finally {
    stopImportProgressDrift();
    setBusy(false);
  }
}

function seasonResetPrompt(seasonReset) {
  const evidence = (seasonReset.evidence || [])
    .slice(0, 2)
    .map((item) => item.excerpt)
    .filter(Boolean)
    .join("\n\n");
  return [
    "Seasonal reset detected.",
    "",
    "Create a backup and start a fresh season now?",
    "",
    "This backs up first (Import on that backup row undoes it), then clears reviews, archives, exports, replay artifacts, and Removal analytics, and refreshes Untapped meta. Card database stays.",
    evidence ? `\nEvidence:\n${evidence}` : "",
  ].filter(Boolean).join("\n");
}

els.form.addEventListener("submit", async (event) => {
  event.preventDefault();
  await importLogs();
});

els.exportPacketButton.addEventListener("click", async () => {
  if (!state.importId || !state.selectedGame) return;
  els.exportPacketButton.disabled = true;
  els.exportPacketButton.textContent = "Building packet...";
  try {
    const payload = await api(
      `/api/imports/${state.importId}/games/${state.selectedGame.game.index}/coach-packet-bundle`,
      {method: "POST", body: "{}"}
    );
    downloadBase64File(payload.zip_filename, payload.zip_base64, "application/zip");
  } catch (error) {
    els.privacyPreview.innerHTML = `<div class="error">${escapeHtml(error.message)}</div>`;
  } finally {
    els.exportPacketButton.disabled = !state.selectedGame;
    els.exportPacketButton.textContent = "Export";
  }
});

els.untappedImportButton.addEventListener("click", async () => {
  if (!state.importId || !state.selectedGame) return;
  const url = els.untappedUrl.value.trim();
  if (!url) {
    els.externalEvidenceView.innerHTML = '<div class="error">Paste an Untapped replay URL first.</div>';
    return;
  }
  els.untappedImportButton.disabled = true;
  els.untappedImportButton.textContent = "Importing replay...";
  try {
    await api(
      `/api/imports/${state.importId}/games/${state.selectedGame.game.index}/untapped-replay`,
      {method: "POST", body: JSON.stringify({url})}
    );
    await selectGame(state.selectedGame.game.index);
    await loadSavedReviews();
  } catch (error) {
    els.externalEvidenceView.innerHTML = `<div class="error">${escapeHtml(error.message)}</div>`;
  } finally {
    els.untappedImportButton.disabled = !state.selectedGame;
    els.untappedImportButton.textContent = "Import Untapped replay";
  }
});

function setBusy(isBusy) {
  state.importBusy = isBusy;
  const importButton = els.form.querySelector("button[type=submit]");
  importButton.disabled = isBusy;
  importButton.textContent = isBusy ? "Importing..." : "Import Arena logs";
}

function renderGames() {
  renderSetupStatus();
  if (!state.games.length) {
    els.gameList.innerHTML = '<div class="empty">No games match the current filters.</div>';
    return;
  }
  els.gameList.innerHTML = state.games.map((game) => `
    <button class="game-row" data-index="${game.index}">
      <span class="result ${classToken(game.result)}">${escapeHtml(game.result)}</span>
      <div class="game-row-main">
        <strong>${escapeHtml(game.queue || game.event_id || "Unknown queue")}</strong>
        <span>${escapeHtml(game.match_id)}</span>
      </div>
      ${gameSummaryChips(game)}
      <small>${game.last_timestamp ? `Last seen ${escapeHtml(game.last_timestamp)}` : "No timestamp parsed"}</small>
    </button>
  `).join("");
  for (const button of els.gameList.querySelectorAll("button")) {
    button.addEventListener("click", async () => {
      await selectGame(button.dataset.index);
      activateWorkflow("review");
    });
  }
}

function gameSummaryChips(game) {
  const evidenceLevel = game.parser_evidence?.coverage_level || "unknown";
  const deckLabel = game.deck_card_count
    ? `${game.deck_card_count} deck`
    : "no deck";
  const chips = [
    [`${game.max_turn || 0}`, "turns"],
    [`${game.reduced_timeline_count || 0}`, "events"],
    [`${game.snapshot_count || 0}`, "boards"],
    [deckLabel, "cards"],
    [evidenceLevel, "evidence"],
  ];
  return `
    <div class="game-chips">
      ${chips.map(([value, label]) => `
        <span class="game-chip"><strong>${escapeHtml(value)}</strong> ${escapeHtml(label)}</span>
      `).join("")}
    </div>
  `;
}

function renderSavedReviews(reviews = state.savedReviews) {
  if (!reviews.length) {
    els.savedList.innerHTML = '<div class="empty">No saved reviews yet.</div>';
    return;
  }
  const query = els.savedSearch.value.trim().toLowerCase();
  const visibleReviews = query
    ? reviews.filter((review) => savedReviewMatches(review, query))
    : reviews;
  if (!visibleReviews.length) {
    els.savedList.innerHTML = '<div class="empty">No saved reviews match.</div>';
    return;
  }
  els.savedList.innerHTML = visibleReviews.slice(0, 12).map((review) => `
    <div class="saved-row">
      <button type="button" class="saved-load" data-import-id="${escapeHtml(review.import_id)}">
        <strong>${escapeHtml(review.created_at || review.import_id)}</strong>
        <span>${escapeHtml(review.detailed_logs || "unknown")} logs</span>
        ${savedReviewChips(review)}
        <small>${escapeHtml(review.source_path || review.import_id)}</small>
      </button>
      <button type="button" class="saved-delete" data-import-id="${escapeHtml(review.import_id)}">Delete</button>
    </div>
  `).join("");
  for (const button of els.savedList.querySelectorAll(".saved-load")) {
    button.addEventListener("click", () => loadSavedReview(button.dataset.importId));
  }
  for (const button of els.savedList.querySelectorAll(".saved-delete")) {
    button.addEventListener("click", () => deleteSavedReview(button.dataset.importId));
  }
}

function savedReviewChips(review) {
  const chips = [
    [`${review.game_count || 0}`, "games"],
    [`${review.external_artifact_count || 0}`, "replays"],
    [`${review.llm_export_count || 0}`, "exports"],
  ];
  return `
    <div class="review-chips">
      ${chips.map(([value, label]) => `
        <span class="review-chip"><strong>${escapeHtml(value)}</strong> ${escapeHtml(label)}</span>
      `).join("")}
    </div>
  `;
}

function savedReviewMatches(review, query) {
  const haystack = [
    review.import_id,
    review.source_path,
    review.detailed_logs,
    review.created_at,
    review.game_count,
    review.external_artifact_count,
    review.llm_export_count,
  ].join(" ").toLowerCase();
  return haystack.includes(query);
}

async function loadSavedReview(importId) {
  try {
    const payload = await api(`/api/reviews/${importId}`);
    state.importId = payload.import_id;
    state.games = payload.games;
    renderImportSummary(payload, {saved: true});
    renderGames();
    if (payload.games.length > 0) {
      state.selectedGame = null;
      clearGameViews("Pick a game from the list to see the board.");
      activateWorkflow("review");
    } else {
      clearGameViews("Saved review has no games.");
    }
  } catch (error) {
    state.selectedGame = null;
    clearGameViews(error.message);
    els.importMeta.textContent = error.message;
  }
}

async function deleteSavedReview(importId) {
  if (!importId) return;
  const confirmed = window.confirm(
    "Delete this saved review and its saved reports? Raw log archives are kept."
  );
  if (!confirmed) return;
  try {
    const payload = await api(`/api/reviews/${importId}`, {method: "DELETE"});
    state.savedReviews = payload.reviews || [];
    renderSavedReviews();
    renderDashboardSummary();
    renderSettingsReadiness();
    if (state.importId === importId) {
      state.importId = null;
      state.games = [];
      state.selectedGame = null;
      renderGames();
      clearGameViews("Saved review deleted.");
      els.importMeta.textContent = "Saved review deleted. Raw log archives were kept.";
    }
  } catch (error) {
    els.importMeta.textContent = `Delete saved review: ${error.message}`;
  }
}

function renderImportSummary(payload, options = {}) {
  const logCount = payload.paths?.length || 1;
  const archiveCount = payload.archives?.length || 0;
  const gameCount = payload.games?.length || 0;
  const duplicateCount = payload.duplicate_game_count || payload.duplicate_games?.length || 0;
  const lossCount = (payload.games || []).filter((game) => game.result === "lost").length;
  const deckCount = (payload.games || []).filter((game) => game.deck_card_count > 0).length;
  const snapshotCount = (payload.games || []).reduce((total, game) => total + Number(game.snapshot_count || 0), 0);
  const latest = (payload.games || []).find((game) => game.last_timestamp)?.last_timestamp;
  const prefix = options.prefix || (options.saved ? "Loaded saved review: " : "");
  const companion = payload.untapped_companion?.discovery || {};
  const companionText = companion.enabled
    ? `, Untapped local replays: ${companion.attached_count || 0}/${companion.matched_count || 0} attached, ${companion.archived_log_count || 0} Companion log(s) archived`
    : "";
  const removal = payload.removal_rebuild || {};
  const removalText = removal.ready
    ? `, Removal updated: ${numberLabel(removal.card_count)} card(s) from ${numberLabel(removal.game_count)} game(s)`
    : (removal.error ? `, Removal update failed: ${removal.error}` : "");
  const duplicateText = duplicateCount ? `, skipped ${numberLabel(duplicateCount)} already-saved game(s)` : "";
  const gameLabel = options.saved ? "game(s)" : "new game(s)";
  const cardStage = payload.pipeline?.stages?.find((stage) => stage.name === "card_catalog");
  const cardWarning = cardStage?.refresh_error
    ? `. Card database update failed. ${cardStage.card_records ? "Using the previous card database." : "Some cards may show as numeric IDs."}`
    : "";
  els.importMeta.textContent =
    `${prefix}${gameCount} ${gameLabel}, ${lossCount} loss(es), ${deckCount} deck(s), ${snapshotCount} board snapshot(s), ${payload.entries} entries, ${logCount} log file(s), archived ${archiveCount}${duplicateText}${companionText}${removalText}, detailed logs: ${payload.detailed_logs}${latest ? `, latest ${latest}` : ""}${cardWarning}`;
  renderValidationSummary(payload.validation_report);
}

function renderValidationSummary(report) {
  if (!report || !report.summary) {
    els.validationSummary.innerHTML = "";
    return;
  }
  const summary = report.summary;
  const missing = report.missing_real_log_cases || [];
  const coverageCounts = summary.coverage_counts || {};
  const coverage = Object.entries(coverageCounts)
    .map(([level, count]) => `${level}: ${count}`)
    .join(", ") || "none";
  els.validationSummary.innerHTML = `
    <strong>Parser validation</strong>
    <span>${summary.review_games || 0} review game(s), coverage ${escapeHtml(coverage)}</span>
    <span>${summary.damage_assignment_cards || 0} damage-assignment cards, ${summary.multi_blocker_attackers || 0} multi-blocker attackers, ${summary.non_player_attack_targets || 0} battle/planeswalker targets</span>
    ${missing.length ? `<ul>${missing.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>` : '<p class="muted">No validation gaps in this import.</p>'}
  `;
}

async function selectGame(index) {
  if (!state.importId) return;
  try {
    const payload = await api(`/api/imports/${state.importId}/games/${index}?max_pivots=8&transport=review-v2`);
    state.selectedGame = payload;
    renderGame(payload);
  } catch (error) {
    state.selectedGame = null;
    clearGameViews(error.message);
    els.importMeta.textContent = error.message;
  }
}

function renderGame(payload) {
  const game = payload.game;
  els.gameTitle.textContent = `${game.result.toUpperCase()} - ${game.queue || game.event_id || "Unknown queue"}`;
  const deckMeta = game.deck_card_count ? ` | ${game.deck_card_count}-card deck` : "";
  const coverageMeta = game.parser_evidence?.coverage_level
    ? ` | ${game.parser_evidence.coverage_level} evidence`
    : "";
  els.gameMeta.textContent =
    `Match ${game.match_id} | ${game.max_turn} turns | ${game.snapshot_count} snapshots${deckMeta}${coverageMeta}`;
  const snapshotIndex = payload.snapshot_index?.length ? payload.snapshot_index : payload.snapshots;
  renderSnapshotSelect(snapshotIndex || []);
  selectSnapshot(snapshotIndex?.at(-1)?.index);
  renderAnalysis(payload.analysis, payload.parser_evidence || game.parser_evidence, game.log_stats);
  renderUntappedReplayHelper(payload);
  renderExternalEvidence(payload.external_artifacts || []);
  renderDownloadReplayLink(payload.external_artifacts || []);
  loadPrivacyPreview(game.index);
  renderTimeline(payload.reduced_timeline);
  els.exportPacketButton.disabled = false;
  els.untappedImportButton.disabled = false;
  document.body.dataset.gameSelected = "1";
}

async function loadPrivacyPreview(gameIndex) {
  if (!state.importId || gameIndex === undefined || gameIndex === null) return;
  try {
    const payload = await api(`/api/imports/${state.importId}/games/${gameIndex}/privacy-preview`);
    renderPrivacyPreview(payload);
  } catch (error) {
    els.privacyPreview.innerHTML = `<div class="error">${escapeHtml(error.message)}</div>`;
  }
}

function renderPrivacyPreview(payload) {
  const counts = payload.counts || {};
  const game = state.selectedGame?.game || {};
  const artifacts = state.selectedGame?.external_artifacts || [];
  const meta = state.meta?.snapshot || null;
  const metaMatch = (payload.meta_snapshot?.matches?.player_deck_matches || [])[0];
  const rows = [];
  rows.push(["Parsed game", `${game.max_turn || 0} turns, ${counts.snapshots || 0} board snapshots, ${counts.timeline_events || 0} timeline events`]);
  rows.push(["Your deck", game.deck_card_count ? `${game.deck_card_count} cards` : "not recovered"]);
  if (artifacts.length) {
    const decks = artifacts[0].parsed_payload?.summary?.deck_names || [];
    const status = artifacts[0].parsed_payload?.corroboration?.status || "attached";
    rows.push(["Untapped replay", `${status}${decks.length ? ` (${decks.join(", ")})` : ""}`]);
  } else {
    rows.push(["Untapped replay", "not attached"]);
  }
  if (meta) {
    const deckCount = (state.meta.status?.deck_count) ?? (meta.decklists || []).length;
    rows.push(["Meta context", `${meta.source_name || "meta"}, ${deckCount} decks${metaMatch ? `, closest: ${metaMatch.name}` : ""}`]);
  } else {
    rows.push(["Meta context", "none pulled (refresh in Settings)"]);
  }
  els.privacyPreview.innerHTML = `
    <dl class="packet-breakdown">
      ${rows.map(([key, value]) => `<div><dt>${escapeHtml(key)}</dt><dd>${escapeHtml(value)}</dd></div>`).join("")}
    </dl>
  `;
}

function renderDownloadReplayLink(artifacts) {
  const replayArtifacts = (artifacts || []).filter((artifact) => artifact.source_url);
  if (!els.downloadReplayLink) return;
  if (!replayArtifacts.length) {
    els.downloadReplayLink.classList.add("empty");
    els.downloadReplayLink.innerHTML = "No Untapped replay attached for the selected game.";
    return;
  }
  els.downloadReplayLink.classList.remove("empty");
  els.downloadReplayLink.innerHTML = `
    <div>
      <strong>Replay to watch</strong>
      <span>${escapeHtml(replaySourceLabel(replayArtifacts[0]))}</span>
    </div>
    <div class="replay-link-list">
      ${replayArtifacts.map((artifact, index) => `
        <a href="${escapeHtml(artifact.source_url)}" target="_blank" rel="noreferrer">
          ${replayArtifacts.length > 1 ? `Replay ${index + 1}` : "Open Untapped replay"}
        </a>
      `).join("")}
    </div>
  `;
}

function replaySourceLabel(artifact) {
  if (artifact.source_type === "untapped_companion_local_log") {
    return "Found automatically from local Untapped Companion logs.";
  }
  return "Attached from the pasted Untapped URL.";
}

function renderUntappedReplayHelper(payload) {
  const game = payload.game || {};
  const deckHints = (payload.deck || [])
    .map((entry) => entry.card_name || entry.label || "")
    .filter(Boolean)
    .slice(0, 8);
  const opponentHints = opponentCardHints(payload).slice(0, 8);
  const timeHint = game.last_timestamp || game.first_timestamp || "unknown time";
  const rows = [
    ["Last seen", timeHint],
    ["Match ID", game.match_id || "unknown"],
    ["Queue", game.queue || game.event_id || "unknown"],
    ["Result", game.result || "unknown"],
    ["Turns", game.max_turn || "unknown"],
  ];
  els.untappedReplayHelper.innerHTML = `
    <strong>Replay match</strong>
    <dl class="hint-grid">
      ${rows.map(([label, value]) => `
        <div><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd></div>
      `).join("")}
    </dl>
    <small>Player deck: ${deckHints.length ? deckHints.map((name) => escapeHtml(name)).join(", ") : "deck not recovered"}</small>
    <small>Opponent cards: ${opponentHints.length ? opponentHints.map((name) => escapeHtml(name)).join(", ") : "no public opponent cards found in snapshots"}</small>
  `;
}

function opponentCardHints(payload) {
  if (payload.opponent_card_hints?.length) {
    return payload.opponent_card_hints;
  }
  const game = payload.game || {};
  const opponentSeat = String(game.opponent_seat_id || "");
  if (!opponentSeat) return [];
  const seen = new Set();
  const snapshots = (payload.snapshots || []).slice(-6).reverse();
  for (const snapshot of snapshots) {
    for (const zone of ["battlefield", "graveyards", "known_hands"]) {
      const cards = (snapshot[zone] || {})[opponentSeat] || [];
      for (const card of cards) addCardHint(seen, card);
    }
    for (const card of snapshot.stack || []) {
      if (String(card.owner_seat_id || card.controller_seat_id || "") === opponentSeat) {
        addCardHint(seen, card);
      }
    }
  }
  return Array.from(seen);
}

function addCardHint(seen, card) {
  const name = card?.card_name || card?.label || "";
  if (!name) return;
  seen.add(name);
}

function renderSnapshotSelect(snapshots) {
  els.snapshotSelect.innerHTML = snapshots.map((snapshot) => `
    <option value="${escapeHtml(snapshot.index)}">
      ${escapeHtml(turnLabel(snapshot.turn))} ${escapeHtml(snapshot.phase || "")} ${escapeHtml(snapshot.step || "")}
    </option>
  `).join("");
  els.snapshotSelect.disabled = !snapshots.length;
  if (snapshots.length) {
    els.snapshotSelect.value = snapshots.at(-1).index;
  }
  els.snapshotSelect.onchange = () => {
    markSelectedTimelineEvent(null);
    selectSnapshot(els.snapshotSelect.value);
  };
}

async function selectSnapshot(index) {
  if (!state.selectedGame) return;
  let snapshot = state.selectedGame.snapshots.find(
    (item) => String(item.index) === String(index)
  );
  if (!snapshot && index !== undefined && index !== null && state.importId) {
    const requestedImportId = state.importId;
    const requestedGameIndex = state.selectedGame.game?.index;
    try {
      const payload = await api(
        `/api/imports/${requestedImportId}/games/${requestedGameIndex}/snapshots/${index}`
      );
      if (
        state.importId !== requestedImportId
        || state.selectedGame?.game?.index !== requestedGameIndex
      ) return;
      snapshot = payload.snapshot;
      if (snapshot) {
        state.selectedGame.snapshots.push(snapshot);
        state.selectedGame.snapshots.sort((left, right) => Number(left.index) - Number(right.index));
      }
    } catch (error) {
      els.snapshotView.innerHTML = `<div class="error">${escapeHtml(error.message)}</div>`;
      return;
    }
  }
  if (snapshot) {
    els.snapshotSelect.value = snapshot.index;
  }
  renderSnapshot(snapshot, state.selectedGame.game);
}

function renderSnapshot(snapshot, game) {
  if (!snapshot) {
    els.snapshotView.innerHTML = '<div class="empty">No snapshots found.</div>';
    return;
  }
  const life = Object.entries(snapshot.life_totals)
    .map(([seat, value]) => `<span>${seatLabel(seat, game)}: ${value}</span>`)
    .join("");
  const hands = Object.entries(snapshot.hand_counts)
    .map(([seat, value]) => `<span>${seatLabel(seat, game)} hand: ${value}</span>`)
    .join("");
  els.snapshotView.innerHTML = `
    <div class="stat-line">${life}${hands}</div>
    ${zoneGroup("Battlefield", snapshot.battlefield, game)}
    ${zoneGroup("Known hand", snapshot.known_hands, game)}
    ${zoneGroup("Graveyard", snapshot.graveyards, game)}
    ${flatZone("Stack", snapshot.stack)}
    ${flatZone("Exile", snapshot.exile)}
  `;
}

function zoneGroup(title, groups, game) {
  const entries = Object.entries(groups || {});
  if (!entries.length) return `<div class="zone"><h3>${title}</h3><p class="muted">None</p></div>`;
  return `<div class="zone"><h3>${title}</h3>${entries.map(([seat, cards]) => `
    <div class="seat-group">
      <div class="seat-name">${seatLabel(seat, game)}</div>
      <div class="cards">${cards.map(cardPill).join("") || '<span class="muted">None</span>'}</div>
    </div>
  `).join("")}</div>`;
}

function flatZone(title, cards) {
  if (!cards || !cards.length) return "";
  return `<div class="zone"><h3>${title}</h3><div class="cards">${cards.map(cardPill).join("")}</div></div>`;
}

function cardPill(card) {
  const type = card.card_type_line ? `<small>${escapeHtml(card.card_type_line)}</small>` : "";
  return `<span class="card-pill">${escapeHtml(card.label)}${type}</span>`;
}

function renderAnalysis(analysis, parserEvidence, logStats) {
  els.analysisView.innerHTML = `
    <p>${escapeHtml(analysis.game_summary)}</p>
    ${renderLogStats(logStats)}
    ${renderParserEvidence(parserEvidence)}
    <h3>Pivotal moments</h3>
    <ol class="pivots">${analysis.pivotal_moments.map((pivot) => `
      <li>
        <strong>${turnLabel(pivot.turn)} ${escapeHtml(pivot.category)}</strong>
        <span>${escapeHtml(pivot.summary)}</span>
        <small>score ${pivot.score}, ${escapeHtml(pivot.confidence)}</small>
        ${evidenceDetails(pivot.evidence)}
      </li>
    `).join("")}</ol>
  `;
}

function renderLogStats(stats) {
  if (!stats || !Array.isArray(stats.seats)) return "";
  const rows = stats.seats.map((seat) => `
    <div class="log-stat-row">
      <strong>${escapeHtml(seat.label || `Seat ${seat.seat_id}`)}</strong>
      <span>${escapeHtml(`${seat.cards_drawn || 0} draws`)}</span>
      <span>${escapeHtml(`${seat.spells_cast || 0} spells`)}</span>
      <span>${escapeHtml(`${seat.lands_played || 0} lands`)}</span>
      <span>${escapeHtml(`${seat.mulligan_choices || 0} mulligans`)}</span>
      <span>${escapeHtml(`life ${emptyStat(seat.first_life_total)} -> ${emptyStat(seat.last_life_total)}`)}</span>
    </div>
  `).join("");
  const limitations = Array.isArray(stats.limitations)
    ? stats.limitations.map((item) => `<small>${escapeHtml(item)}</small>`).join("")
    : "";
  return `
    <h3>Log-derived game stats</h3>
    <div class="log-stats">
      ${(stats.first_active_label || stats.winner_label) ? `
        <div class="log-stat-row summary">
          ${stats.first_active_label ? `<span>First active: ${escapeHtml(stats.first_active_label)}</span>` : ""}
          ${stats.winner_label ? `<span>Winner: ${escapeHtml(stats.winner_label)}</span>` : ""}
        </div>
      ` : ""}
      ${rows}
      ${limitations ? `<div class="log-stat-limitations">${limitations}</div>` : ""}
    </div>
  `;
}

function emptyStat(value) {
  return value === null || value === undefined ? "?" : String(value);
}

function renderParserEvidence(evidence) {
  if (!evidence) return "";
  const counts = [
    `${evidence.reduced_timeline_events || 0} reduced events`,
    `${evidence.snapshots || 0} snapshots`,
    `${evidence.combat_events || 0} combat events`,
    `${evidence.combat_snapshot_cards || 0} combat-labeled cards`,
    `${evidence.damage_assignment_cards || 0} damage-assignment cards`,
  ];
  const warnings = evidence.warnings || [];
  return `
    <h3>Parser confidence</h3>
    <div class="parser-evidence">
      <strong>${escapeHtml(evidence.coverage_level || "unknown")} coverage</strong>
      <span>${counts.map((item) => escapeHtml(item)).join(" | ")}</span>
      ${warnings.length ? `<ul>${warnings.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>` : '<p class="muted">No parser evidence warnings.</p>'}
    </div>
  `;
}

function renderExternalEvidence(artifacts) {
  if (els.untappedAttachedBadge) els.untappedAttachedBadge.hidden = !artifacts.length;
  if (!artifacts.length) {
    els.externalEvidenceView.innerHTML = "";
    return;
  }
  els.externalEvidenceView.innerHTML = artifacts.map((artifact) => {
    const parsed = artifact.parsed_payload || {};
    const summary = parsed.summary || {};
    const schema = parsed.schema_diagnostics || summary.schema_diagnostics || {};
    const parseDiagnostics = parsed.parse_diagnostics || {};
    const corroboration = parsed.corroboration || {};
    const comparison = parsed.comparison || {};
    const deckNames = summary.deck_names || [];
    const notes = corroboration.notes || [];
    return `
      <div class="artifact">
        <strong>Attached: ${escapeHtml(artifact.source_type || "external replay")}</strong>
        <span>${escapeHtml(corroboration.status || "not checked")} (${escapeHtml(artifact.confidence || "unknown")})</span>
        <small>${escapeHtml(artifact.source_url || "")}</small>
        <small>${summary.log_characters || 0} replay log characters, ${summary.deck_count || 0} deck payload(s)</small>
        ${deckNames.length ? `<small>Decks: ${deckNames.map((name) => escapeHtml(name)).join(", ")}</small>` : ""}
        ${replayDiagnosticsBlock(schema, parseDiagnostics)}
        ${notes.length ? `<ul>${notes.map((note) => `<li>${escapeHtml(note)}</li>`).join("")}</ul>` : ""}
        ${comparisonBlock("Confirmed by both", comparison.confirmed_by_both)}
        ${comparisonBlock("Arena log only", comparison.arena_log_only)}
        ${comparisonBlock("Untapped replay only", comparison.untapped_replay_only)}
        ${comparisonBlock("Conflict", comparison.conflicts)}
      </div>
    `;
  }).join("");
}

function replayDiagnosticsBlock(schema, parseDiagnostics) {
  const schemaWarnings = schema.warnings || [];
  const parseWarnings = parseDiagnostics.warnings || [];
  const warnings = [...schemaWarnings, ...parseWarnings];
  const payloadKeys = schema.payload_keys || [];
  const missingOptional = schema.missing_optional_fields || [];
  const matchIds = parseDiagnostics.match_ids || [];
  return `
    <details class="artifact-diagnostics">
      <summary>Replay import diagnostics</summary>
      <small>Schema: ${escapeHtml(schema.schema_name || "unknown")} (${schema.valid ? "valid" : "not validated"})</small>
      <small>Parser: ${escapeHtml(parseDiagnostics.status || "unknown")} | ${parseDiagnostics.game_count || 0} game(s), ${parseDiagnostics.json_entries || 0} JSON event(s)</small>
      ${matchIds.length ? `<small>Replay match IDs: ${matchIds.map((item) => escapeHtml(item)).join(", ")}</small>` : ""}
      ${payloadKeys.length ? `<small>Payload keys: ${payloadKeys.map((item) => escapeHtml(item)).join(", ")}</small>` : ""}
      ${missingOptional.length ? `<small>Missing optional fields: ${missingOptional.map((item) => escapeHtml(item)).join(", ")}</small>` : ""}
      ${warnings.length ? `<ul>${warnings.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>` : '<p class="muted">No replay import warnings.</p>'}
    </details>
  `;
}

function comparisonBlock(title, items) {
  if (!items || !items.length) return "";
  return `
    <details class="comparison-block" open>
      <summary>${escapeHtml(title)}</summary>
      <ul>${items.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>
    </details>
  `;
}

function evidenceDetails(items) {
  if (!items || !items.length) return "";
  return `
    <details class="evidence">
      <summary>Evidence</summary>
      <ul>${items.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>
    </details>
  `;
}

function listBlock(title, items) {
  return `<h3>${title}</h3><ul>${items.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>`;
}

function downloadBase64File(filename, encoded, contentType = "application/octet-stream") {
  const binary = atob(encoded || "");
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  const blob = new Blob([bytes], {type: contentType});
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename || "coach-packet.zip";
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

function renderTimeline(events) {
  if (!events.length) {
    els.timelineView.innerHTML = '<div class="empty">No reduced timeline events found.</div>';
    return;
  }
  state.selectedTimelineEventKey = null;
  els.timelineView.innerHTML = events.map((event, index) => {
    const snapshotIndex = snapshotIndexForEvent(event);
    const eventKey = `${event.entry_index}-${index}`;
    const ariaLabel = `Show board near ${turnLabel(event.turn)} ${event.kind}: ${event.summary}`;
    return `
    <button type="button"
      class="timeline-event ${classToken(event.kind)}"
      data-event-key="${escapeHtml(eventKey)}"
      data-snapshot-index="${escapeHtml(snapshotIndex)}"
      aria-label="${escapeHtml(ariaLabel)}">
      <div class="event-time">${turnLabel(event.turn)}</div>
      <div class="event-body">
        <strong>${escapeHtml(event.kind)}</strong>
        <span>${escapeHtml(event.summary)}</span>
        ${event.card_name ? `<small>${escapeHtml(event.card_name)}</small>` : ""}
      </div>
    </button>
  `;
  }).join("");
  for (const button of els.timelineView.querySelectorAll(".timeline-event")) {
    button.addEventListener("click", () => {
      if (button.dataset.snapshotIndex === "") return;
      selectSnapshot(button.dataset.snapshotIndex);
      markSelectedTimelineEvent(button.dataset.eventKey);
      els.snapshotView.scrollIntoView({block: "nearest", behavior: "smooth"});
    });
  }
}

function snapshotIndexForEvent(event) {
  const snapshots = state.selectedGame?.snapshot_index?.length
    ? state.selectedGame.snapshot_index
    : (state.selectedGame?.snapshots || []);
  if (!snapshots.length || typeof event.entry_index !== "number") return "";
  let selected = snapshots[0];
  for (const snapshot of snapshots) {
    if (typeof snapshot.entry_index !== "number") continue;
    if (snapshot.entry_index <= event.entry_index) {
      selected = snapshot;
    } else {
      break;
    }
  }
  return selected.index;
}

function markSelectedTimelineEvent(eventKey) {
  state.selectedTimelineEventKey = eventKey;
  for (const button of els.timelineView.querySelectorAll(".timeline-event")) {
    button.classList.toggle("selected", Boolean(eventKey) && button.dataset.eventKey === eventKey);
  }
}

function clearGameViews(message) {
  els.gameTitle.textContent = "No game loaded";
  els.gameMeta.textContent = "";
  els.snapshotSelect.innerHTML = "";
  els.snapshotSelect.disabled = true;
  els.snapshotView.innerHTML = `<div class="empty">${escapeHtml(message)}</div>`;
  els.analysisView.innerHTML = `<div class="empty">${escapeHtml(message)}</div>`;
  els.privacyPreview.innerHTML = "";
  if (els.downloadReplayLink) {
    els.downloadReplayLink.classList.add("empty");
    els.downloadReplayLink.innerHTML = "Pick a game to see its replay link.";
  }
  els.untappedReplayHelper.innerHTML = '<div class="empty">Select a game to see replay match hints.</div>';
  els.externalEvidenceView.innerHTML = "";
  els.timelineView.innerHTML = `<div class="empty">${escapeHtml(message)}</div>`;
  els.exportPacketButton.disabled = true;
  els.untappedImportButton.disabled = true;
  if (els.untappedAttachedBadge) els.untappedAttachedBadge.hidden = true;
  delete document.body.dataset.gameSelected;
}

loadDefaultPaths();
loadSavedReviews();
loadMeta();
loadReadiness();
loadSeasonBackups();
"""


STYLES_CSS = """:root {
  color-scheme: dark;
  --bg: #0e1220;
  --sidebar: #141a2c;
  --panel: #1a2138;
  --panel-2: #212a45;
  --panel-3: #283255;
  --line: #2a3352;
  --line-2: #3a456b;
  --text: #e8ecf8;
  --muted: #9aa4c2;
  --faint: #6b7796;
  --brand: #7c5cff;
  --brand-2: #9f86ff;
  --brand-soft: rgba(124, 92, 255, 0.16);
  --accent: #38c6aa;
  --gold: #e3b85f;
  --win: #46c478;
  --loss: #ff6f7d;
  --danger: #ff6f7d;
  --radius: 14px;
  --radius-sm: 9px;
  --shadow: 0 16px 40px rgba(3, 6, 18, 0.45);
  --shadow-sm: 0 4px 14px rgba(3, 6, 18, 0.3);
  --font: "Inter", "Segoe UI", system-ui, Arial, sans-serif;
}

* {
  box-sizing: border-box;
}

html, body {
  margin: 0;
}

body {
  background:
    radial-gradient(1100px 620px at 88% -12%, rgba(124, 92, 255, 0.16), transparent 60%),
    radial-gradient(900px 560px at -8% 8%, rgba(56, 198, 170, 0.10), transparent 55%),
    var(--bg);
  color: var(--text);
  font-family: var(--font);
  font-size: 14px;
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
}

button, input, select, textarea {
  font: inherit;
  color: inherit;
}

h1, h2, h3, h4 {
  margin: 0;
  line-height: 1.2;
  font-weight: 700;
}

code {
  font-family: "JetBrains Mono", "Cascadia Code", Consolas, monospace;
  font-size: 0.92em;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--line);
  border-radius: 5px;
  padding: 1px 5px;
}

a { color: var(--brand-2); }

::-webkit-scrollbar { width: 11px; height: 11px; }
::-webkit-scrollbar-thumb { background: #2b344f; border-radius: 8px; border: 3px solid transparent; background-clip: padding-box; }
::-webkit-scrollbar-thumb:hover { background: #3a456b; background-clip: padding-box; }

/* ---------- Shell ---------- */
.app-shell {
  display: grid;
  grid-template-columns: 268px 1fr;
  min-height: 100vh;
}

.sidebar {
  position: sticky;
  top: 0;
  align-self: start;
  height: 100vh;
  overflow-y: auto;
  background: linear-gradient(180deg, #161d31 0%, #131829 100%);
  border-right: 1px solid var(--line);
  padding: 20px 16px;
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.brand {
  display: flex;
  align-items: center;
  gap: 12px;
}

.brand-mark {
  width: 42px;
  height: 42px;
  border-radius: 12px;
  display: grid;
  place-items: center;
  font-weight: 800;
  font-size: 15px;
  letter-spacing: 0.5px;
  color: #fff;
  background: linear-gradient(140deg, var(--brand) 0%, #5b8bff 100%);
  box-shadow: 0 6px 18px rgba(124, 92, 255, 0.45);
}

.brand h1 {
  font-size: 19px;
  letter-spacing: 0.2px;
}

/* ---------- Workflow nav ---------- */
.workflow-nav {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.workflow-step {
  display: flex;
  align-items: center;
  gap: 11px;
  width: 100%;
  text-align: left;
  padding: 9px 11px;
  border: 1px solid transparent;
  border-radius: 10px;
  background: transparent;
  color: var(--muted);
  cursor: pointer;
  font-weight: 600;
  transition: background 0.12s ease, color 0.12s ease, border-color 0.12s ease;
}

.workflow-step:hover {
  background: rgba(255, 255, 255, 0.04);
  color: var(--text);
}

.workflow-step.active {
  background: var(--brand-soft);
  border-color: rgba(124, 92, 255, 0.5);
  color: #fff;
}

.step-index {
  flex: none;
  width: 22px;
  height: 22px;
  border-radius: 7px;
  display: grid;
  place-items: center;
  font-size: 12px;
  font-weight: 800;
  background: rgba(255, 255, 255, 0.06);
  color: var(--muted);
}

.workflow-step.active .step-index {
  background: linear-gradient(140deg, var(--brand), #5b8bff);
  color: #fff;
}

.step-label { font-size: 13.5px; }

/* ---------- Sidebar panels ---------- */
.sidebar-health {
  border-top: 1px solid var(--line);
  padding-top: 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.pane-title {
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 0.7px;
  text-transform: uppercase;
  color: var(--faint);
}

.setup-status {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.status-row {
  display: flex;
  align-items: baseline;
  gap: 7px;
  font-size: 12.5px;
  line-height: 1.35;
}
.status-dot {
  width: 7px;
  height: 7px;
  flex: 0 0 auto;
  border-radius: 50%;
  position: relative;
  top: -1px;
  background: rgba(255, 255, 255, 0.22);
}
.status-dot.ready { background: rgba(70, 196, 120, 0.75); }
.status-dot.warn { background: rgba(227, 184, 95, 0.7); }
.status-dot.missing { background: rgba(255, 111, 125, 0.7); }
.status-line {
  min-width: 0;
  overflow-wrap: anywhere;
  color: var(--muted);
}
.status-label {
  font-weight: 600;
  color: #b4bdd6;
  margin-right: 2px;
}

/* ---------- Stage / screens ---------- */
.stage {
  min-width: 0;
  padding: 26px 30px 60px;
  display: flex;
  flex-direction: column;
  gap: 20px;
}

.screen {
  display: flex;
  flex-direction: column;
  gap: 18px;
  animation: fade-in 0.18s ease;
}

@keyframes fade-in {
  from { opacity: 0; transform: translateY(4px); }
  to { opacity: 1; transform: none; }
}

.screen-head h2 {
  font-size: 22px;
}

.screen-head p {
  margin: 6px 0 0;
  color: var(--muted);
  max-width: 70ch;
}

/* ---------- Workflow visibility ---------- */
.workflow-panel {
  display: none !important;
}

body[data-workflow-view="dashboard"] .workflow-panel[data-workflow-panel~="dashboard"],
body[data-workflow-view="import"] .workflow-panel[data-workflow-panel~="import"],
body[data-workflow-view="review"] .workflow-panel[data-workflow-panel~="review"],
body[data-workflow-view="download"] .workflow-panel[data-workflow-panel~="download"],
body[data-workflow-view="removal"] .workflow-panel[data-workflow-panel~="removal"],
body[data-workflow-view="settings"] .workflow-panel[data-workflow-panel~="settings"] {
  display: flex !important;
}

body[data-workflow-view="review"] .topbar.workflow-panel[data-workflow-panel~="review"],
body[data-workflow-view="download"] .topbar.workflow-panel[data-workflow-panel~="download"] {
  display: flex !important;
}

body[data-workflow-view="download"] .topbar-download {
  display: none;
}

/* ---------- Cards ---------- */
.card {
  background: linear-gradient(180deg, var(--panel) 0%, #181f34 100%);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  padding: 18px;
  box-shadow: var(--shadow-sm);
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.pane-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.muted, .meta { color: var(--muted); }
.meta { font-size: 12.5px; }
small { color: var(--muted); }

.empty {
  color: var(--faint);
  padding: 10px 0;
  font-size: 13px;
}

.error {
  color: var(--danger);
  background: rgba(255, 111, 125, 0.08);
  border: 1px solid rgba(255, 111, 125, 0.3);
  border-radius: var(--radius-sm);
  padding: 9px 11px;
  margin: 4px 0;
}

/* ---------- Buttons ---------- */
.primary, .secondary, .ghost,
.game-row, .saved-row, .archive-row,
.dashboard-review, .export-row button,
.saved-delete, .saved-load,
.profile-event-actions button {
  font-family: inherit;
  cursor: pointer;
  border-radius: var(--radius-sm);
  border: 1px solid var(--line-2);
  transition: transform 0.05s ease, background 0.12s ease, border-color 0.12s ease, box-shadow 0.12s ease;
}

.primary {
  border: 0;
  padding: 11px 18px;
  font-weight: 700;
  color: #fff;
  background: linear-gradient(135deg, var(--brand) 0%, #5b8bff 100%);
  box-shadow: 0 8px 20px rgba(124, 92, 255, 0.35);
}

.primary:hover { filter: brightness(1.06); }
.primary:active { transform: translateY(1px); }

.secondary {
  padding: 9px 14px;
  font-weight: 600;
  color: var(--text);
  background: var(--panel-2);
}

.secondary:hover { background: var(--panel-3); border-color: var(--brand); }

.ghost {
  padding: 8px 14px;
  font-weight: 600;
  color: var(--brand-2);
  background: transparent;
  border-color: rgba(124, 92, 255, 0.4);
}

.ghost:hover { background: var(--brand-soft); }

button:disabled {
  opacity: 0.45;
  cursor: not-allowed;
  filter: none;
  box-shadow: none;
}

.button-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

/* ---------- Removal analytics ---------- */
.removal-screen {
  gap: 16px;
}

.removal-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 18px;
}

.removal-head p {
  margin: 6px 0 6px;
}

.removal-status,
#removal-status {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 12px;
}

.removal-filters-card {
  padding: 14px;
  overflow: hidden;
}

/* One compact row: Search | Graph | Category | Archetype (timing below). */
.removal-filters {
  display: flex;
  flex-wrap: nowrap;
  align-items: flex-end;
  justify-content: flex-start;
  gap: 10px;
  min-width: 0;
  width: 100%;
}

.removal-filter-timing {
  margin-top: 10px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.removal-filter-timing[hidden] {
  display: none;
}

/* Equal label stack so every control sits on the same baseline. */
.removal-filters > .removal-search-field,
.removal-filters > .removal-mode-control,
.removal-filters > .removal-category-control,
.removal-filters > .removal-archetype-field {
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  flex: 0 0 auto;
  min-width: 0;
  margin: 0;
}

.removal-filters > .removal-search-field > span,
.removal-filters > .removal-mode-control > span,
.removal-filters > .removal-category-control > span,
.removal-filters > .removal-archetype-field > span {
  display: block;
  margin-bottom: 5px;
  line-height: 1.2;
  min-height: 1.2em;
  color: var(--muted);
  font-size: 12px;
  font-weight: 600;
}

/* Override global input { width:100% } — only wide enough for placeholder text. */
.removal-filters .removal-search-field input[type="text"] {
  width: 11.75rem;
  max-width: 11.75rem;
  min-width: 11.75rem;
  box-sizing: border-box;
}

.removal-filters .removal-archetype-field select {
  width: 9.5rem;
  max-width: 9.5rem;
  min-width: 9.5rem;
  box-sizing: border-box;
}

.removal-filters .chip-row,
.removal-filters .segmented-control {
  display: flex;
  flex-wrap: nowrap;
  gap: 6px;
  width: auto;
}

.removal-filters .chip-row button,
.removal-filters .segmented-control button {
  flex: 0 0 auto;
  white-space: nowrap;
  min-height: 40px;
}

.segmented-control,
.chip-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.segmented-control button,
.chip-row button,
.tiny-button {
  font-family: inherit;
  border: 1px solid var(--line-2);
  border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, 0.04);
  color: var(--muted);
  font-size: 12px;
  font-weight: 750;
  line-height: 1;
  padding: 9px 10px;
  cursor: pointer;
}

.segmented-control button.active,
.chip-row button.active {
  color: #fff;
  background: var(--brand-soft);
  border-color: rgba(124, 92, 255, 0.58);
}

.checkline {
  display: flex;
  align-items: center;
  gap: 7px;
  min-height: 38px;
  padding: 0 8px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, 0.03);
}

.checkline input {
  width: auto;
}

.removal-graph-card {
  gap: 14px;
}

.removal-threat-chart {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-height: 260px;
}

.removal-threat-row {
  display: grid;
  grid-template-columns: minmax(190px, 1.1fr) minmax(220px, 2fr) minmax(66px, auto);
  gap: 12px;
  align-items: center;
  width: 100%;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--text);
  padding: 8px 9px;
  text-align: left;
  cursor: pointer;
}

.removal-threat-row:hover,
.removal-threat-row.selected {
  border-color: rgba(124, 92, 255, 0.45);
  background: rgba(124, 92, 255, 0.09);
}

.threat-card {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.threat-card strong,
.threat-card small {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.threat-card small {
  color: var(--muted);
  font-size: 11.5px;
}

.threat-track {
  height: 13px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.06);
  overflow: hidden;
}

.threat-fill {
  display: block;
  height: 100%;
  min-width: 3px;
  border-radius: inherit;
  background: linear-gradient(90deg, var(--accent), #5b8bff);
}

.threat-fill.board_wipe {
  background: linear-gradient(90deg, #ff7a90, #e3b85f);
}

.threat-fill.counterspell {
  background: linear-gradient(90deg, #5b8bff, #61d0ff);
}

.threat-fill.bounce_tempo {
  background: linear-gradient(90deg, #46c478, #61d0ff);
}

.threat-value {
  justify-self: end;
  color: var(--text);
  font-size: 12.5px;
  font-weight: 800;
  white-space: nowrap;
}

.removal-timing-strip {
  display: grid;
  grid-template-columns: repeat(10, minmax(0, 1fr));
  gap: 6px;
  min-height: 58px;
}

.turn-risk {
  position: relative;
  min-width: 0;
  min-height: 54px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, 0.03);
  color: var(--muted);
  padding: 6px 5px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  overflow: hidden;
  cursor: pointer;
}

.turn-risk:hover,
.turn-risk.active {
  border-color: rgba(124, 92, 255, 0.48);
  color: var(--text);
}

.turn-risk:disabled {
  cursor: default;
  opacity: 0.45;
}

.turn-risk:disabled:hover {
  border-color: var(--line);
  color: var(--muted);
}

.turn-risk strong,
.turn-risk small {
  position: relative;
  z-index: 1;
}

.turn-risk strong {
  font-size: 11px;
}

.turn-risk small {
  font-size: 10px;
}

.turn-risk-bar {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  background: rgba(124, 92, 255, 0.22);
}

.removal-table-card {
  min-height: 360px;
}

.removal-table-wrap {
  overflow: auto;
  max-height: 620px;
}

.removal-table {
  width: 100%;
  min-width: 820px;
  border-collapse: collapse;
}

.removal-table th,
.removal-table td {
  padding: 9px 8px;
  border-bottom: 1px solid var(--line);
  text-align: left;
  vertical-align: top;
}

.removal-table th {
  color: var(--faint);
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.5px;
  white-space: nowrap;
}

.removal-row {
  cursor: pointer;
}

.removal-row:hover,
.removal-row.selected {
  background: rgba(124, 92, 255, 0.1);
}

.removal-row td:first-child {
  border-left: 3px solid transparent;
  padding-left: 10px;
}

.removal-drawer-overlay {
  position: fixed;
  inset: 0;
  z-index: 40;
  display: flex;
  justify-content: flex-end;
  background: rgba(4, 8, 18, 0.56);
}

.removal-drawer-overlay[hidden] {
  display: none;
}

.removal-drawer {
  width: min(420px, calc(100vw - 24px));
  height: 100%;
  overflow: auto;
  background: linear-gradient(180deg, var(--panel) 0%, #181f34 100%);
  border-left: 1px solid var(--line);
  box-shadow: -18px 0 40px rgba(0, 0, 0, 0.32);
  padding: 18px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.mini-badge,
.evidence-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  width: fit-content;
  border-radius: 999px;
  padding: 2px 7px;
  font-size: 11px;
  font-weight: 700;
  line-height: 1.4;
}

.mini-badge {
  margin: 4px 3px 0 0;
  color: var(--muted);
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--line);
}

.evidence-badge.high,
.evidence-badge.curated {
  color: #dff8eb;
  background: rgba(70, 196, 120, 0.16);
  border: 1px solid rgba(70, 196, 120, 0.35);
}

.evidence-badge.medium {
  color: #fff0c7;
  background: rgba(227, 184, 95, 0.14);
  border: 1px solid rgba(227, 184, 95, 0.35);
}

.evidence-badge.meta {
  color: #d9edff;
  background: rgba(91, 139, 255, 0.14);
  border: 1px solid rgba(91, 139, 255, 0.35);
}

.evidence-badge.low {
  color: var(--muted);
  background: rgba(255, 255, 255, 0.05);
  border: 1px solid var(--line);
}

.removal-card-detail {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.removal-detail-head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  align-items: flex-start;
  border-bottom: 1px solid var(--line);
  padding-bottom: 10px;
}

.removal-detail-head h3 {
  font-size: 18px;
}

.removal-detail-title {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}

.detail-type {
  color: var(--muted);
  font-size: 12.5px;
}

.removal-detail-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.mana-cost {
  color: var(--text);
  font-size: 12px;
  font-weight: 800;
  white-space: nowrap;
}

.oracle-text {
  white-space: pre-wrap;
  color: var(--muted);
  margin: 0;
}

.badge-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.detail-stat-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}

.detail-stat {
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, 0.03);
  padding: 8px;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.detail-stat span {
  color: var(--faint);
  font-size: 11px;
  text-transform: uppercase;
  font-weight: 800;
}

.detail-stat strong {
  font-size: 15px;
}

.evidence-row {
  border-top: 1px solid var(--line);
  padding: 9px 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.coach-actions { margin-bottom: 2px; }

/* ---------- Forms ---------- */
label {
  display: block;
}

label > span {
  display: block;
  margin-bottom: 5px;
  color: var(--muted);
  font-size: 12px;
  font-weight: 600;
}

input[type="text"], input[type="password"], select, textarea {
  width: 100%;
  border: 1px solid var(--line-2);
  border-radius: var(--radius-sm);
  background: #11172a;
  color: var(--text);
  padding: 9px 11px;
}

input::placeholder, textarea::placeholder { color: var(--faint); }

input:focus, select:focus, textarea:focus {
  outline: none;
  border-color: var(--brand);
  box-shadow: 0 0 0 3px var(--brand-soft);
}

input[type="text"], input[type="password"], select { min-height: 40px; }

textarea { min-height: 110px; resize: vertical; }

input[type="file"] {
  width: 100%;
  padding: 8px;
  background: #11172a;
  border: 1px dashed var(--line-2);
  border-radius: var(--radius-sm);
  overflow-wrap: anywhere;
}

.import-form { display: flex; flex-direction: column; gap: 12px; }
.import-form .primary { align-self: flex-start; }

.checks {
  display: grid;
  gap: 9px;
  margin-top: 4px;
}

.checks label {
  display: flex;
  gap: 9px;
  align-items: center;
  color: var(--muted);
  font-size: 13px;
}

.checks input[type="checkbox"] { width: 16px; height: 16px; accent-color: var(--brand); }

details > summary::-webkit-details-marker { display: none; }

/* ---------- Hero / dashboard ---------- */
.hero {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 22px;
  flex-wrap: wrap;
  background:
    radial-gradient(600px 200px at 100% 0%, rgba(124, 92, 255, 0.22), transparent 70%),
    linear-gradient(180deg, var(--panel-2) 0%, #1a2138 100%);
  border: 1px solid var(--line-2);
  border-radius: var(--radius);
  padding: 24px 26px;
  box-shadow: var(--shadow);
}

.hero-text h2 { font-size: 24px; }
.hero-text p { margin: 8px 0 0; color: var(--muted); max-width: 62ch; }
.hero-cta { white-space: nowrap; padding: 13px 22px; font-size: 15px; }

.dashboard-detail { display: flex; flex-direction: column; gap: 20px; flex: 1; min-height: 0; }

.dashboard-metrics {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 14px;
}

.dashboard-metric {
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  padding: 15px 16px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.dashboard-metric > span { color: var(--faint); font-size: 11px; font-weight: 800; letter-spacing: 0.5px; text-transform: uppercase; }
.dashboard-metric > strong { font-size: 26px; font-weight: 800; color: #fff; }
.dashboard-metric > small { color: var(--muted); }

.dashboard-recent { display: flex; flex-direction: column; gap: 9px; }

.dashboard-review {
  text-align: left;
  background: var(--panel);
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.dashboard-review:hover { border-color: var(--brand); background: var(--panel-2); }
.dashboard-review strong { color: var(--text); }
.dashboard-review span { color: var(--muted); font-size: 12.5px; }
.dashboard-review small { color: var(--faint); overflow-wrap: anywhere; }

/* ---------- Lists: games / saved / archives / exports ---------- */
.game-list, .saved-list, .archive-list, .export-history { display: flex; flex-direction: column; gap: 8px; }

.game-row, .dashboard-review, .saved-load, .archive-row {
  display: flex;
  flex-direction: column;
  gap: 7px;
  text-align: left;
  background: var(--panel);
  padding: 11px 12px;
  width: 100%;
}

.game-row:hover, .saved-load:hover, .archive-row:hover { border-color: var(--brand); background: var(--panel-2); }

.game-row { position: relative; }

.game-row-main { display: flex; flex-direction: column; gap: 1px; }
.game-row-main strong { font-size: 13.5px; }
.game-row-main span { color: var(--faint); font-size: 11px; overflow-wrap: anywhere; }

.result {
  align-self: flex-start;
  font-size: 10.5px;
  font-weight: 800;
  letter-spacing: 0.6px;
  text-transform: uppercase;
  padding: 3px 9px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.07);
  color: var(--muted);
}

.result.lost { background: rgba(255, 111, 125, 0.16); color: var(--loss); }
.result.won { background: rgba(70, 196, 120, 0.16); color: var(--win); }

.game-chips, .review-chips { display: flex; flex-wrap: wrap; gap: 5px; }

.game-chip, .review-chip {
  font-size: 10.5px;
  color: var(--muted);
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 2px 7px;
}

.game-chip strong, .review-chip strong { color: var(--text); }

.saved-search { margin-bottom: 2px; }

.saved-row { display: flex; align-items: stretch; gap: 7px; border: 0; padding: 0; background: none; }
.saved-load { flex: 1; }
.saved-delete {
  flex: none;
  padding: 0 12px;
  font-size: 12px;
  color: var(--muted);
  background: var(--panel-2);
}
.saved-delete:hover { color: var(--danger); border-color: var(--danger); }

.archive-row strong { font-size: 13px; }
.archive-row span { color: var(--muted); font-size: 12px; }
.archive-row small { color: var(--faint); overflow-wrap: anywhere; }

.archive-summary, .export-summary { color: var(--muted); font-size: 12.5px; }

.export-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  padding: 10px 12px;
}

.export-row strong { display: block; font-size: 13px; }
.export-row span { color: var(--muted); font-size: 12px; }
.export-row small { color: var(--faint); }
.export-actions { display: flex; gap: 6px; }
.export-row button { padding: 6px 11px; font-size: 12px; background: var(--panel-2); color: var(--text); }
.export-delete:hover { color: var(--danger); border-color: var(--danger); }

/* ---------- Topbar ---------- */
.topbar {
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  background: linear-gradient(180deg, var(--panel-2) 0%, #181f34 100%);
  border: 1px solid var(--line-2);
  border-radius: var(--radius);
  padding: 16px 20px;
}

.topbar-main { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.topbar h2 { font-size: 19px; }

.snapshot-control { display: flex; align-items: center; gap: 9px; }
.snapshot-control label { color: var(--faint); font-size: 11px; font-weight: 800; letter-spacing: 0.6px; text-transform: uppercase; }
.snapshot-control select { width: auto; min-width: 220px; }

/* ---------- Panels (board / timeline) ---------- */
.panel {
  background: linear-gradient(180deg, var(--panel) 0%, #181f34 100%);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  padding: 18px;
  display: flex;
  flex-direction: column;
  gap: 14px;
  box-shadow: var(--shadow-sm);
}

.board-row { display: grid; grid-template-columns: 1fr; gap: 18px; }

/* ---------- Snapshot / board ---------- */
.snapshot { display: flex; flex-direction: column; gap: 14px; }

.stat-line {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.stat-line span {
  background: var(--panel-2);
  border: 1px solid var(--line);
  border-radius: 999px;
  padding: 5px 12px;
  font-size: 12.5px;
  font-weight: 600;
}

.zone { display: flex; flex-direction: column; gap: 8px; }
.zone h3 { font-size: 12px; letter-spacing: 0.6px; text-transform: uppercase; color: var(--faint); }
.seat-group { display: flex; flex-direction: column; gap: 6px; }
.seat-name { font-size: 11.5px; font-weight: 700; color: var(--brand-2); }
.cards { display: flex; flex-wrap: wrap; gap: 7px; }

.card-pill {
  display: inline-flex;
  flex-direction: column;
  gap: 1px;
  background: var(--panel-2);
  border: 1px solid var(--line-2);
  border-radius: 8px;
  padding: 6px 10px;
  font-size: 12.5px;
}

.card-pill small { color: var(--faint); font-size: 10.5px; }

/* ---------- Timeline ---------- */
.timeline { display: flex; flex-direction: column; gap: 7px; }

.timeline-event {
  appearance: none;
  display: grid;
  grid-template-columns: 46px 1fr;
  gap: 12px;
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-left: 3px solid var(--line-2);
  border-radius: var(--radius-sm);
  background: var(--panel);
  color: inherit;
  cursor: pointer;
  text-align: left;
  transition: border-color 0.12s ease, background 0.12s ease;
}

.timeline-event:hover, .timeline-event:focus-visible {
  outline: none;
  border-color: var(--brand);
  background: var(--panel-2);
}

.timeline-event.selected { border-left-color: var(--brand); background: var(--brand-soft); }

.event-time { color: var(--brand-2); font-weight: 800; font-size: 13px; }
.event-body { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.event-body strong { font-size: 12px; text-transform: capitalize; }
.event-body span { color: var(--muted); font-size: 12.5px; overflow-wrap: anywhere; }
.event-body small { color: var(--gold); font-size: 11.5px; }

.timeline-event.combat-damage, .timeline-event.attackers-declared, .timeline-event.blockers-declared { border-left-color: var(--loss); }
.timeline-event.life-changed, .timeline-event.poison-counters { border-left-color: var(--gold); }
.timeline-event.spell-cast, .timeline-event.available-actions { border-left-color: var(--accent); }
.timeline-event.game-ended { border-left-color: var(--brand); }

/* ---------- Coaching ---------- */
.analysis { display: flex; flex-direction: column; gap: 10px; }
.analysis h3 { font-size: 13px; letter-spacing: 0.4px; text-transform: uppercase; color: var(--brand-2); margin-top: 6px; }
.analysis p { margin: 0; }
.analysis ul, .analysis ol { margin: 0; padding-left: 20px; display: flex; flex-direction: column; gap: 5px; }
.analysis li { line-height: 1.45; }

.pivots li { margin-bottom: 8px; }
.pivots strong { display: block; color: var(--text); }
.pivots span { display: block; color: var(--muted); }
.pivots small { color: var(--faint); }

details.evidence, details.comparison-block, details.artifact-diagnostics,
details.meta-diagnostics, details.meta-decklists {
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, 0.02);
  padding: 6px 11px;
  margin-top: 6px;
}

details.evidence > summary, details.comparison-block > summary, details.artifact-diagnostics > summary,
details.meta-diagnostics > summary, details.meta-decklists > summary {
  cursor: pointer;
  font-weight: 600;
  font-size: 12.5px;
  color: var(--brand-2);
  padding: 3px 0;
}

.privacy-preview, .replay-helper, .external-evidence, .validation-summary, .parser-evidence {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 12.5px;
}

.privacy-preview strong, .replay-helper strong, .validation-summary strong, .parser-evidence strong { font-size: 13px; }
.privacy-preview span, .replay-helper span, .validation-summary span, .parser-evidence span { color: var(--muted); }

.privacy-section-list { display: flex; flex-direction: column; gap: 6px; margin-top: 4px; }
.privacy-section-row {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: 2px 10px;
  background: var(--panel-2);
  border: 1px solid var(--line);
  border-radius: 7px;
  padding: 7px 10px;
}
.privacy-section-row small { grid-column: 1 / -1; color: var(--faint); }

.hint-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 7px; margin: 4px 0; }
.hint-grid div { background: var(--panel-2); border: 1px solid var(--line); border-radius: 7px; padding: 6px 9px; }
.hint-grid dt { color: var(--faint); font-size: 10.5px; text-transform: uppercase; letter-spacing: 0.4px; }
.hint-grid dd { margin: 1px 0 0; font-size: 12.5px; overflow-wrap: anywhere; }

.artifact, .meta-decklist {
  background: var(--panel-2);
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  padding: 11px 12px;
  display: flex;
  flex-direction: column;
  gap: 5px;
  margin-top: 6px;
}

.tag-list { display: flex; flex-wrap: wrap; gap: 5px; }
.tag-list span { font-size: 10.5px; background: var(--brand-soft); color: var(--brand-2); border-radius: 6px; padding: 2px 7px; }

.source-fields { display: grid; gap: 6px; margin: 6px 0 0; }
.source-fields div { display: grid; grid-template-columns: 110px 1fr; gap: 8px; }
.source-fields dt { color: var(--faint); font-size: 11.5px; }
.source-fields dd { margin: 0; font-size: 12px; overflow-wrap: anywhere; }

/* ---------- Log stats ---------- */
.log-stats { display: flex; flex-direction: column; gap: 7px; }
.log-stat-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
  align-items: baseline;
  background: var(--panel-2);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 8px 11px;
  font-size: 12.5px;
}
.log-stat-row.summary { background: var(--brand-soft); border-color: rgba(124, 92, 255, 0.35); }
.log-stat-row strong { color: var(--brand-2); }
.log-stat-row span { color: var(--muted); }
.log-stat-limitations { display: flex; flex-direction: column; gap: 3px; }

/* ---------- Settings / readiness ---------- */
.settings-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 18px; align-items: start; }

.settings-readiness, .meta-summary { display: flex; flex-direction: column; gap: 8px; font-size: 12.5px; }
.settings-readiness > strong, .meta-summary > strong { font-size: 13px; }
.settings-inline-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }

.readiness-list { display: flex; flex-direction: column; gap: 7px; }
.readiness-row {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: 2px 10px;
  align-items: center;
  background: var(--panel-2);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 8px 11px;
}
.readiness-row > span { font-weight: 600; min-width: 0; overflow-wrap: anywhere; }
.readiness-row > small { grid-column: 1 / -1; color: var(--faint); }
.readiness-row > button.secondary {
  padding: 4px 10px;
  font-size: 12px;
}

.readiness-state {
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 0.4px;
  text-transform: uppercase;
  padding: 2px 9px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.06);
  color: var(--muted);
}
.readiness-state.ready { background: rgba(70, 196, 120, 0.16); color: var(--win); }
.readiness-state.warn { background: rgba(227, 184, 95, 0.16); color: var(--gold); }
.readiness-state.missing { background: rgba(255, 111, 125, 0.16); color: var(--loss); }
.readiness-state.unknown { background: rgba(255, 255, 255, 0.06); color: var(--muted); }

.meta-text { min-height: 90px; }

/* ---------- Responsive ---------- */
@media (max-width: 1100px) {
  .settings-grid { grid-template-columns: 1fr; }
  .removal-filters {
    flex-wrap: wrap;
  }
}

@media (max-width: 920px) {
  .app-shell { grid-template-columns: 1fr; }
  .sidebar {
    position: static;
    height: auto;
    flex-direction: column;
    border-right: 0;
    border-bottom: 1px solid var(--line);
  }
  .workflow-nav { flex-direction: row; flex-wrap: wrap; }
  .workflow-step { width: auto; }
  .step-label { display: none; }
  .stage { padding: 20px 16px 50px; }
  .dashboard-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .removal-head { flex-direction: column; }
  .removal-threat-row {
    grid-template-columns: minmax(140px, 1.1fr) minmax(130px, 2fr) minmax(52px, auto);
  }
  .removal-timing-strip { grid-template-columns: repeat(5, minmax(0, 1fr)); }
  .hero { flex-direction: column; align-items: flex-start; }
  .topbar { align-items: stretch; flex-direction: column; }
  .snapshot-control { width: 100%; }
  .snapshot-control select { flex: 1; min-width: 0; }
}

@media (max-width: 560px) {
  .removal-threat-row { grid-template-columns: minmax(0, 1fr); }
  .threat-value { justify-self: start; }
}

@media (max-width: 560px) {
  .dashboard-metrics { grid-template-columns: 1fr; }
  .removal-filters,
  .detail-stat-grid { grid-template-columns: 1fr; }
  .segmented-control button,
  .chip-row button { flex: 1 1 auto; }
  .removal-timing-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .removal-drawer {
    width: 100vw;
    border-left: 0;
  }
}

/* ---------- V2 refinements ---------- */
[hidden] { display: none !important; }
.is-hidden { display: none !important; }

/* Sidebar: kill horizontal scroll, bound the list heights so it is not an endless column */
.sidebar { overflow-x: hidden; }
.saved-row, .saved-load, .game-row, .dashboard-review, .archive-row { min-width: 0; }
.game-list, .saved-list { max-height: 280px; overflow-y: auto; overflow-x: hidden; padding-right: 3px; }
.game-row-main span, .saved-load small, .dashboard-review small,
.archive-row small, .archive-row span, .archive-row strong {
  overflow-wrap: anywhere;
  word-break: break-word;
  white-space: normal;
}

/* Dashboard: breathing room before recent reviews */
.dashboard-recent { margin-top: 24px; }

/* Settings: single readable column avoids the grid row-gap whitespace */
.settings-grid { grid-template-columns: minmax(0, 760px); }

/* ---------- V3: download-first flow ---------- */

/* Review: game picker column + main content */
.review-layout {
  display: grid;
  grid-template-columns: 250px minmax(0, 1fr);
  gap: 18px;
  align-items: start;
}
.game-picker {
  position: sticky;
  top: 18px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  padding: 14px;
}
.game-picker .game-list { max-height: 70vh; }
.review-main { display: flex; flex-direction: column; gap: 18px; min-width: 0; }

.topbar-actions { display: flex; align-items: center; justify-content: flex-end; gap: 14px; }
.board-state-head { align-items: center; }
.topbar-download { white-space: nowrap; }

/* Download screen: keep the Export button compact and top-aligned so the
   "Coach packet" title lines up with the other tile headers (.pane-head is
   top-aligned globally). */
.download-card .primary { align-self: flex-start; font-size: 13px; padding: 7px 16px; }
.download-replay-link {
  margin-top: 12px;
  padding: 12px;
  border: 1px solid rgba(70, 196, 120, 0.35);
  border-radius: var(--radius);
  background: rgba(70, 196, 120, 0.08);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
}
.download-replay-link.empty {
  border-color: var(--line);
  background: transparent;
  color: var(--muted);
}
.download-replay-link strong { display: block; }
.download-replay-link span { color: var(--muted); font-size: 12px; }
.replay-link-list { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; }
.replay-link-list a {
  color: var(--accent);
  font-weight: 800;
  text-decoration: none;
}
.replay-link-list a:hover { text-decoration: underline; }
.attach-badge {
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 0.4px;
  text-transform: uppercase;
  padding: 3px 10px;
  border-radius: 999px;
  background: rgba(70, 196, 120, 0.16);
  color: var(--win);
}
.untapped-card .artifact { border-color: rgba(70, 196, 120, 0.35); }
.external-evidence:empty { display: none; }
.download-card .privacy-preview {
  margin-top: 8px;
  padding-top: 12px;
  border-top: 1px solid var(--line);
}
.download-card .privacy-preview:empty { display: none; }

/* Import: inline status + optional path */
.import-status-line { font-size: 12.5px; }
.inline-path { margin-top: 4px; }
.inline-path span { color: var(--faint); }

@media (max-width: 920px) {
  .review-layout { grid-template-columns: 1fr; }
  .game-picker { position: static; }
  .game-picker .game-list { max-height: 320px; }
}

/* ---------- V3.1: dashboard import + reviews grid, download breakdown ---------- */

/* Hero holds the import form on the right */
.hero-import { display: flex; flex-direction: column; gap: 10px; align-items: flex-end; }
.hero-import .hero-cta { white-space: nowrap; }
.hero-import .advanced { width: 100%; min-width: 280px; }
.import-progress[hidden] { display: none; }
.import-progress {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 7px;
  padding: 10px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: rgba(17, 23, 42, 0.78);
  box-shadow: var(--shadow-sm);
}
.import-progress-head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  align-items: center;
  font-size: 12.5px;
}
.import-progress-head strong { color: var(--text); }
.import-progress-head span { color: var(--muted); font-variant-numeric: tabular-nums; }
.progress-track {
  height: 8px;
  overflow: hidden;
  border-radius: 999px;
  background: var(--panel-3);
  border: 1px solid var(--line-2);
}
.progress-fill {
  width: 0%;
  height: 100%;
  border-radius: inherit;
  background: linear-gradient(90deg, var(--accent), var(--win));
  transition: width 220ms ease;
}
.import-progress small {
  color: var(--muted);
  line-height: 1.35;
  overflow-wrap: anywhere;
}
.import-progress.error {
  border-color: rgba(255, 111, 125, 0.65);
}
.import-progress.error .progress-fill {
  background: var(--danger);
}

/* Dashboard: hide the import-status row until it has content so the hero/search/list gaps stay even */
#import-meta:empty { display: none; }
#import-meta[hidden] { display: none; }

/* Dashboard: search tile stacked above the saved-reviews list, both full width.
   gap matches the hero->reviews gap (.dashboard-detail gap) so all tile gaps are equal. */
.dashboard-reviews {
  display: flex;
  flex-direction: column;
  gap: 20px;
  flex: 1;
  min-height: 0;
}
.reviews-list-card { display: flex; flex-direction: column; flex: 1; min-height: 0; }
.reviews-list-card .saved-list {
  flex: 1;
  min-height: 200px;
  max-height: calc(100vh - 360px);
  overflow-y: auto;
}
/* Saved-reviews list scrolls without a visible scrollbar */
.saved-list { scrollbar-width: none; -ms-overflow-style: none; padding-right: 0; }
.saved-list::-webkit-scrollbar { width: 0; height: 0; }

.packet-breakdown { display: flex; flex-direction: column; gap: 0; margin: 8px 0 4px; }
.packet-breakdown > div {
  display: grid;
  grid-template-columns: 130px 1fr;
  gap: 10px;
  padding: 7px 0;
  border-bottom: 1px solid var(--line);
  align-items: baseline;
}
.packet-breakdown > div:last-child { border-bottom: 0; }
.packet-breakdown dt { color: var(--faint); font-size: 12px; font-weight: 700; }
.packet-breakdown dd { margin: 0; font-size: 13px; overflow-wrap: anywhere; }

@media (max-width: 920px) {
  .hero-import { align-items: stretch; }
}

/* ---------- V3.2: pick-vs-view review, richer status, horizontal breakdown ---------- */

/* Review: full-width picker until a game is chosen, then full-width board */
.review-layout { grid-template-columns: 1fr; }
body[data-game-selected] .game-picker { display: none; }
body:not([data-game-selected]) .review-main { display: none; }
body:not([data-game-selected]) .topbar-clear { display: none; }
.game-picker { position: static; }
body:not([data-game-selected]) .game-picker .game-list {
  max-height: none;
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 10px;
}

.topbar-clear { white-space: nowrap; }

/* Download: packet-contents breakdown laid out horizontally as chips */
.packet-breakdown {
  display: flex;
  flex-direction: row;
  flex-wrap: wrap;
  gap: 10px;
  margin: 8px 0 4px;
}
.packet-breakdown > div {
  flex: 1 1 180px;
  display: flex;
  flex-direction: column;
  gap: 3px;
  background: var(--panel-2);
  border: 1px solid var(--line);
  border-radius: 9px;
  padding: 10px 12px;
}
.packet-breakdown dt { color: var(--faint); font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.4px; }
.packet-breakdown dd { margin: 0; font-size: 13px; overflow-wrap: anywhere; }
"""

# Keep the pre-redesign interface independently runnable. The classic document points at
# frozen copies of the original assets, while the default document receives the modern
# presentation layer below. This makes rollback a URL change instead of a source recovery.
LEGACY_INDEX_HTML_SOURCE = INDEX_HTML
LEGACY_INDEX_HTML = (
    LEGACY_INDEX_HTML_SOURCE.replace(
        'href="/styles.css"',
        'href="/legacy/styles.css"',
    )
    .replace(
        'src="/app.js"',
        'src="/legacy/app.js"',
    )
    .replace(
        """        <div class="screen-head">
          <h2>Settings</h2>
        </div>""",
        """        <div class="screen-head classic-settings-head">
          <h2>Settings</h2>
          <a class="classic-modern-link" href="/" title="Open the modern interface">Open modern interface</a>
        </div>""",
    )
)
LEGACY_APP_JS = APP_JS
LEGACY_STYLES_CSS_SOURCE = STYLES_CSS
LEGACY_STYLES_CSS = LEGACY_STYLES_CSS_SOURCE + r"""

/* The saved UI stays visually unchanged except for this explicit route back to the modern UI. */
.classic-settings-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.classic-modern-link {
  display: inline-flex;
  align-items: center;
  min-height: 38px;
  padding: 8px 13px;
  border: 1px solid var(--line-2);
  border-radius: var(--radius-sm);
  color: var(--text);
  background: var(--panel-2);
  text-decoration: none;
  font-size: 12px;
  font-weight: 700;
}
.classic-modern-link:hover { border-color: var(--brand); background: var(--panel-3); }
@media (max-width: 560px) {
  .classic-settings-head { align-items: flex-start; flex-direction: column; }
}
"""

INDEX_HTML = (
    INDEX_HTML.replace(
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '  <meta name="theme-color" content="#0a0b0f">',
    )
    .replace(
        """      <div class="brand">
        <div class="brand-text">
          <h1>Replay Coach</h1>
        </div>
      </div>""",
        """      <div class="brand">
        <div class="brand-mark" aria-hidden="true">
          <svg class="arena-glyph" viewBox="0 0 32 32" role="img" shape-rendering="geometricPrecision">
            <defs>
              <linearGradient id="arena-flame" x1="9" y1="2" x2="23" y2="30" gradientUnits="userSpaceOnUse">
                <stop stop-color="#ffd077"/><stop offset="0.32" stop-color="#ff8a45"/><stop offset="0.68" stop-color="#e44a3f"/><stop offset="1" stop-color="#8f263f"/>
              </linearGradient>
            </defs>
            <!-- Exact Planeswalker glyph geometry from Mana 1.18.0 (MIT). -->
            <path class="arena-planeswalker" d="M15.996 0c.041.076.047.163.063.246.066.441.091.886.125 1.33.076 1.183.137 2.367.211 3.55.125 1.934.268 3.87.548 5.79.137.906.3 1.812.577 2.686.367.027.734.054 1.1.094.181-.535.27-1.095.363-1.651.083-.519.153-1.041.217-1.563.249-2.039.423-4.086.611-6.131.043-.421.071-.845.14-1.263.035.09.043.188.058.283.041.286.071.574.102.861.197 1.912.37 3.827.616 5.734.113.875.238 1.749.405 2.616.112.566.232 1.134.434 1.677.34.104.678.218 1.005.358.103-.235.18-.48.252-.726.183-.638.31-1.291.42-1.944.239-1.41.379-2.834.566-4.252.049-.323.082-.652.184-.964.05.134.065.277.088.417.09.64.152 1.284.216 1.927.065.699.135 1.397.187 2.096.002-.008.006-.024.008-.032-.001.098.009.196.019.294.143 1.685.281 3.371.406 5.058-.959.363-1.866.861-2.695 1.463-1.11.806-2.075 1.803-2.876 2.916-.835 1.16-1.495 2.443-1.969 3.791-.596 1.696-.933 3.474-1.114 5.26-.059.548-.095 1.099-.151 1.647-.02.146-.024.301-.094.434h-.035c-.065-.099-.069-.22-.087-.333-.043-.364-.067-.73-.1-1.094-.084-.983-.204-1.965-.388-2.935-.302-1.587-.757-3.154-1.468-4.608-.813-1.668-1.933-3.197-3.336-4.417-1.04-.905-2.235-1.635-3.525-2.124.178-2.348.366-4.695.585-7.04.074-.762.145-1.524.249-2.282.022-.138.039-.278.08-.412l.022.004c.085.274.118.561.161.844.149 1.096.261 2.197.417 3.293.125.878.265 1.755.48 2.616.096.374.201.749.354 1.105.327-.141.666-.253 1.006-.359.127-.338.218-.688.3-1.039.124-.545.222-1.095.31-1.647.356-2.277.564-4.574.796-6.867.042-.412.083-.825.137-1.236.02-.13.031-.263.073-.389.046.287.071.577.1.866.183 1.947.345 3.896.567 5.839.107.923.221 1.847.385 2.762.074.386.147.775.279 1.147.366-.033.732-.066 1.099-.091.274-.862.435-1.755.572-2.648.149-1 .256-2.005.345-3.012.152-1.717.248-3.437.346-5.157.048-.762.084-1.525.165-2.284.021-.169.039-.34.089-.503z"/>
          </svg>
        </div>
        <div class="brand-text">
          <span class="brand-kicker">Arena intelligence</span>
          <h1>Replay Coach</h1>
        </div>
      </div>""",
    )
    .replace(
        """          <div class="hero-text">
            <h2>Coach my ranked BO1 Standard games</h2>
            <p>Import your MTG Arena logs, review a game turn by turn, then download a packet to feed to a chatbot. Logs are archived automatically.</p>
          </div>""",
        """          <div class="hero-text">
            <h2>Coach my ranked BO1 Standard games</h2>
            <p>Import your MTG Arena logs, review a game turn by turn, then download a packet to feed to a chatbot. Logs are archived automatically.</p>
          </div>""",
    )
    .replace(
        """        <div class="screen-head">
          <h2>Settings</h2>
        </div>""",
        """        <div class="screen-head settings-head">
          <h2>Settings</h2>
          <a class="classic-ui-link" href="/classic" title="Open the preserved interface">Open classic interface</a>
        </div>""",
    )
    .replace(
        """          <div>
            <h2>Removal Radar</h2>
            <p>Top opponent interaction to expect in ranked BO1 Standard.</p>""",
        """          <div>
            <h2>Removal Radar</h2>
            <p>Top opponent interaction to expect in ranked BO1 Standard.</p>""",
    )
    .replace(
        '<body data-workflow-view="dashboard">',
        '<body data-workflow-view="dashboard">\n'
        '  <a class="skip-link" href="#main-stage">Skip to workspace</a>',
    )
    .replace('<aside class="sidebar">', '<header class="sidebar">')
    .replace('    </aside>\n\n    <section class="stage">', '    </header>\n\n    <section class="stage">')
    .replace('<section class="stage">', '<section id="main-stage" class="stage">')
    .replace('id="setup-status" class="setup-status"', 'id="setup-status" class="setup-status" aria-live="polite"')
    .replace('id="import-meta" class="meta"', 'id="import-meta" class="meta" aria-live="polite"')
    .replace(
        'id="saved-search" class="saved-search" type="text"',
        'id="saved-search" class="saved-search" type="text" aria-label="Search saved reviews"',
    )
    .replace('id="removal-status" class="meta"', 'id="removal-status" class="meta" aria-live="polite"')
    .replace('<th>', '<th scope="col">')
)

APP_JS += r"""

// Modern-shell accessibility behavior. The preserved classic script remains byte-for-byte
// unchanged; these enhancements are served only by the default interface.
function syncModernNavigationState() {
  for (const button of document.querySelectorAll(".workflow-step")) {
    if (button.classList.contains("active")) {
      button.setAttribute("aria-current", "page");
    } else {
      button.removeAttribute("aria-current");
    }
  }
}

function syncModernToggleState() {
  for (const button of document.querySelectorAll("[data-removal-mode], [data-removal-group]")) {
    button.setAttribute("aria-pressed", button.classList.contains("active") ? "true" : "false");
  }
}

for (const button of document.querySelectorAll(".workflow-step")) {
  button.addEventListener("click", syncModernNavigationState);
}
for (const control of document.querySelectorAll("#removal-mode-buttons, #removal-category-buttons")) {
  control.setAttribute("role", "group");
  control.addEventListener("click", () => queueMicrotask(syncModernToggleState));
}

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !document.getElementById("removal-detail-overlay")?.hidden) {
    document.getElementById("removal-drawer-close")?.click();
  }
  const row = event.target.closest?.(".removal-row");
  if (row && (event.key === "Enter" || event.key === " ")) {
    event.preventDefault();
    row.click();
  }
});

const modernRemovalObserver = new MutationObserver(() => {
  for (const row of document.querySelectorAll(".removal-row")) {
    row.tabIndex = 0;
    row.setAttribute("role", "button");
    const cardName = row.querySelector("strong")?.textContent?.trim();
    if (cardName) row.setAttribute("aria-label", `Inspect removal details for ${cardName}`);
  }
  syncModernToggleState();
});
modernRemovalObserver.observe(document.getElementById("removal-card-table"), {childList: true, subtree: true});

syncModernNavigationState();
syncModernToggleState();
"""

STYLES_CSS += r"""

/* ---------- Modern command-center interface (2026-07-11) ---------- */
:root {
  --bg: #090a0e;
  --sidebar: rgba(11, 13, 18, 0.9);
  --panel: rgba(19, 21, 29, 0.86);
  --panel-2: rgba(28, 31, 42, 0.82);
  --panel-3: rgba(39, 43, 58, 0.9);
  --line: rgba(255, 255, 255, 0.075);
  --line-2: rgba(255, 255, 255, 0.13);
  --text: #f4f3f7;
  --muted: #aaa8b5;
  --faint: #8d93a0;
  --brand: #9b7cff;
  --brand-2: #c2b3ff;
  --brand-soft: rgba(155, 124, 255, 0.13);
  --accent: #64dfb2;
  --gold: #f2bb65;
  --win: #66d49d;
  --loss: #ff7b8c;
  --danger: #ff7b8c;
  --radius: 20px;
  --radius-sm: 12px;
  --shadow: 0 24px 80px rgba(0, 0, 0, 0.34);
  --shadow-sm: 0 12px 35px rgba(0, 0, 0, 0.22);
  --font: "Segoe UI Variable Text", "Aptos", "Inter", "Segoe UI", system-ui, sans-serif;
}

html { background: #090a0e; }

body {
  min-width: 320px;
  background:
    radial-gradient(900px 560px at 8% -12%, rgba(101, 78, 198, 0.16), transparent 65%),
    radial-gradient(700px 500px at 92% 8%, rgba(33, 138, 108, 0.10), transparent 62%),
    linear-gradient(180deg, #0b0c11 0%, #08090d 100%);
  font-size: 14px;
  letter-spacing: -0.006em;
}

body::before {
  content: "";
  position: fixed;
  inset: 0;
  z-index: -1;
  pointer-events: none;
  opacity: 0.24;
  background-image:
    linear-gradient(rgba(255, 255, 255, 0.018) 1px, transparent 1px),
    linear-gradient(90deg, rgba(255, 255, 255, 0.018) 1px, transparent 1px);
  background-size: 48px 48px;
  mask-image: linear-gradient(to bottom, black, transparent 78%);
}

::selection { color: white; background: rgba(155, 124, 255, 0.5); }

.skip-link {
  position: fixed;
  z-index: 1000;
  left: 18px;
  top: 10px;
  padding: 9px 13px;
  border-radius: 10px;
  color: #130e20;
  background: #c2b3ff;
  font-weight: 800;
  text-decoration: none;
  transform: translateY(-160%);
  transition: transform 140ms ease;
}
.skip-link:focus { transform: translateY(0); }

:where(button, a, input, select, textarea, [tabindex]):focus-visible {
  outline: 2px solid #b8a5ff;
  outline-offset: 3px;
}

::-webkit-scrollbar { width: 9px; height: 9px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb {
  background: rgba(255, 255, 255, 0.14);
  border: 2px solid transparent;
  background-clip: padding-box;
}
::-webkit-scrollbar-thumb:hover { background: rgba(255, 255, 255, 0.23); background-clip: padding-box; }

.app-shell {
  display: block;
  min-height: 100vh;
}

.sidebar {
  position: sticky;
  top: 0;
  z-index: 50;
  width: 100%;
  height: auto;
  overflow: visible;
  padding: 12px clamp(18px, 2.3vw, 38px);
  display: grid;
  grid-template-columns: auto auto minmax(330px, 1fr);
  align-items: center;
  gap: clamp(18px, 2.2vw, 38px);
  background: rgba(10, 11, 16, 0.82);
  border: 0;
  border-bottom: 1px solid var(--line);
  box-shadow: 0 12px 36px rgba(0, 0, 0, 0.18);
  backdrop-filter: blur(22px) saturate(145%);
}

.brand { min-width: 204px; gap: 11px; }

.brand-mark {
  width: 40px;
  height: 40px;
  border-radius: 13px;
  display: grid;
  place-items: center;
  color: white;
  background:
    radial-gradient(circle at 58% 38%, rgba(168, 60, 61, 0.22), transparent 52%),
    linear-gradient(145deg, #272830, #121319 60%, #090a0e);
  border: 1px solid rgba(255, 255, 255, 0.16);
  box-shadow: 0 9px 28px rgba(6, 6, 10, 0.48), inset 0 1px rgba(255, 255, 255, 0.18);
}

.brand-mark svg { display: block; width: 32px; height: 32px; overflow: visible; }
.arena-glyph .arena-planeswalker {
  fill: url(#arena-flame);
  shape-rendering: geometricPrecision;
}
.brand-text { display: flex; flex-direction: column; gap: 1px; }
.brand-kicker {
  color: var(--faint);
  font-size: 9px;
  font-weight: 800;
  letter-spacing: 0.16em;
  line-height: 1;
  text-transform: uppercase;
}
.brand h1 { font-size: 17px; letter-spacing: -0.025em; }

.workflow-nav {
  display: flex;
  flex-direction: row;
  align-items: center;
  gap: 4px;
  padding: 4px;
  border: 1px solid var(--line);
  border-radius: 15px;
  background: rgba(255, 255, 255, 0.025);
}

.workflow-step {
  position: relative;
  width: auto;
  min-height: 39px;
  gap: 8px;
  padding: 7px 10px;
  border-radius: 11px;
  color: #92909d;
  white-space: nowrap;
}
.workflow-step:hover { background: rgba(255, 255, 255, 0.055); }
.workflow-step.active {
  color: white;
  border-color: rgba(255, 255, 255, 0.10);
  background: linear-gradient(180deg, rgba(155, 124, 255, 0.20), rgba(155, 124, 255, 0.10));
  box-shadow: inset 0 1px rgba(255, 255, 255, 0.08), 0 8px 22px rgba(0, 0, 0, 0.13);
}
.step-index {
  width: 19px;
  height: 19px;
  border-radius: 7px;
  font-size: 10px;
  background: rgba(255, 255, 255, 0.05);
}
.workflow-step.active .step-index {
  color: #171221;
  background: #b8a5ff;
  box-shadow: 0 3px 12px rgba(155, 124, 255, 0.32);
}
.step-label { font-size: 12px; font-weight: 680; }

.sidebar-health {
  min-width: 0;
  padding: 0;
  border: 0;
  display: block;
}
.sidebar-health > .pane-title { display: none; }
.setup-status {
  display: flex;
  flex-direction: row;
  justify-content: flex-end;
  align-items: center;
  gap: 5px;
  min-width: 0;
  cursor: default;
  user-select: none;
  -webkit-user-select: none;
}
.status-row {
  min-width: 0;
  gap: 5px;
  padding: 5px 7px;
  border: 1px solid transparent;
  border-radius: 9px;
  background: rgba(255, 255, 255, 0.025);
  font-size: 10.5px;
  line-height: 1.2;
  white-space: nowrap;
  cursor: default;
}
.status-dot { width: 5px; height: 5px; top: 0; box-shadow: 0 0 9px currentColor; }
.status-line { overflow: hidden; text-overflow: ellipsis; }
.status-label { color: #c8c5d0; font-weight: 700; }

.stage {
  width: min(100%, 1660px);
  margin: 0 auto;
  padding: clamp(24px, 3vw, 48px) clamp(18px, 3.3vw, 54px) 72px;
  gap: 22px;
}

.screen { gap: 20px; animation: modern-enter 240ms cubic-bezier(.2,.8,.2,1); }
@keyframes modern-enter {
  from { opacity: 0; transform: translateY(7px) scale(0.997); }
  to { opacity: 1; transform: none; }
}

.pane-title,
.section-eyebrow {
  color: #858290;
  font-size: 10px;
  font-weight: 800;
  letter-spacing: 0.15em;
  text-transform: uppercase;
}
.section-eyebrow { margin-bottom: 6px; color: var(--accent); }
.screen-head h2, .removal-head h2 { font-size: clamp(25px, 2.4vw, 35px); letter-spacing: -0.04em; }

.card,
.panel,
.topbar {
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--radius);
  background:
    linear-gradient(145deg, rgba(255, 255, 255, 0.035), transparent 42%),
    rgba(18, 20, 27, 0.80);
  box-shadow: var(--shadow-sm);
}
.card, .panel { padding: clamp(17px, 1.8vw, 25px); }
.card:hover, .panel:hover { border-color: rgba(255, 255, 255, 0.105); }

.hero {
  position: relative;
  isolation: isolate;
  min-height: 225px;
  padding: clamp(27px, 3.25vw, 46px);
  border: 1px solid rgba(178, 157, 255, 0.20);
  border-radius: 30px;
  overflow: hidden;
  background:
    radial-gradient(520px 320px at 88% 24%, rgba(107, 76, 219, 0.38), transparent 68%),
    radial-gradient(430px 280px at 72% 122%, rgba(31, 155, 115, 0.14), transparent 72%),
    linear-gradient(135deg, rgba(36, 31, 55, 0.96), rgba(16, 18, 25, 0.96) 61%);
  box-shadow: 0 32px 90px rgba(0, 0, 0, 0.42), inset 0 1px rgba(255, 255, 255, 0.08);
}
.hero::before {
  content: "";
  position: absolute;
  z-index: -1;
  width: 305px;
  height: 305px;
  right: -34px;
  top: -88px;
  border: 1px solid rgba(255, 255, 255, 0.11);
  border-radius: 50%;
  box-shadow: 0 0 0 44px rgba(255, 255, 255, 0.025), 0 0 0 88px rgba(255, 255, 255, 0.018);
}
.hero::after {
  content: "";
  position: absolute;
  inset: 0;
  z-index: -2;
  opacity: 0.23;
  background-image: linear-gradient(120deg, transparent 0 58%, rgba(255,255,255,.05) 58% 58.15%, transparent 58.15%);
  background-size: 27px 27px;
}
.hero-text { max-width: 780px; }
.hero-text h2 {
  max-width: 720px;
  font-size: clamp(31px, 4.2vw, 58px);
  font-weight: 720;
  letter-spacing: -0.055em;
  line-height: 1.01;
}
.hero-text p { max-width: 660px; margin-top: 15px; color: #aaa6b5; font-size: clamp(13px, 1.15vw, 15px); }
.hero-import { position: relative; z-index: 2; }
.hero-cta {
  min-width: 190px;
  padding: 15px 23px;
  border-radius: 14px;
  font-size: 13px;
  background: linear-gradient(135deg, #b29cff, #8063ec);
  color: #130e20;
  box-shadow: 0 17px 40px rgba(104, 76, 211, 0.35), inset 0 1px rgba(255,255,255,.42);
}

.primary {
  border-radius: 12px;
  color: #130e20;
  background: linear-gradient(135deg, #b29cff, #8063ec);
  box-shadow: 0 10px 28px rgba(106, 79, 211, 0.28), inset 0 1px rgba(255,255,255,.35);
}
.primary:hover { filter: brightness(1.08) saturate(1.04); transform: translateY(-1px); }
.secondary {
  border-color: var(--line-2);
  border-radius: 11px;
  color: #d8d5df;
  background: rgba(255, 255, 255, 0.045);
  box-shadow: inset 0 1px rgba(255,255,255,.025);
}
.secondary:hover { color: white; background: rgba(255,255,255,.075); border-color: rgba(178,157,255,.42); }

input[type="text"], input[type="password"], select, textarea {
  min-height: 44px;
  border-color: var(--line);
  border-radius: 12px;
  background: rgba(5, 6, 10, 0.48);
  box-shadow: inset 0 1px 0 rgba(255,255,255,.02);
}
input:focus, select:focus, textarea:focus {
  border-color: rgba(155, 124, 255, 0.65);
  box-shadow: 0 0 0 4px rgba(155, 124, 255, 0.10);
}

.reviews-search-card { padding: 12px; border-radius: 16px; }
.saved-search { margin: 0; padding-left: 16px; }
.reviews-list-card { padding: clamp(16px, 1.8vw, 24px); }
.reviews-list-card .pane-title { margin-bottom: 3px; }
.saved-list { gap: 8px; }
.saved-row { gap: 8px; }
.saved-load,
.game-row,
.dashboard-review,
.archive-row {
  position: relative;
  border-color: var(--line);
  border-radius: 14px;
  background: rgba(255, 255, 255, 0.025);
  padding: 14px 15px;
}
.saved-load::before, .game-row::before {
  content: "";
  position: absolute;
  left: 0;
  top: 12px;
  bottom: 12px;
  width: 2px;
  border-radius: 99px;
  background: transparent;
}
.saved-load:hover, .game-row:hover, .dashboard-review:hover, .archive-row:hover {
  border-color: rgba(155, 124, 255, 0.35);
  background: rgba(155, 124, 255, 0.065);
  transform: translateY(-1px);
}
.saved-load:hover::before, .game-row:hover::before { background: var(--brand); }
.saved-delete {
  padding: 0 14px;
  border-radius: 14px;
  border-color: var(--line);
  background: rgba(255, 255, 255, 0.025);
}
.game-chip, .review-chip {
  padding: 3px 8px;
  border-color: var(--line);
  border-radius: 999px;
  background: rgba(255,255,255,.035);
}

.topbar {
  padding: 19px 23px;
  border-radius: 18px;
  background:
    linear-gradient(90deg, rgba(155, 124, 255, 0.095), transparent 42%),
    rgba(18,20,27,.8);
}
.topbar h2 { font-size: 21px; letter-spacing: -0.025em; }

.review-layout { gap: 20px; }
body:not([data-game-selected]) .game-picker {
  padding: clamp(20px, 2vw, 27px);
  border-color: var(--line);
  background:
    linear-gradient(145deg, rgba(255, 255, 255, 0.028), transparent 44%),
    rgba(18, 20, 27, 0.80);
  box-shadow: var(--shadow-sm);
}
body:not([data-game-selected]) .game-picker .pane-title { margin-bottom: 13px; }
body:not([data-game-selected]) .game-picker .game-list { grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 12px; }
.panel .pane-title { color: #aaa6b4; }
.snapshot-control select { background-color: rgba(7,8,12,.65); }

.stat-line span,
.card-pill,
.log-stat-row,
.privacy-section-row,
.hint-grid div,
.artifact,
.meta-decklist,
.readiness-row,
.packet-breakdown > div,
.detail-stat {
  border-color: var(--line);
  background: rgba(255, 255, 255, 0.03);
}
.card-pill { padding: 7px 11px; border-radius: 10px; }
.timeline { gap: 6px; }
.timeline-event {
  border-color: var(--line);
  border-left-width: 2px;
  border-radius: 11px;
  background: rgba(255, 255, 255, 0.025);
  padding: 11px 13px;
}
.timeline-event:hover, .timeline-event:focus-visible { border-color: rgba(155,124,255,.40); background: rgba(155,124,255,.055); }
.timeline-event.selected { background: rgba(155, 124, 255, 0.105); }

@media (min-width: 1180px) {
  body[data-game-selected][data-workflow-view="review"] .review-main {
    display: grid;
    grid-template-columns: minmax(0, .86fr) minmax(0, 1.14fr);
    align-items: start;
    gap: 20px;
  }
  body[data-game-selected][data-workflow-view="review"] .review-main > .panel:nth-child(1) {
    grid-column: 1;
    grid-row: 1;
  }
  body[data-game-selected][data-workflow-view="review"] .review-main > .panel:nth-child(2) {
    position: sticky;
    top: 91px;
    grid-column: 2;
    grid-row: 1 / span 2;
    max-height: calc(100vh - 116px);
    overflow: auto;
  }
  body[data-game-selected][data-workflow-view="review"] .review-main > .panel:nth-child(3) {
    grid-column: 1;
    grid-row: 2;
  }
}

body[data-workflow-view="download"] .screen[data-workflow-panel="download"] {
  display: grid !important;
  grid-template-columns: minmax(0, 1.05fr) minmax(320px, .95fr);
  align-items: start;
}
body[data-workflow-view="download"] .download-card { grid-column: 1 / -1; }
.untapped-card { min-height: 100%; }
.attach-badge { border-radius: 999px; background: rgba(100,223,178,.12); color: var(--accent); }

.removal-head { padding: 0 2px 2px; align-items: center; }
.removal-head p { font-size: 14px; }
.removal-filters-card { background: rgba(20, 22, 29, 0.9); }
.segmented-control, .chip-row { padding: 3px; border: 1px solid var(--line); border-radius: 12px; background: rgba(4,5,8,.28); }
.segmented-control button, .chip-row button, .tiny-button {
  min-height: 34px;
  border: 0;
  border-radius: 9px;
  background: transparent;
}
.segmented-control button.active, .chip-row button.active {
  border: 0;
  color: #171221;
  background: #b8a5ff;
  box-shadow: 0 5px 15px rgba(109,80,219,.25);
}
.threat-track { height: 9px; background: rgba(255,255,255,.055); }
.threat-fill { background: linear-gradient(90deg, #7257dd, #aa91ff 58%, #64dfb2); }
.removal-threat-row { border-radius: 12px; }
.removal-threat-row:hover, .removal-threat-row.selected { border-color: rgba(155,124,255,.32); background: rgba(155,124,255,.06); }
.removal-table th { position: sticky; top: 0; z-index: 1; background: #14161d; }
.removal-table td, .removal-table th { border-color: var(--line); }
.removal-row:hover, .removal-row.selected { background: rgba(155,124,255,.065); }
.turn-risk { border-radius: 11px; background: rgba(255,255,255,.025); }

.settings-head { display: flex; align-items: center; justify-content: space-between; gap: 18px; padding: 0 2px 2px; }
body[data-workflow-view="removal"] .stage,
body[data-workflow-view="settings"] .stage { padding-top: clamp(18px, 2vw, 28px); }
.classic-ui-link {
  display: inline-flex;
  align-items: center;
  min-height: 38px;
  padding: 8px 13px;
  border: 1px solid var(--line);
  border-radius: 11px;
  color: #b6b2c0;
  background: rgba(255,255,255,.03);
  text-decoration: none;
  font-size: 12px;
  font-weight: 700;
}
.classic-ui-link:hover { color: white; border-color: rgba(155,124,255,.38); background: rgba(155,124,255,.07); }
.settings-grid { gap: 20px; }
.settings-grid > .card { min-height: 100%; }

@media (min-width: 1100px) {
  .settings-grid { grid-template-columns: repeat(12, minmax(0, 1fr)); }
  .settings-grid > .card:nth-child(1),
  .settings-grid > .card:nth-child(3) { grid-column: span 5; }
  .settings-grid > .card:nth-child(2),
  .settings-grid > .card:nth-child(4) { grid-column: span 7; }
}

.removal-drawer-overlay { backdrop-filter: blur(9px); background: rgba(0,0,0,.58); }
.removal-drawer { border-left-color: var(--line-2); background: #111319; box-shadow: -30px 0 80px rgba(0,0,0,.45); }

.import-progress {
  border-radius: 15px;
  border-color: var(--line);
  background: rgba(18,20,27,.8);
}
.progress-track { height: 6px; border: 0; background: rgba(255,255,255,.06); }
.progress-fill { background: linear-gradient(90deg, var(--brand), var(--accent)); }

@media (max-width: 1320px) {
  .sidebar {
    grid-template-columns: auto 1fr;
    gap: 10px 24px;
    padding-top: 10px;
    padding-bottom: 10px;
  }
  .workflow-nav { justify-self: end; }
  .sidebar-health { grid-column: 1 / -1; }
  .setup-status { justify-content: flex-start; }
  .status-row { flex: 1 1 0; justify-content: center; }
}

@media (max-width: 920px) {
  .sidebar {
    position: sticky;
    height: auto;
    display: grid;
    grid-template-columns: 1fr auto;
    padding: 10px 16px;
    border-right: 0;
    border-bottom: 1px solid var(--line);
  }
  .brand { min-width: 0; }
  .brand-kicker { display: none; }
  .workflow-nav {
    grid-column: 1 / -1;
    grid-row: 2;
    width: 100%;
    overflow-x: auto;
    justify-content: stretch;
    scrollbar-width: none;
  }
  .workflow-nav::-webkit-scrollbar { display: none; }
  .workflow-step { flex: 1 0 auto; justify-content: center; }
  .step-label { display: inline; }
  .sidebar-health { grid-column: 2; grid-row: 1; }
  .setup-status { max-width: 46vw; overflow-x: auto; justify-content: flex-end; scrollbar-width: none; }
  .status-row { flex: 0 0 auto; }
  .status-line { max-width: 92px; }
  .stage { padding: 22px 15px 55px; }
  .hero { min-height: 0; padding: 25px; border-radius: 23px; }
  .hero-text h2 { font-size: clamp(30px, 7vw, 48px); }
  body[data-workflow-view="download"] .screen[data-workflow-panel="download"] { grid-template-columns: 1fr; }
  body[data-workflow-view="download"] .download-card { grid-column: auto; }
}

@media (max-width: 680px) {
  .sidebar { grid-template-columns: 1fr; }
  .brand { grid-column: 1; grid-row: 1; }
  .sidebar-health { grid-column: 1; grid-row: 2; }
  .workflow-nav { grid-row: 3; }
  .setup-status { max-width: 100%; justify-content: flex-start; }
  .status-row { padding: 4px 6px; }
  .status-line { max-width: 105px; }
  .workflow-step { padding: 7px 9px; }
  .step-label { font-size: 11px; }
  .hero { align-items: flex-start; gap: 28px; }
  .hero-import, .hero-import .primary { width: 100%; }
  .saved-row { flex-direction: column; }
  .saved-delete { min-height: 38px; }
  .settings-head { align-items: flex-start; flex-direction: column; }
  .snapshot-control { width: 100%; align-items: stretch; flex-direction: column; }
  .snapshot-control select { width: 100%; min-width: 0; }
}

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { scroll-behavior: auto !important; animation-duration: 0.01ms !important; transition-duration: 0.01ms !important; }
}
"""
