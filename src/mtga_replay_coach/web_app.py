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
from collections.abc import Generator, Iterator
from contextlib import closing
from socketserver import ThreadingMixIn
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from wsgiref.simple_server import WSGIServer, make_server
from wsgiref.types import StartResponse, WSGIEnvironment

from mtga_replay_coach.ai_coach import AICoachError, analyze_game_with_codex
from mtga_replay_coach.archiver import archive_existing_logs, read_archived_log_text
from mtga_replay_coach.arena_card_art import ArenaCardArt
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
from mtga_replay_coach.live_import import LiveLogImport
from mtga_replay_coach.localization import DEFAULT_LOCALE, review_for_display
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
    PACKAGE_DIR,
    app_relative_path,
    resolve_app_path,
)
from mtga_replay_coach.privacy import privacy_preview_payload
from mtga_replay_coach.reporting import report_export_payload, validation_report_export_payload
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
        raise AppError(f"备份 ZIP 包含不安全的路径：{member}")
    return normalized


def _validated_backup_manifest(zip_path: Path) -> dict[str, Any]:
    try:
        with zipfile.ZipFile(zip_path, mode="r") as archive:
            bad_member = archive.testzip()
            if bad_member:
                raise AppError(f"备份文件 {bad_member} 未通过 CRC 校验。")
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
                raise AppError("缺少备份清单。")
            with archive.open(manifest_infos[-1]) as source:
                manifest = json.loads(source.read().decode("utf-8"))
    except (zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError(f"备份 ZIP 无效：{exc}") from exc
    if not isinstance(manifest, dict):
        raise AppError("备份清单无效。")
    schema = str(manifest.get("schema") or "")
    if schema not in {
        "replaycoach.backup.v1",
        "replaycoach.backup.v2",
        "replaycoach.backup.v3",
        "replaycoach.season_reset_backup.v1",
    }:
        raise AppError(f"不支持的备份格式：{schema or 'missing'}.")
    payload_duplicates = duplicate_names - {
        "backup-manifest.json",
        "season-reset-manifest.json",
    }
    if payload_duplicates or (schema == "replaycoach.backup.v3" and duplicate_names):
        duplicate = sorted(payload_duplicates or duplicate_names)[0]
        raise AppError(f"备份 ZIP 中有重复文件 {duplicate}。")
    if schema == "replaycoach.backup.v3":
        files = manifest.get("files")
        if not isinstance(files, list) or not files:
            raise AppError("v3 备份清单缺少文件哈希。")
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
            raise AppError("v3 备份内容与清单不一致。")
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
            raise AppError("v3 备份清单中有无效的文件条目。")
        member = _safe_backup_member(str(item.get("path") or ""))
        if member.startswith("app-cache/"):
            relative = member[len("app-cache/") :]
            target = staged_cache / relative
        else:
            target = staged_data / member
        if not target.is_file():
            raise AppError(f"备份准备阶段找不到文件：{member}")
        if target.stat().st_size != int(item.get("size_bytes") or -1):
            raise AppError(f"备份文件大小与清单不符：{member}")
        if _sha256_file(target) != str(item.get("sha256") or ""):
            raise AppError(f"备份文件哈希与清单不符：{member}")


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
        self._ai_analysis_lock = threading.Lock()
        self._ai_analysis_stopping = threading.Event()
        self.store = store or ReviewStore()
        self.card_art = ArenaCardArt()
        self.live_import = LiveLogImport(default_log_paths(), self._import_live_matches)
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

    def __call__(self, environ: WSGIEnvironment, start_response: StartResponse) -> Iterator[bytes] | list[bytes]:
        method = environ.get("REQUEST_METHOD", "GET").upper()
        path = environ.get("PATH_INFO", "/")
        ai_analysis = (
            re.fullmatch(r"/api/imports/([^/]+)/games/([^/]+)/ai-analysis", path)
            if method == "POST" else None
        )
        # Analysis uses a read-only evidence copy and can take several minutes.
        if (
            not ai_analysis
            and method in {"POST", "PUT", "PATCH", "DELETE"}
            and not environ.get("replaycoach.mutation_lock_held")
        ):
            environ["replaycoach.mutation_lock_held"] = True
            with self._mutation_lock:
                return self(environ, start_response)
        try:
            if ai_analysis:
                content_type = environ.get("CONTENT_TYPE", "").split(";", 1)[0].lower()
                if content_type != "application/json":
                    raise AppError("AI 分析需要 JSON 请求。", status="415 Unsupported Media Type")
                events = self._analyze_game(*ai_analysis.groups())
                if "application/x-ndjson" in environ.get("HTTP_ACCEPT", ""):
                    start_response("200 OK", [
                        ("Content-Type", "application/x-ndjson; charset=utf-8"),
                        ("Cache-Control", "no-store"),
                    ])
                    return self._ai_analysis_response(events)
                report = None
                for event in events:
                    if event["type"] == "done":
                        report = event["report"]
                if report is None:
                    raise AppError("Codex 没有返回复盘内容，请重试。", status="502 Bad Gateway")
                return _json_response(start_response, {"report": report})
            if method == "GET" and path == "/":
                return _text_response(start_response, DEFAULT_LOCALE.render_html(INDEX_HTML), content_type="text/html")
            if method == "GET" and path in {"/classic", "/classic/", "/legacy", "/legacy/"}:
                return _text_response(start_response, DEFAULT_LOCALE.render_html(LEGACY_INDEX_HTML), content_type="text/html")
            if method == "GET" and path == "/assets/markdown-it.min.js":
                script = (PACKAGE_DIR / "data" / "vendor" / "markdown-it.min.js").read_text(encoding="utf-8")
                return _text_response(start_response, script, content_type="application/javascript")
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
            if method == "GET" and (art := re.fullmatch(r"/api/card-art/([1-9][0-9]{0,9})\.jpg", path)):
                image = self.card_art.image(int(art[1]))
                if image is None:
                    raise AppError("未找到本地卡牌插画。", status="404 Not Found")
                start_response("200 OK", [
                    ("Content-Type", "image/jpeg"),
                    ("Content-Length", str(len(image))),
                    ("Cache-Control", "private, max-age=300"),
                ])
                return [image]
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
            if method == "GET" and path == "/api/live-import":
                return _json_response(start_response, {
                    "status": self.live_import.status,
                    "revision": self.live_import.revision,
                })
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
            raise AppError("请求的路径不存在。", status="404 Not Found")
        except AppError as exc:
            return _json_response(
                start_response,
                {"error": exc.message},
                status=exc.status,
            )
        except Exception as exc:  # pragma: no cover - defensive boundary for the server.
            return _json_response(
                start_response,
                {"error": f"服务器发生意外错误：{exc}"},
                status="500 Internal Server Error",
            )

    def _analyze_game(self, import_id: str, selector: str) -> Generator[dict[str, str], None, None]:
        session = self._get_session(import_id)
        if session is not None:
            index = _parse_game_index(selector, session.games)
            match_id = session.games[index].match_id
        else:
            stored_game = self.store.get_game(import_id, selector)
            if stored_game is None:
                raise AppError("未找到对局。", status="404 Not Found")
            match_id = stored_game.match_id

        report = self.store.get_game_ai_report(match_id)
        if report is not None:
            yield {"type": "done", "report": report}
            return
        if not self._ai_analysis_lock.acquire(blocking=False):
            raise AppError("Codex 正在分析另一局，请稍后再试。", status="409 Conflict")
        try:
            # Another request may have saved this match before we acquired the lock.
            report = self.store.get_game_ai_report(match_id)
            if report is not None:
                yield {"type": "done", "report": report}
                return
            yield {"type": "status", "stage": "preparing"}
            # Use the same complete, unlocalized evidence as Coach Packet export.
            if session is not None:
                detail = game_detail_payload(index, session.games[index], max_pivots=8)
            else:
                detail = stored_game.detail
            catalog = _load_card_catalog(None, use_default=True)
            with closing(analyze_game_with_codex(detail, catalog, self._ai_analysis_stopping)) as events:
                for event in events:
                    if event["type"] != "done":
                        yield event
                        continue
                    with self._mutation_lock:
                        if session is not None and not session.persisted and self._get_session(import_id) is session:
                            self._persist_session_import(import_id, session)
                        saved = self.store.save_game_ai_report(match_id, event["report"])
                    if saved is None:
                        raise AppError("对局已移除，无法保存 AI 复盘。", status="404 Not Found")
                    yield {"type": "done", "report": saved}
        except AICoachError as exc:
            raise AppError(str(exc), status=exc.status) from exc
        finally:
            self._ai_analysis_lock.release()

    def _ai_analysis_response(self, events: Generator[dict[str, str], None, None]) -> Iterator[bytes]:
        try:
            for event in events:
                yield (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        except AppError as exc:
            yield (json.dumps({"type": "error", "message": exc.message}, ensure_ascii=False) + "\n").encode("utf-8")
        except Exception:
            yield '{"type":"error","message":"无法完成 AI 分析，请重试。"}\n'.encode("utf-8")
        finally:
            events.close()

    def stop_ai_analysis(self) -> None:
        self._ai_analysis_stopping.set()

    def _import_live_matches(self, match_ids: set[str]) -> tuple[set[str], bool]:
        with self._mutation_lock:
            response = self._create_import(
                {"include_previous_logs": True, "auto_untapped_replays": False},
                live_match_ids=match_ids,
            )
        changed = response["persisted"] or any(
            row["reprocessing"]["promoted"] for row in response["duplicate_games"]
            if row["reason"] == "already_saved"
        )
        return set(response["completed_match_ids"]), changed

    def _create_import(
        self, payload: dict[str, Any], *, live_match_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        live = live_match_ids is not None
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
                raise AppError("未找到日志归档。", status="404 Not Found")
            archived_content_path = resolve_app_path(str(archive["content_path"]))
            if not _checked_exists(archived_content_path):
                raise AppError(f"未找到归档日志的内容：{archived_content_path}")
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
                session_label="live-import" if live else "import",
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
            if card_db["status"] != "exists" and (not live or card_db["source_modified_time_ns"] is not None):
                try:
                    _build_default_card_db(card_db["source"])
                except AppError as exc:
                    refresh_error = exc.message
                    use_default_card_db = card_db["status"] == "stale"
        try:
            card_catalog = _load_card_catalog(card_db_source, use_default=use_default_card_db)
        except AppError as exc:
            if not live:
                raise
            refresh_error = exc.message
            card_catalog = None
            use_default_card_db = False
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
                raise AppError(f"无法读取归档日志 {archive_id}: {exc}") from exc
        else:
            for archive in archives:
                source_path = str(archive.get("source_path") or "")
                try:
                    parsed_logs.append(
                        parser.parse_text(
                            read_archived_log_text(archive),
                            path=source_path or resolve_app_path(str(archive["content_path"])),
                            match_ids=live_match_ids,
                        )
                    )
                except OSError as exc:
                    raise AppError(
                        f"无法从原始归档读取日志 {source_path}：{exc}"
                    ) from exc
        stages.append(
            _pipeline_stage(
                "parse",
                stage_started,
                parsed_log_count=len(parsed_logs),
                parsed_game_count=sum(len(parsed.games) for parsed in parsed_logs),
            )
        )
        if live:
            for parsed in parsed_logs:
                parsed.games = [game for game in parsed.games if any(event.kind == "result" for event in game.timeline)]
        all_games = _merged_games(parsed_logs)
        games = _filtered_games(
            all_games,
            standard_ranked_only=bool(payload.get("standard_ranked_only", True)),
            losses_only=bool(payload.get("losses_only", False)),
        )
        season_reset = _season_reset_detection(parsed_logs) if persist_import and archive_id is None and not live else None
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
                    "message": "检测到赛季重置。确认后将备份当前数据并开始新赛季。",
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
        if live:
            response["completed_match_ids"] = [game.match_id for game in all_games]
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
            raise AppError("未找到导出记录。", status="404 Not Found")
        export = self.store.get_llm_export(parts[2])
        if export is None:
            raise AppError("未找到导出记录。", status="404 Not Found")
        try:
            resolved = self._checked_export_path(str(export["file_path"]))
            raw = resolved.read_bytes()
        except (OSError, ValueError) as exc:
            raise AppError(f"无法读取导出文件：{exc}", status="404 Not Found") from exc
        return {
            "export": export,
            "filename": export["filename"],
            "content_type": "application/zip" if export["format"] == "zip" else "application/octet-stream",
            "base64": base64.b64encode(raw).decode("ascii"),
        }

    def _export_binary_response(self, path: str, start_response: StartResponse) -> list[bytes]:
        parts = [part for part in path.split("/") if part]
        if len(parts) != 4 or parts[:2] != ["api", "exports"] or parts[3] != "file":
            raise AppError("未找到导出记录。", status="404 Not Found")
        export = self.store.get_llm_export(parts[2])
        if export is None:
            raise AppError("未找到导出记录。", status="404 Not Found")
        try:
            raw = self._checked_export_path(str(export["file_path"])).read_bytes()
        except (OSError, ValueError) as exc:
            raise AppError(f"无法读取导出文件：{exc}", status="404 Not Found") from exc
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
                    "replay-coach.sqlite3 (reviews, games, meta)",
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
            raise AppError("还原备份需要 confirm=true。")
        backup_id = _optional_str(payload.get("backup_id"))
        backups = self._list_season_backups()
        if not backups:
            raise AppError("暂无可还原的备份。", status="404 Not Found")
        selected = None
        if backup_id:
            selected = next((item for item in backups if item.get("id") == backup_id), None)
            if selected is None:
                raise AppError("未找到备份。", status="404 Not Found")
        else:
            selected = backups[0]
        selected_id = str(selected["id"])
        backup_dir = self._season_backup_root() / selected_id
        zip_path = self._backup_zip_path(backup_dir)
        if zip_path is None:
            raise AppError("未找到备份 ZIP 文件。", status="404 Not Found")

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
                        raise AppError(f"备份 ZIP 包含不安全的路径：{member}")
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
                            raise AppError(f"备份 ZIP 包含不安全的缓存路径：{member}") from exc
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
                        raise AppError(f"备份 ZIP 包含不安全的数据路径：{member}") from exc
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as source, target.open("wb") as destination:
                        shutil.copyfileobj(source, destination)
                    restored_data_files += 1

            _validate_staged_backup_hashes(archive_manifest, staged_data, staged_cache)
            staged_database = staged_data / self.store.path.name
            staged_integrity = validate_database(staged_database)
            if not staged_integrity["valid"]:
                raise AppError(f"备份数据库未通过完整性检查：{staged_integrity}")
            # Migrate only the staged copy. The live database is untouched until
            # the migrated copy has passed another complete integrity check.
            ReviewStore(staged_database)
            migrated_integrity = validate_database(
                staged_database,
                expected_schema=SCHEMA_VERSION,
            )
            if not migrated_integrity["valid"]:
                raise AppError(f"迁移后的备份数据库未通过完整性检查：{migrated_integrity}")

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
                raise AppError(f"还原后的数据库未通过最终完整性检查：{live_integrity}")
        except zipfile.BadZipFile as exc:
            raise AppError(f"备份 ZIP 无效：{exc}") from exc
        except (OSError, RuntimeError, AppError) as exc:
            for path in reversed(installed_data + installed_cache):
                _remove_path(path)
            for source, destination in reversed(moved_cache + moved_data):
                if source.exists():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    source.replace(destination)
            if isinstance(exc, AppError):
                raise
            raise AppError(f"无法还原备份：{exc}") from exc
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)
            try:
                stage_parent.rmdir()
            except OSError:
                pass

        with self._session_lock:
            self.sessions.clear()
        return {
            "imported": True,
            "backup_id": selected_id,
            "restored_data_files": restored_data_files,
            "restored_cache_files": restored_cache_files,
            "backup_schema": archive_manifest.get("schema"),
            "database_integrity": live_integrity,
            "pre_restore_backup": pre_restore_backup,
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
                raise AppError("清空所有备份需要 confirm=true。")
            deleted = []
            for item in self._list_season_backups():
                deleted.append(self._delete_season_backup_dir(str(item["id"])))
        else:
            raise AppError("请用 backup_id 指定要删除的备份，或用 clear_all 和 confirm=true 清空所有备份。")
        return {
            "deleted_backups": deleted,
            **self._season_backups_payload(),
        }

    def _delete_season_backup_dir(self, backup_id: str) -> dict[str, Any]:
        if not backup_id or backup_id in {".", ".."} or "/" in backup_id or "\\" in backup_id:
            raise AppError("备份 ID 无效。")
        backup_root = self._season_backup_root().resolve()
        target = (self._season_backup_root() / backup_id).resolve()
        try:
            target.relative_to(backup_root)
        except ValueError as exc:
            raise AppError("备份 ID 无效。") from exc
        if not target.is_dir() or target == backup_root:
            raise AppError("未找到备份。", status="404 Not Found")
        try:
            shutil.rmtree(target)
        except OSError as exc:
            raise AppError(f"无法删除备份：{exc}") from exc
        return {"id": backup_id, "directory": app_relative_path(target)}

    def _manual_season_reset(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not bool(payload.get("confirm")):
            raise AppError("手动重置赛季需要 confirm=true。")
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
            "message": f"已下载标准 BO1 环境快照，包含 {deck_count} 份牌表。",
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
            raise AppError(f"无法创建赛季重置备份目录：{exc}") from exc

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
                    raise AppError(f"备份文件 {bad_member} 未通过校验。")
                for item in manifest_files:
                    digest = hashlib.sha256()
                    size_bytes = 0
                    with archive.open(item["path"]) as source:
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            digest.update(chunk)
                            size_bytes += len(chunk)
                    if size_bytes != item["size_bytes"] or digest.hexdigest() != item["sha256"]:
                        raise AppError(f"备份文件 {item['path']} 未通过哈希校验。")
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
            raise AppError(f"无法创建备份：{exc}") from exc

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
            raise AppError(f"无法归档日志文件：{exc}") from exc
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
            raise AppError(f"无法保存 AI 复盘包：{exc}") from exc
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
            raise AppError(f"无法保存 AI 复盘包：{exc}") from exc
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

        deck_count = int(meta_status.get("deck_count") or 0)
        if not deck_count and isinstance(meta_snapshot, dict):
            deck_count = len(meta_snapshot.get("decklists") or [])

        next_action = self._sidebar_next_action(
            has_logs=bool(existing_logs),
            card_status=card_status,
            meta_status=meta_row_status,
            review_count=len(reviews),
            latest_import_id=str(latest_review["import_id"]) if latest_review else None,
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
                "Arena 日志",
                "ready" if log_count else "missing",
                (
                    f"已找到 {log_count} 个默认日志文件。"
                    if log_count
                    else "未找到默认 Arena 日志。请填写 Player.log 路径，或先启动一次 MTG Arena。"
                ),
            )
        )

        card_db = setup.get("default_card_db") or {}
        card_db_status = card_db.get("status")
        items.append(
            _readiness_item(
                "card_db",
                "卡库",
                {"exists": "ready", "stale": "warn", "invalid": "warn"}.get(card_db_status, "missing"),
                (
                    f"下次导入会从此位置更新卡库：{card_db.get('source')}."
                    if card_db_status == "stale"
                    else f"已找到精简卡库：{card_db.get('path')}."
                    if card_db_status == "exists"
                    else "构建精简卡库后即可显示卡名。"
                ),
            )
        )

        meta_snapshot = meta.get("snapshot")
        meta_ready = bool(meta_snapshot) and not meta_status.get("expired") and not meta_status.get("stale")
        items.append(
            _readiness_item(
                "meta_snapshot",
                "标准 BO1 环境",
                "ready" if meta_ready else "warn",
                (
                    f"{meta_status.get('deck_count') or len(meta_snapshot.get('decklists') or [])} 份牌表，来源：{meta_snapshot.get('source_name') or '环境数据'}。"
                    if meta_ready and isinstance(meta_snapshot, dict)
                    else "刷新 Untapped 环境或粘贴最新的标准 BO1 快照。"
                ),
            )
        )

        items.extend(
            [
                _readiness_item(
                    "raw_archives",
                    "原始日志归档",
                    "ready" if archives.get("archive_count") else "warn",
                    (
                        f"{archives.get('archive_count', 0)} 个归档日志， {archives.get('total_bytes', 0)} 字节。"
                        if archives.get("archive_count")
                        else "暂无原始日志归档。导入日志后会自动归档。"
                    ),
                ),
                _readiness_item(
                    "saved_reviews",
                    "已保存的复盘",
                    "ready" if reviews else "warn",
                    f"{len(reviews)} 条已保存的复盘。" if reviews else "暂无已保存的复盘。",
                ),
                _readiness_item(
                    "coach_packet_exports",
                    "AI 复盘包导出",
                    "ready",
                    f"{exports.get('export_count', 0)} 个已保存的 ZIP 导出文件， {exports.get('total_bytes', 0)} 字节。",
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
                    "当前日志解析",
                    "warn",
                    f"无法扫描当前日志：{exc}",
                )
            )
            return {"error": str(exc)}

        games = _merged_games(parsed_logs)
        review_games = _filtered_games(games, standard_ranked_only=True, losses_only=True)
        items.append(
            _readiness_item(
                "log_scan",
                "当前日志解析",
                "ready" if review_games else "warn",
                (
                    f"解析了 {len(games)} 局，其中 {len(review_games)} 局为标准排位 BO1 败局。"
                    if review_games
                    else f"解析了 {len(games)} 局，默认筛选条件下没有标准排位 BO1 败局。"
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
                    actions.append(
                        {
                            "target": "meta",
                            "status": "refreshed",
                            "message": f"已下载标准 BO1 环境快照，包含 {deck_count} 份牌表。",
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
                        "message": "标准 BO1 环境快照仍为最新。",
                    }
                )
        else:
            actions.append(
                {
                    "target": "meta",
                    "status": "skipped",
                    "message": "本次请求已关闭环境快照刷新。",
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

    def _save_meta(self, payload: dict[str, Any]) -> dict[str, Any]:
        if bool(payload.get("refresh_default")):
            try:
                snapshot = refresh_default_meta_snapshot(
                    self.store,
                    ttl_hours=_bounded_int(payload.get("ttl_hours"), default=24, minimum=1, maximum=24 * 14),
                )
            except KnowledgeError as exc:
                raise AppError(str(exc)) from exc
            return {"snapshot": snapshot, "status": meta_snapshot_status(snapshot)}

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
                        "环境快照文本中没有可识别的牌表。",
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
            return {"snapshot": snapshot, "status": meta_snapshot_status(snapshot)}

        summary = payload.get("summary")
        if not isinstance(summary, dict):
            raise AppError("环境快照摘要必须是 JSON 对象。")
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
        return {"snapshot": snapshot, "status": meta_snapshot_status(snapshot)}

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
            raise AppError("请求的路径不存在。", status="404 Not Found")
        try:
            game_index = int(parts[4])
        except ValueError as exc:
            raise AppError("对局序号必须是整数。") from exc
        versions = self.store.list_game_versions(parts[2], game_index)
        if not versions:
            raise AppError("未找到对局。", status="404 Not Found")
        return {
            "schema": "replaycoach.game-detail-history.v1",
            "import_id": parts[2],
            "game_index": game_index,
            "versions": versions,
        }

    def _reprocess_game(self, payload: dict[str, Any]) -> dict[str, Any]:
        import_id = _optional_str(payload.get("import_id"))
        if not import_id:
            raise AppError("重新解析证据需要 import_id。")
        selector_value = payload.get("game_index")
        if selector_value is None:
            selector_value = payload.get("match_id")
        selector = str(selector_value if selector_value is not None else "").strip()
        if not selector:
            raise AppError("重新解析证据需要 game_index 或 match_id。")
        stored_game = self.store.get_game(import_id, selector)
        if stored_game is None:
            raise AppError("未找到对局。", status="404 Not Found")

        archives = self._archives_for_game(import_id, stored_game.detail)
        if not archives:
            raise AppError(
                "此对局未关联原始日志归档，无法重新解析。",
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
                    f"无法读取原始日志归档 {archive.get('archive_id')}：{exc}"
                ) from exc
        candidates = [
            game
            for game in _merged_games(parsed_logs)
            if str(game.match_id or "") == str(stored_game.match_id or "")
        ]
        if not candidates:
            raise AppError(
                "当前解析器未从关联的原始日志归档找到这局。"
                "已保存的对局证据已保留。",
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
            raise AppError("请求的路径不存在。", status="404 Not Found")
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
            if review_transport:
                detail = review_for_display(detail)
                detail["ai_report"] = self.store.get_game_ai_report(session.games[game_index].match_id)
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
                raise AppError("未找到快照。", status="404 Not Found")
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

        raise AppError("请求的路径不存在。", status="404 Not Found")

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
                raise AppError("未找到导入记录。", status="404 Not Found")
            return stored_import

        if method == "GET" and len(parts) == 4 and parts[3] == "validation-report":
            stored_import = self.store.get_import_payload(import_id)
            if stored_import is None:
                raise AppError("未找到导入记录。", status="404 Not Found")
            return validation_report_export_payload(stored_import)

        if method == "GET" and len(parts) == 5 and parts[3] == "games":
            review_transport = _query_str(environ, "transport", "") == "review-v2"
            if review_transport:
                stored_game = self.store.get_game_review(import_id, parts[4])
            else:
                stored_game = self.store.get_game(import_id, parts[4])
            if stored_game is None:
                raise AppError("未找到对局。", status="404 Not Found")
            artifact_loader = (
                self.store.list_external_replay_artifact_summaries
                if review_transport
                else self.store.list_external_replay_artifacts
            )
            stored_game.detail["external_artifacts"] = artifact_loader(
                import_id, stored_game.game_index
            )
            if review_transport:
                detail = review_for_display(stored_game.detail)
                detail["ai_report"] = self.store.get_game_ai_report(stored_game.match_id)
                return detail
            return stored_game.detail

        if (
            method == "GET"
            and len(parts) == 7
            and parts[3] == "games"
            and parts[5] == "snapshots"
        ):
            snapshot = self.store.get_game_snapshot(import_id, parts[4], parts[6])
            if snapshot is None:
                raise AppError("未找到快照。", status="404 Not Found")
            return {
                "snapshot": snapshot,
                "transport": {"version": 2, "lazy_snapshot": True},
            }

        if method == "GET" and len(parts) == 6 and parts[3] == "games" and parts[5] == "report":
            stored_game = self.store.get_game(import_id, parts[4])
            if stored_game is None:
                raise AppError("未找到对局。", status="404 Not Found")
            return report_export_payload(stored_game.detail)

        if method == "GET" and len(parts) == 6 and parts[3] == "games" and parts[5] == "privacy-preview":
            stored_game = self.store.get_game(import_id, parts[4])
            if stored_game is None:
                raise AppError("未找到对局。", status="404 Not Found")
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
                raise AppError("未找到对局。", status="404 Not Found")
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
                card_catalog=_load_card_catalog(None, use_default=True),
            )

        if method in {"GET", "POST"} and len(parts) == 6 and parts[3] == "games" and parts[5] == "coach-packet-bundle":
            stored_import = self.store.get_import_payload(import_id)
            stored_game = self.store.get_game(import_id, parts[4])
            if stored_import is None or stored_game is None:
                raise AppError("未找到对局。", status="404 Not Found")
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
                raise AppError("未找到对局。", status="404 Not Found")
            return self._attach_untapped_replay(
                import_id=import_id,
                game_index=stored_game.game_index,
                match_id=stored_game.match_id,
                local_game=stored_game.detail.get("game") or {},
                payload=payload,
            )

        raise AppError("未找到导入记录。", status="404 Not Found")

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
            raise AppError("请提供 Untapped 回放链接。")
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
            raise AppError(f"无法解析 Untapped 回放日志：{exc}") from exc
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
            raise AppError("请求的路径不存在。", status="404 Not Found")
        import_id = parts[2]
        translated_parts = ["api", "imports", *parts[2:]]
        return self._read_stored_import_path(import_id, translated_parts, "GET", {}, environ)

    def _delete_review_path(self, path: str) -> dict[str, Any]:
        parts = [part for part in path.split("/") if part]
        if len(parts) != 3 or parts[:2] != ["api", "reviews"]:
            raise AppError("请求的路径不存在。", status="404 Not Found")
        import_id = parts[2]
        deleted = self.store.delete_import(import_id)
        if deleted is None:
            raise AppError("未找到已保存的复盘。", status="404 Not Found")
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
) -> ReplayCoachApp:
    return ReplayCoachApp(store=store)


def run_app(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = False) -> None:
    app = create_app()
    app.card_art.warm_up()
    with make_server(host, port, app, server_class=ThreadingWSGIServer) as server, app.live_import.running():
        url = f"http://{host}:{port}"
        print(f"MTG Arena ReplayCoach 已启动，地址：{url}")
        print("按 Ctrl+C 停止服务。")
        if open_browser:
            webbrowser.open(url + "/")
        try:
            server.serve_forever()
        finally:
            app.stop_ai_analysis()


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
            raise AppError(f"未找到日志文件：{path}")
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
    raise AppError(f"未找到默认的 MTG Arena 日志。已检查：{checked}")


def _checked_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError as exc:
        raise AppError(f"无法访问日志文件 {path}: {exc}") from exc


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
                "notes": ["Untapped 回放日志与本地 Arena 日志的对局 ID 一致。"],
            }
    if len(games) == 1:
        game = games[0]
        if game.match_id != match_id:
            notes.append(
                "Untapped 回放只解析出一局，且对局 ID 与选中的本地对局不一致。"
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
            "Untapped 回放未找到与本地对局 ID 一致的对局。",
            f"已从 Untapped 回放中解析 {len(games)} 局。",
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
        f"{diagnostics.get('line_count', 0)} 行非空数据",
        f"{diagnostics.get('json_payload_count', 0)} 份 JSON 数据",
        f"{diagnostics.get('metadata_line_count', 0)} 行元数据",
        f"{diagnostics.get('ignored_line_count', 0)} 行已忽略内容",
    ]
    warnings = diagnostics.get("warnings") if isinstance(diagnostics.get("warnings"), list) else []
    warning_text = "; ".join(str(warning) for warning in warnings if warning)
    suffix = f" 读入的数据包括{'、'.join(parts)}。"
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
        "retryable_optional_stages": ["optional_replay_enrichment"],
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
        raise AppError(f"无法加载卡库：{exc}") from exc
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
        raise AppError(f"没有与该选择器匹配的对局：{selector}", status="404 Not Found")
    if index < 0 or index >= len(games):
        raise AppError(f"没有与该序号匹配的对局：{index}", status="404 Not Found")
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
        raise AppError(f"无法构建卡库：{exc}") from exc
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
        raise AppError(f"请求内容包含无效的 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise AppError("请求内容必须是 JSON 对象。")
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
            "untapped_replay": 'id="untapped-import-button"' in INDEX_HTML,
            "meta_settings": 'id="meta-summary"' in INDEX_HTML,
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
<html lang="@@locale@@">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>@@app.title@@</title>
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
      <nav class="workflow-nav" aria-label="@@nav.label@@">
        <button type="button" class="workflow-step active" data-workflow-target="dashboard"><span class="step-index">1</span><span class="step-label">@@nav.import@@</span></button>
        <button type="button" class="workflow-step" data-workflow-target="review"><span class="step-index">2</span><span class="step-label">@@nav.review@@</span></button>
        <button type="button" class="workflow-step" data-workflow-target="download"><span class="step-index">3</span><span class="step-label">@@nav.export@@</span></button>
        <button type="button" class="workflow-step" data-workflow-target="settings"><span class="step-index">4</span><span class="step-label">@@nav.settings@@</span></button>
      </nav>
      <div class="sidebar-health">
        <div class="pane-title">@@nav.status@@</div>
        <div id="setup-status" class="setup-status"></div>
      </div>
    </aside>

    <section class="stage">
      <section class="dashboard-detail workflow-panel" data-workflow-panel="dashboard" data-workflow-section="dashboard" aria-label="@@nav.import@@">
        <div class="hero">
          <div class="hero-text">
            <h2>@@import.title@@</h2>
            <p id="live-import-status" class="meta" role="status"></p>
          </div>
          <form id="import-form" class="import-form hero-import">
            <button type="submit" class="secondary">@@import.action@@</button>
          </form>
        </div>
        <div id="import-progress" class="import-progress" hidden>
          <div class="import-progress-head">
            <strong id="import-progress-title">@@import.prepare@@</strong>
            <span id="import-progress-percent">0%</span>
          </div>
          <div id="import-progress-track" class="progress-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0" aria-label="@@import.progress@@">
            <div id="import-progress-bar" class="progress-fill"></div>
          </div>
          <small id="import-progress-detail">@@import.checking@@</small>
        </div>
        <div id="import-meta" class="meta"></div>
        <div class="dashboard-reviews">
          <div class="card reviews-search-card">
            <input id="match-search" class="saved-search" type="search" autocomplete="off" aria-label="@@matches.search@@" placeholder="@@matches.search@@">
          </div>
          <div class="card reviews-list-card">
            <div id="match-list" class="saved-list"></div>
            <div id="match-pagination" class="match-pagination" hidden>
              <button id="match-previous" type="button" class="secondary">@@matches.previous@@</button>
              <span id="match-page" class="meta" aria-live="polite"></span>
              <button id="match-next" type="button" class="secondary">@@matches.next@@</button>
            </div>
          </div>
        </div>
        <div class="hidden-inputs" hidden aria-hidden="true">
          <input id="card-db" name="card_db" type="text">
          <input id="use-default-card-db" type="checkbox" checked>
          <input id="include-previous-logs" type="checkbox" checked>
          <input id="standard-ranked-only" type="checkbox" checked>
          <input id="losses-only" type="checkbox">
          <button id="build-card-db-button" type="button">@@import.build_catalog@@</button>
          <div id="validation-summary"></div>
        </div>
      </section>

      <header class="topbar workflow-panel" data-workflow-panel="review download">
        <div class="topbar-main">
          <h2 id="game-title">@@review.no_game@@</h2>
          <div id="game-meta" class="meta"></div>
        </div>
        <div class="topbar-actions">
          <button id="clear-game-button" type="button" class="secondary topbar-clear">@@review.switch_game@@</button>
        </div>
      </header>

      <section class="screen workflow-panel" data-workflow-panel="review" data-workflow-section="review" aria-label="@@nav.review@@">
        <div class="review-layout">
          <aside class="game-picker">
            <div class="pane-title">@@review.imported_games@@</div>
            <div id="game-list" class="game-list"><div class="empty">@@review.games_empty@@</div></div>
          </aside>
          <div class="review-main">
            <section class="panel ai-analysis-card" aria-labelledby="ai-analysis-title">
              <div class="pane-head">
                <h3 id="ai-analysis-title" class="pane-title">@@review.ai_title@@</h3>
                <button id="ai-analysis-button" type="button" class="primary ai-analysis-button"
                  aria-controls="ai-analysis-panel" title="@@review.ai_hint@@" disabled>@@review.ai_action@@</button>
              </div>
              <div id="ai-analysis-panel" class="ai-analysis-panel" hidden>
                <div id="ai-analysis-status" class="meta" role="status" hidden></div>
                <article id="ai-analysis-result" class="ai-analysis-result"></article>
              </div>
            </section>
            <div class="panel review-analysis-card">
              <div class="pane-title">@@review.analysis@@</div>
              <div id="analysis-view" class="analysis empty">@@review.analysis_empty@@</div>
            </div>
            <div class="panel review-board-card">
              <div class="pane-head board-state-head">
                <div class="pane-title">@@review.board@@</div>
                <div class="snapshot-control">
                  <label for="snapshot-select">@@review.snapshot@@</label>
                  <select id="snapshot-select" disabled></select>
                </div>
              </div>
              <div id="snapshot-view" class="snapshot empty">@@review.snapshot_empty@@</div>
            </div>
            <div class="panel timeline-panel">
              <div class="pane-title">@@review.timeline@@</div>
              <div id="timeline-view" class="timeline empty">@@review.timeline_empty@@</div>
            </div>
          </div>
        </div>
      </section>

      <section class="screen workflow-panel" data-workflow-panel="download" data-workflow-section="download" aria-label="@@nav.export@@">
        <div class="card download-card">
          <div class="pane-head">
            <div class="pane-title">@@export.title@@</div>
            <button id="export-packet-button" class="primary" type="button" disabled>@@nav.export@@</button>
          </div>
          <div id="download-replay-link" class="download-replay-link empty">@@export.replay_empty@@</div>
        </div>
        <div class="card">
          <div class="pane-title">@@export.contents@@</div>
          <div id="privacy-preview" class="privacy-preview empty">@@export.contents_empty@@</div>
        </div>
        <div class="card untapped-card">
          <div class="pane-head">
            <div class="pane-title">@@export.untapped@@</div>
            <span id="untapped-attached-badge" class="attach-badge" hidden>@@export.attached@@</span>
          </div>
          <p class="muted">@@export.untapped_description@@</p>
          <label>
            <span>@@export.untapped_url@@</span>
            <input id="untapped-url" type="text" autocomplete="off" placeholder="https://mtga.untapped.gg/replay/...">
          </label>
          <button id="untapped-import-button" class="secondary" type="button" disabled>@@export.import_untapped@@</button>
          <div id="untapped-replay-helper" class="replay-helper empty">@@export.replay_match_empty@@</div>
          <div id="external-evidence-view" class="external-evidence empty"></div>
        </div>
      </section>

      <section class="screen workflow-panel" data-workflow-panel="settings" data-workflow-section="settings" aria-label="@@nav.settings@@">
        <div class="screen-head">
          <h2>@@nav.settings@@</h2>
        </div>
        <div class="settings-grid">
          <div class="card">
            <div class="pane-title">@@settings.readiness@@</div>
            <div id="settings-readiness" class="settings-readiness empty">@@settings.checking@@</div>
          </div>
          <div class="card">
            <div class="pane-head">
              <div class="pane-title">@@settings.meta@@</div>
              <button id="meta-refresh-button" class="secondary setup-action" type="button">@@settings.refresh_meta@@</button>
            </div>
            <div id="meta-summary" class="meta-summary empty">@@settings.meta_empty@@</div>
            <div class="hidden-inputs" hidden aria-hidden="true">
              <textarea id="meta-text" class="meta-text"></textarea>
              <button id="meta-import-button" type="button">@@settings.import_meta@@</button>
            </div>
          </div>
          <div class="card">
            <div class="pane-title">@@settings.log_path@@</div>
            <p class="muted">@@settings.log_help@@</p>
            <label>
              <span>@@settings.log_custom@@</span>
              <input id="log-path" name="path" type="text" autocomplete="off" placeholder="@@settings.log_placeholder@@">
            </label>
            <details id="log-history">
              <summary>@@import.saved@@</summary>
              <input id="saved-search" class="saved-search" type="search" autocomplete="off" aria-label="@@import.search@@" placeholder="@@import.search@@">
              <div id="saved-list" class="saved-list"></div>
            </details>
          </div>
          <div class="card">
            <div class="pane-title">@@settings.backups@@</div>
            <p class="muted">@@settings.backup_help@@</p>
            <div id="season-backup-summary" class="meta-summary empty">@@settings.loading_backups@@</div>
            <div id="season-backup-list" class="readiness-list"></div>
            <div class="settings-inline-actions">
              <button id="create-season-backup-button" class="secondary setup-action" type="button">@@settings.create_backup@@</button>
              <button id="clear-season-backups-button" class="secondary setup-action" type="button">@@settings.clear_backups@@</button>
              <button id="manual-season-reset-button" class="secondary setup-action" type="button">@@settings.reset_season@@</button>
            </div>
            <div id="season-backup-status" class="meta" aria-live="polite"></div>
          </div>
        </div>
      </section>
    </section>
  </main>
  <div id="ai-card-preview" class="ai-card-preview" hidden></div>
  <script src="/assets/markdown-it.min.js"></script>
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
  aiAnalyses: new Map(),
  selectedTimelineEventKey: null,
  importBusy: false,
  importProgressTimers: [],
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
  liveImportStatus: document.getElementById("live-import-status"),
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
  logHistory: document.getElementById("log-history"),
  matchList: document.getElementById("match-list"),
  matchSearch: document.getElementById("match-search"),
  matchPagination: document.getElementById("match-pagination"),
  matchPrevious: document.getElementById("match-previous"),
  matchNext: document.getElementById("match-next"),
  matchPage: document.getElementById("match-page"),
  gameList: document.getElementById("game-list"),
  gameTitle: document.getElementById("game-title"),
  gameMeta: document.getElementById("game-meta"),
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
  aiAnalysisButton: document.getElementById("ai-analysis-button"),
  aiAnalysisPanel: document.getElementById("ai-analysis-panel"),
  aiAnalysisStatus: document.getElementById("ai-analysis-status"),
  aiAnalysisResult: document.getElementById("ai-analysis-result"),
  aiCardPreview: document.getElementById("ai-card-preview"),
  timelineView: document.getElementById("timeline-view"),
};

for (const button of document.querySelectorAll("[data-workflow-target]")) {
  button.addEventListener("click", () => activateWorkflow(button.dataset.workflowTarget));
}

function activateWorkflow(target) {
  if (!target) return;
  hideAIReportCardPreview();
  document.body.dataset.workflowView = target;
  for (const button of document.querySelectorAll(".workflow-step")) {
    button.classList.toggle("active", button.dataset.workflowTarget === target);
    button.setAttribute("aria-current", button.dataset.workflowTarget === target ? "step" : "false");
  }
  if (target === "settings") {
    loadReadiness();
    loadSeasonBackups();
  }
  window.scrollTo({top: 0, behavior: "smooth"});
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: {"Content-Type": "application/json"},
    ...options,
  });
  const payload = await response.json();
  if (!response.ok) {
    throw new Error(payload.error || `请求失败： ${response.status}`);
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

function labelZh(value) {
  if (value == null) return "";
  const label = String(value);
  if (Object.hasOwn(translations.labels, label)) return translations.labels[label];
  const seat = /^[Ss]eat (\d+)$/.exec(label);
  return seat ? t("review.seat", {seat: seat[1]}) : label;
}

function t(key, values = {}) {
  return translations.messages[key].replace(/\{([a-z_]+)\}/g, (_, name) => String(values[name] ?? ""));
}

function queueLabel(game) {
  const queue = game.queue || game.event_id;
  return game.ranked_bo1_standard_candidate ? t("review.standard_ranked_bo1") : labelZh(queue || t("review.unknown_queue"));
}

function turnLabel(value) {
  return value ? t("review.turn", {turn: value}) : "--";
}

function seatLabel(seat, game) {
  if (Number(seat) === game.player_seat_id) return labelZh("player");
  if (Number(seat) === game.opponent_seat_id) return labelZh("opponent");
  return t("review.seat", {seat});
}

function numberLabel(value) {
  const number = Number(value || 0);
  if (!Number.isFinite(number)) return "0";
  return Math.round(number).toLocaleString(translations.locale);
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
  const backups = sidebar.backups || {};

  const logDetail = logs.status === "ready"
    ? (relativeTimeLabel(logs.latest_modified_time_ns) || `${logs.count || 0} 个文件`)
    : "缺失";
  const reviewDetail = reviews.count
    ? `${numberLabel(reviews.count)} · ${relativeTimeLabel(reviews.latest_created_at) || "已保存"}`
    : "暂无";
  const metaDetail = meta.status === "missing"
    ? "无"
    : meta.status === "ready"
      ? `最新 · ${numberLabel(meta.deck_count)} 份牌表`
      : `已过期 · 请刷新`;
  const backupDetail = backups.count
    ? `${numberLabel(backups.count)} · ${relativeTimeLabel(backups.latest_created_at) || "已保存"}`
    : "无";

  els.setupStatus.innerHTML = [
    statusSidebarRow({label: "日志", status: logs.status || "unknown", detail: logDetail}),
    statusSidebarRow({label: t("nav.review"), status: reviews.status || "warn", detail: reviewDetail}),
    statusSidebarRow({label: "环境", status: meta.status || "missing", detail: metaDetail}),
    statusSidebarRow({label: "备份", status: backups.status || "warn", detail: backupDetail}),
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
  if (deltaSec < 60) return "刚刚";
  if (deltaSec < 3600) return `${Math.floor(deltaSec / 60)} 分钟前`;
  if (deltaSec < 86400) return `${Math.floor(deltaSec / 3600)} 小时前`;
  if (deltaSec < 86400 * 7) return `${Math.floor(deltaSec / 86400)} 天前`;
  return date.toLocaleDateString(translations.locale);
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
    els.settingsReadiness.innerHTML = `<div class="error">本地环境检查失败： ${escapeHtml(error.message)}</div>`;
    return;
  }
  renderSettingsReadiness();
}

function renderSettingsReadiness() {
  if (!els.settingsReadiness) return;
  const payload = state.readiness;
  if (!payload) {
    els.settingsReadiness.innerHTML = '<div class="empty">正在检查本地环境…</div>';
    return;
  }
  const items = payload.items || [];
  els.settingsReadiness.innerHTML = `
    <div class="readiness-list">
      ${items.map((item) => readinessRow({
        label: item.label || item.id || "检查项",
        state: item.status || "unknown",
        value: labelZh(item.status || "unknown"),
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
  const latest = summary.latest_created_at || (backups[0] && backups[0].created_at) || "无";
  els.seasonBackupSummary.classList.toggle("empty", count === 0);
  if (!count) {
    els.seasonBackupSummary.innerHTML = "暂无备份。";
  } else {
    els.seasonBackupSummary.innerHTML = `
      <strong>${count} 份备份</strong>
      <span>${escapeHtml(sizeLabel)} 合计</span>
      <small>最近： ${escapeHtml(String(latest))}</small>
    `;
  }
  if (!backups.length) {
    els.seasonBackupList.innerHTML = "";
    return;
  }
  els.seasonBackupList.innerHTML = backups.map((backup) => {
    const sizeText = formatByteSize(backup.zip_size_bytes || 0);
    const fileText = backup.file_count != null ? `${backup.file_count} 个文件` : t("review.snapshot");
    const detail = [
      backup.created_at || "时间未知",
      humanizeBackupReason(backup.reason),
      sizeText,
      fileText,
    ].filter(Boolean).join(" · ");
    return `
      <div class="readiness-row" data-backup-id="${escapeHtml(backup.id || "")}">
        <span>${escapeHtml(backup.id || "备份")}</span>
        <div class="settings-inline-actions">
          <button type="button" class="secondary season-backup-import" data-backup-id="${escapeHtml(backup.id || "")}">还原</button>
          <button type="button" class="secondary season-backup-delete" data-backup-id="${escapeHtml(backup.id || "")}">删除</button>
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
  if (!value) return "备份";
  if (value === "manual_backup_from_settings") return "手动备份";
  if (value === "manual_season_reset_from_settings") return "手动重置赛季";
  if (value === "seasonal_rank_reset_confirmed_by_user") return t("settings.reset_season");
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
      els.seasonBackupSummary.textContent = `无法加载备份： ${error.message}`;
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
  setSeasonBackupStatus("正在创建备份…");
  try {
    const payload = await api("/api/backups", {
      method: "POST",
      body: JSON.stringify({note: "从设置手动备份"}),
    });
    state.seasonBackups = payload;
    renderSeasonBackups();
    const backupId = payload.backup?.id || payload.summary?.latest_id || "backup";
    setSeasonBackupStatus(`已创建备份： ${backupId}`);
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
    setSeasonBackupStatus("暂无可还原的备份。");
    return;
  }
  const confirmed = window.confirm(
    [
      `还原备份「${targetId}"?`,
      "",
      "将用此备份覆盖当前复盘、对局、原始日志、导出文件、环境数据和卡库缓存。",
      ".data/backups 中已有的备份会保留。此操作只能通过其他备份撤销。",
    ].join("\n")
  );
  if (!confirmed) return;
  const doubleConfirm = window.confirm("确定用选中的备份替换当前应用数据吗？");
  if (!doubleConfirm) return;
  if (els.createSeasonBackupButton) els.createSeasonBackupButton.disabled = true;
  if (els.clearSeasonBackupsButton) els.clearSeasonBackupsButton.disabled = true;
  if (els.manualSeasonResetButton) els.manualSeasonResetButton.disabled = true;
  setSeasonBackupStatus(`正在还原备份 ${targetId}...`);
  try {
    const payload = await api("/api/backups", {
      method: "POST",
      body: JSON.stringify({action: "import", backup_id: targetId, confirm: true}),
    });
    state.seasonBackups = payload;
    state.aiAnalyses.clear();
    state.importId = null;
    state.games = [];
    state.selectedGame = null;
    state.selectedTimelineEventKey = null;
    renderSeasonBackups();
    renderGames();
    clearGameViews("备份已还原。请选择一条复盘记录，或导入 Arena 日志。");
    if (els.importMeta) {
      els.importMeta.textContent = `已还原备份 ${targetId}.`;
    }
    await loadSavedReviews();
    await loadMeta();
    await loadReadiness();
    await refreshSidebarStatus();
    const restored = `${payload.restored_data_files || 0} 个数据文件， ${payload.restored_cache_files || 0} 个缓存文件`;
    setSeasonBackupStatus(`已还原备份 ${targetId} (${restored}).`);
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
  const confirmed = window.confirm(`删除备份「${backupId}」？此操作无法撤销。`);
  if (!confirmed) return;
  setSeasonBackupStatus(`正在删除备份 ${backupId}...`);
  try {
    const payload = await api("/api/backups", {
      method: "DELETE",
      body: JSON.stringify({backup_id: backupId}),
    });
    state.seasonBackups = payload;
    renderSeasonBackups();
    setSeasonBackupStatus(`已删除备份 ${backupId}.`);
  } catch (error) {
    setSeasonBackupStatus(error.message, true);
  }
}

async function clearAllSeasonBackups() {
  if (!els.clearSeasonBackupsButton) return;
  const count = Number(state.seasonBackups?.summary?.backup_count || state.seasonBackups?.backups?.length || 0);
  if (!count) {
    setSeasonBackupStatus("暂无可清空的备份。");
    return;
  }
  const confirmed = window.confirm(
    `删除全部 ${count} 份备份？这会删除 .data/backups 下的备份目录，且无法撤销。`
  );
  if (!confirmed) return;
  els.clearSeasonBackupsButton.disabled = true;
  setSeasonBackupStatus("正在清空备份…");
  try {
    const payload = await api("/api/backups", {
      method: "DELETE",
      body: JSON.stringify({clear_all: true, confirm: true}),
    });
    state.seasonBackups = payload;
    renderSeasonBackups();
    setSeasonBackupStatus("已清空备份。");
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
      "开始赛季重置吗？",
      "",
      "将执行以下操作：",
      "1. 创建备份（可在下方列表中还原）",
      "2. 清理复盘、归档、导出文件、回放",
      "3. 刷新 Untapped 标准 BO1 环境",
      "",
      "卡库、应用设置和备份目录会保留。",
    ].join("\n")
  );
  if (!confirmed) return;
  const doubleConfirm = window.confirm("确定清理本赛季的历史吗？之后可以从备份列表还原。");
  if (!doubleConfirm) return;
  els.manualSeasonResetButton.disabled = true;
  if (els.createSeasonBackupButton) els.createSeasonBackupButton.disabled = true;
  if (els.clearSeasonBackupsButton) els.clearSeasonBackupsButton.disabled = true;
  setSeasonBackupStatus("正在重置赛季，依次备份、清理历史并刷新 Untapped 环境…");
  try {
    const payload = await api("/api/season-reset", {
      method: "POST",
      body: JSON.stringify({confirm: true}),
    });
    state.aiAnalyses.clear();
    state.seasonBackups = payload;
    state.importId = null;
    state.games = [];
    state.selectedGame = null;
    state.selectedTimelineEventKey = null;
    renderSeasonBackups();
    renderGames();
    clearGameViews("赛季重置完成。导入 Arena 日志即可开始新赛季。");
    if (els.importMeta) {
      els.importMeta.textContent = "赛季重置完成。导入 Arena 日志即可开始新赛季。";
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
      ? " 已刷新 Untapped 环境。"
      : metaRefresh.status === "error"
        ? ` Untapped 环境刷新失败： ${metaRefresh.message || "未知错误"}`
        : "";
    setSeasonBackupStatus(
      `赛季已重置。备份 ${backupId}. Cleared ${cleared.imports || 0} 条复盘、 ${cleared.games || 0} 局对局。${metaNote}`
    );
  } catch (error) {
    setSeasonBackupStatus(error.message, true);
  } finally {
    els.manualSeasonResetButton.disabled = false;
    if (els.createSeasonBackupButton) els.createSeasonBackupButton.disabled = false;
    if (els.clearSeasonBackupsButton) els.clearSeasonBackupsButton.disabled = false;
  }
}

const matchPageSize = 40;
let matchOffset = 0;
let matchListRequest = 0;
let matchSearchTimer;
const matchTimeFormatter = new Intl.DateTimeFormat(translations.locale, {
  year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});

async function loadMatchList(offset = matchOffset) {
  const request = ++matchListRequest;
  const query = els.matchSearch.value.trim();
  const normalizedQuery = query.replace(/^(\d{4})\/(\d{2})\/(\d{2})/, "$1-$2-$3");
  const params = new URLSearchParams({q: normalizedQuery, limit: matchPageSize, offset});
  try {
    const payload = await api(`/api/library?${params}`);
    if (request !== matchListRequest) return false;
    if (offset && !payload.games.length) {
      return loadMatchList(Math.max(0, Math.ceil(payload.total / matchPageSize) - 1) * matchPageSize);
    }
    matchOffset = offset;
    renderMatchList(payload, query);
    return true;
  } catch (error) {
    if (request === matchListRequest) {
      els.matchList.innerHTML = `<div class="error">${escapeHtml(error.message)}</div>`;
      els.matchPagination.hidden = true;
    }
    return false;
  }
}

function renderMatchList({games, total, has_more}, query) {
  els.matchList.innerHTML = games.length ? games.map((game) => {
    const timestamp = game.played_at
      ? `<time datetime="${escapeHtml(game.played_at)}">${escapeHtml(matchTimeFormatter.format(new Date(game.played_at)))}</time>`
      : escapeHtml(t("matches.unknown_time"));
    const queue = queueLabel({...game, ranked_bo1_standard_candidate: game.ranked_bo1_standard});
    return `
      <button type="button" class="match-row" data-import-id="${escapeHtml(game.import_id)}" data-game-index="${escapeHtml(game.game_index)}">
        <strong class="match-time">${timestamp}</strong>
        <span class="match-queue">${escapeHtml(queue)}</span>
        <span class="match-result ${classToken(game.result)}">${escapeHtml(labelZh(game.result))}</span>
        <span class="match-turns">${escapeHtml(turnLabel(game.max_turn))}</span>
        <span class="match-arrow" aria-hidden="true">›</span>
      </button>`;
  }).join("") : `<div class="empty">${escapeHtml(t(query ? "matches.no_results" : "matches.empty"))}</div>`;
  els.matchPagination.hidden = !matchOffset && !has_more;
  els.matchPrevious.disabled = matchOffset === 0;
  els.matchNext.disabled = !has_more;
  els.matchPage.textContent = t("matches.page", {
    first: matchOffset + 1, last: matchOffset + games.length, total,
  });
}

els.matchList.addEventListener("click", (event) => {
  const row = event.target.closest(".match-row");
  if (row) selectGame(row.dataset.gameIndex, {importId: row.dataset.importId, openReview: true});
});
els.matchSearch.addEventListener("input", () => {
  window.clearTimeout(matchSearchTimer);
  matchListRequest++;
  matchSearchTimer = window.setTimeout(() => loadMatchList(0), 180);
});
els.matchPrevious.addEventListener("click", () => loadMatchList(Math.max(0, matchOffset - matchPageSize)));
els.matchNext.addEventListener("click", () => loadMatchList(matchOffset + matchPageSize));
els.logHistory.addEventListener("toggle", () => {
  if (els.logHistory.open) loadLogHistory();
});

async function loadLogHistory() {
  try {
    const payload = await api("/api/reviews");
    state.savedReviews = payload.reviews;
    renderSavedReviews();
  } catch (error) {
    els.savedList.innerHTML = `<div class="empty">${escapeHtml(error.message)}</div>`;
  }
}

async function loadSavedReviews(offset) {
  const loaded = await loadMatchList(offset);
  if (els.logHistory.open) await loadLogHistory();
  await refreshSidebarStatus();
  return loaded;
}

let liveImportRevision = 0;

async function pollLiveImport() {
  if (!els.liveImportStatus) return;
  try {
    const payload = await api("/api/live-import");
    const messages = {
      watching: payload.revision ? "import.live_saved" : "import.live_watching",
      waiting: "import.live_waiting",
      retrying: "import.live_retrying",
      inactive: "import.live_unavailable",
    };
    const label = t(messages[payload.status] || "import.live_unavailable");
    if (els.liveImportStatus.textContent !== label) els.liveImportStatus.textContent = label;
    if (payload.revision !== liveImportRevision && await loadSavedReviews()) {
      liveImportRevision = payload.revision;
    }
  } catch (_error) {
    els.liveImportStatus.textContent = t("import.live_unavailable");
  } finally {
    window.setTimeout(pollLiveImport, 3000);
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
    els.metaSummary.innerHTML = '<div class="empty">暂无标准 BO1 环境快照。刷新或粘贴环境数据后即可查看对局参考。</div>';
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
    <strong>${escapeHtml(snapshot.source_name || "环境数据来源")}</strong>
    <span>${escapeHtml(snapshot.captured_at || "采集时间未知")}</span>
    <span>${deckCount} 个牌表变体，${archetypeCount} 种套牌类型，${decodedDeckCount} 份已解码牌表， ${status.stale ? "建议刷新" : "最新"}</span>
    ${snapshot.source_url ? `<small>来源： ${escapeHtml(snapshot.source_url)}</small>` : ""}
    ${sourceVersion ? `<small>版本： ${escapeHtml(sourceVersion)}</small>` : ""}
    ${status.expires_at ? `<small>到期： ${escapeHtml(status.expires_at)}</small>` : ""}
    ${status.invalid ? `<div class="error">${escapeHtml((quality.errors || []).map(labelZh).join(" ") || "环境快照不可用。")}</div>` : ""}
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
    diagnostics.source ? `来源： ${diagnostics.source}` : `${diagnostics.line_count || 0} 行源数据`,
    diagnostics.schema_version ? `格式： ${diagnostics.schema_version}` : `${diagnostics.json_payload_count || 0} 份 JSON 数据`,
    diagnostics.raw_archetype_count != null ? `${diagnostics.raw_archetype_count} 种原始套牌类型` : `${diagnostics.metadata_line_count || 0} 行元数据`,
    diagnostics.raw_deck_count != null ? `${diagnostics.raw_deck_count} 个原始牌表变体` : `${diagnostics.line_deck_count || 0} 份行格式牌表`,
    diagnostics.decoded_deck_count != null ? `${diagnostics.decoded_deck_count} 份已解码牌表` : `${diagnostics.json_deck_count || 0} 份 JSON 牌表`,
    diagnostics.card_title_count != null ? `${diagnostics.card_title_count} 个卡名` : `${diagnostics.ignored_line_count || 0} 行已忽略内容`,
  ];
  return `
    <details class="meta-diagnostics">
      <summary>环境导入诊断</summary>
      <small>${fields.map((item) => escapeHtml(item)).join(" | ")}</small>
      ${warnings.length ? `<ul>${warnings.map((item) => `<li>${escapeHtml(labelZh(item))}</li>`).join("")}</ul>` : '<p class="muted">环境导入无警告。</p>'}
    </details>
  `;
}

function renderMetaArchetypes(archetypes) {
  const rows = Array.isArray(archetypes) ? archetypes.slice(0, 8) : [];
  if (!rows.length) return "";
  return `
    <details class="meta-decklists">
      <summary>主流套牌类型</summary>
      ${rows.map((archetype) => {
        const keyCards = Array.isArray(archetype.key_cards) ? archetype.key_cards.slice(0, 5) : [];
        const keyNames = keyCards
          .map((card) => typeof card === "string" ? card : (card.name || ""))
          .filter(Boolean);
        return `
          <article class="meta-decklist">
            <strong>#${escapeHtml(archetype.rank || "?")} ${escapeHtml(archetype.name || "未知套牌类型")}</strong>
            <small>${archetype.tier ? `梯队： ${escapeHtml(archetype.tier)} | ` : ""}${archetype.winrate != null ? `胜率： ${escapeHtml(archetype.winrate)}% | ` : ""}${archetype.winrate_lower_bound != null ? `胜率置信下限： ${escapeHtml(archetype.winrate_lower_bound)}% | ` : ""}${archetype.metagame_share != null ? `占比： ${escapeHtml(archetype.metagame_share)}% | ` : ""}${archetype.matches != null ? `${escapeHtml(archetype.matches)} 场对局` : ""}</small>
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
    return '<p class="muted">此环境快照没有附带牌表。</p>';
  }
  return `
    <details class="meta-decklists">
      <summary>代表性牌表</summary>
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
            <strong>${escapeHtml(deck.name || deck.archetype || "未知套牌类型")}</strong>
            <small>${deck.metagame_share != null ? `占比： ${escapeHtml(deck.metagame_share)}% | ` : ""}${deck.meta_share != null ? `环境占比： ${escapeHtml(deck.meta_share)} | ` : ""}${deck.winrate != null ? `胜率： ${escapeHtml(deck.winrate)}% | ` : ""}${deck.winrate_lower_bound != null ? `胜率置信下限： ${escapeHtml(deck.winrate_lower_bound)}% | ` : ""}${deck.matches != null ? `${escapeHtml(deck.matches)} 场对局 | ` : ""}${escapeHtml(deck.source || deck.source_name || "")}</small>
            ${cardNames.length ? `<p>${cardNames.map((name) => escapeHtml(name)).join(", ")}</p>` : ""}
          </article>
        `;
      }).join("")}
    </details>
  `;
}

els.metaImportButton.addEventListener("click", async () => {
  const text = els.metaText.value.trim();
  if (!text) {
    els.metaSummary.innerHTML = '<div class="error">请先粘贴环境数据或 JSON。</div>';
    return;
  }
  els.metaImportButton.disabled = true;
  els.metaImportButton.textContent = "正在保存…";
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
    els.metaImportButton.textContent = t("settings.import_meta");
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
    els.metaRefreshButton.textContent = "正在刷新…";
    try {
      const payload = await api("/api/meta", {
        method: "POST",
        body: JSON.stringify({refresh_default: true}),
      });
      state.meta = payload;
      renderMetaSummary(payload.snapshot);
      await loadReadiness();
      await refreshSidebarStatus();
      if (state.selectedGame) {
        await loadPrivacyPreview(state.selectedGame.game.index);
      }
    } catch (error) {
      els.metaSummary.innerHTML = `<div class="error">${escapeHtml(error.message)}</div>`;
    } finally {
      els.metaRefreshButton.disabled = false;
      els.metaRefreshButton.textContent = t("settings.refresh_meta");
    }
  });
}

els.buildCardDbButton.addEventListener("click", async () => {
  els.buildCardDbButton.disabled = true;
  try {
    const payload = await api("/api/card-db", {method: "POST", body: JSON.stringify({})});
    state.setup = payload.setup;
    renderSetupStatus(payload.setup);
    els.importMeta.textContent = payload.updated
      ? `已构建卡库，包含 ${payload.record_count} 条卡牌记录，来源：${payload.source}`
      : `沿用已有卡库，包含 ${payload.record_count} 条卡牌记录。`;
  } catch (error) {
    els.importMeta.textContent = error.message;
  } finally {
    els.buildCardDbButton.disabled = isCardDbReady(state.setup.default_card_db);
  }
});

els.savedSearch.addEventListener("input", () => renderSavedReviews());

els.clearGameButton.addEventListener("click", () => {
  activateWorkflow("dashboard");
});

els.aiAnalysisButton.addEventListener("click", async () => {
  const path = aiAnalysisPath();
  const current = state.aiAnalyses.get(path);
  if (!path || state.selectedGame.ai_report || current?.saved || current?.pending) return;
  const analysis = {pending: true, stage: "preparing", report: ""};
  state.aiAnalyses.set(path, analysis);
  renderAIAnalysis();
  try {
    await streamAIAnalysis(path, (event) => {
      if (event.type === "status") analysis.stage = event.stage;
      if (event.type === "delta") {
        analysis.stage = "writing";
        analysis.report += event.text;
      }
      if (event.type === "done") {
        analysis.report = event.report;
        analysis.saved = true;
      }
      if (aiAnalysisPath() === path) renderAIAnalysis();
    });
  } catch (error) {
    analysis.error = error.message;
  } finally {
    analysis.pending = false;
    renderAIAnalysis();
  }
});

async function streamAIAnalysis(path, onEvent) {
  const response = await fetch(path, {
    method: "POST",
    headers: {"Content-Type": "application/json", "Accept": "application/x-ndjson"},
  });
  if (!response.ok) throw new Error((await response.json()).error || t("review.ai_interrupted"));
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const chunk = await reader.read();
      if (chunk.done) throw new Error(t("review.ai_interrupted"));
      buffer += decoder.decode(chunk.value, {stream: true});
      const lines = buffer.split("\n");
      buffer = lines.pop();
      for (const line of lines) {
        if (!line) continue;
        const event = JSON.parse(line);
        if (event.type === "error") throw new Error(event.message);
        onEvent(event);
        if (event.type === "done") return;
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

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
  setImportProgress(5, t("import.prepare"), "正在检查本地路径和应用设置。");
  try {
    await waitForPaint();
    setImportProgress(35, t("import.action"), "正在检查卡库、解析对局并保存回放证据。");
    startImportProgressDrift(35, 82, t("import.action"), "正在读取日志、解析对局并保存回放证据。");
    const payload = await api("/api/imports", {
      method: "POST",
      body: JSON.stringify(importRequestPayload({defaultLogs, persist: true, confirmSeasonReset})),
    });
    stopImportProgressDrift();
    if (payload.season_reset?.confirmation_required) {
      setImportProgress(
        100,
        "检测到赛季重置",
        "请确认是否备份上一赛季并开始新赛季。"
      );
      const confirmed = window.confirm(seasonResetPrompt(payload.season_reset));
      if (confirmed) {
        setImportProgress(12, "开始赛季重置", "正在创建备份、清理历史并刷新 Untapped 环境。");
        return await importLogs({defaultLogs, reason, confirmSeasonReset: true});
      }
      await delay(250);
      hideImportProgress();
      els.importMeta.hidden = false;
      els.importMeta.textContent = "检测到赛季重置。你未确认，历史数据已保留。";
      return;
    }
    if (payload.season_reset?.confirmed) {
      state.aiAnalyses.clear();
      state.importId = null;
      state.games = [];
      state.selectedGame = null;
      renderGames();
      clearGameViews("从列表选择一局查看场面。");
      const metaPayload = payload.season_reset?.meta_refresh?.meta || payload.meta;
      if (metaPayload) {
        state.meta = metaPayload;
        renderMetaSummary(metaPayload.snapshot);
      } else {
        await loadMeta();
      }
      await loadSeasonBackups();
    }
    setImportProgress(84, "保存对局", "正在更新本地复盘历史。");
    renderImportSummary(payload, {});
    if (payload.persisted) {
      setImportProgress(92, "刷新对局列表", "正在加载已保存的对局。");
      await loadSavedReviews(0);
    } else {
      await refreshSidebarStatus();
    }
    let emptyMessage = "没有符合筛选条件的对局。";
    if (payload.detailed_logs === "disabled" && payload.validation_report?.summary?.games_scanned === 0) {
      emptyMessage = "Arena 的详细日志已关闭。请在 Settings → Account 中开启 Detailed Logs，重启 Arena 并打一局，再重新导入。";
      els.importMeta.textContent = emptyMessage;
    }
    setImportProgress(
      100,
      "导入完成",
      payload.games.length ? `找到 ${payload.games.length} 局对局 符合筛选条件。` : emptyMessage
    );
    await delay(250);
    hideImportProgress();
    els.importMeta.hidden = false;
  } catch (error) {
    stopImportProgressDrift();
    setImportProgress(100, "导入失败", error.message, "error");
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
    "检测到赛季重置。",
    "",
    "现在备份并开始新赛季吗？",
    "",
    "应用会先创建备份，再清理复盘、归档、导出文件、回放，并刷新 Untapped 环境。卡库会保留。之后可从备份列表还原。",
    evidence ? `\n证据：\n${evidence}` : "",
  ].filter(Boolean).join("\n");
}

els.form.addEventListener("submit", async (event) => {
  event.preventDefault();
  await importLogs();
});

els.exportPacketButton.addEventListener("click", async () => {
  if (!state.importId || !state.selectedGame) return;
  els.exportPacketButton.disabled = true;
  els.exportPacketButton.textContent = "正在生成复盘包…";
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
    els.exportPacketButton.textContent = t("nav.export");
  }
});

els.untappedImportButton.addEventListener("click", async () => {
  if (!state.importId || !state.selectedGame) return;
  const url = els.untappedUrl.value.trim();
  if (!url) {
    els.externalEvidenceView.innerHTML = '<div class="error">请先粘贴 Untapped 回放链接。</div>';
    return;
  }
  els.untappedImportButton.disabled = true;
  els.untappedImportButton.textContent = "正在导入回放…";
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
    els.untappedImportButton.textContent = t("export.import_untapped");
  }
});

function setBusy(isBusy) {
  state.importBusy = isBusy;
  const importButton = els.form.querySelector("button[type=submit]");
  importButton.disabled = isBusy;
  importButton.textContent = isBusy ? "正在导入…" : t("import.action");
}

function renderGames() {
  renderSetupStatus();
  if (!state.games.length) {
    els.gameList.innerHTML = '<div class="empty">没有符合筛选条件的对局。</div>';
    return;
  }
  els.gameList.innerHTML = state.games.map((game) => `
    <button class="game-row" data-index="${game.index}">
      <span class="result ${classToken(game.result)}">${escapeHtml(labelZh(game.result))}</span>
      <div class="game-row-main">
        <strong>${escapeHtml(queueLabel(game))}</strong>
        <span>${escapeHtml(game.match_id)}</span>
      </div>
      ${gameSummaryChips(game)}
      <small>${game.last_timestamp ? `最近记录 ${escapeHtml(game.last_timestamp)}` : "未解析到时间"}</small>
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
  const evidenceLevel = labelZh(game.parser_evidence?.coverage_level || "unknown");
  const deckLabel = game.deck_card_count
    ? `${game.deck_card_count} 张牌`
    : "无牌表";
  const chips = [
    [`${game.max_turn || 0}`, t("review.turn_label")],
    [`${game.reduced_timeline_count || 0}`, "个事件"],
    [`${game.snapshot_count || 0}`, "个快照"],
    [deckLabel, ""],
    [evidenceLevel, t("review.evidence")],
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
    els.savedList.innerHTML = '<div class="empty">暂无已保存的复盘。</div>';
    return;
  }
  const query = els.savedSearch.value.trim().toLowerCase();
  const visibleReviews = query
    ? reviews.filter((review) => savedReviewMatches(review, query))
    : reviews;
  if (!visibleReviews.length) {
    els.savedList.innerHTML = '<div class="empty">没有符合条件的复盘。</div>';
    return;
  }
  els.savedList.innerHTML = visibleReviews.slice(0, 12).map((review) => `
    <div class="saved-row">
      <button type="button" class="saved-load" data-import-id="${escapeHtml(review.import_id)}">
        <strong>${escapeHtml(review.created_at || review.import_id)}</strong>
        <span>详细日志：${escapeHtml(labelZh(review.detailed_logs || "unknown"))}</span>
        ${savedReviewChips(review)}
        <small>${escapeHtml(review.source_path || review.import_id)}</small>
      </button>
      <button type="button" class="saved-delete" data-import-id="${escapeHtml(review.import_id)}">删除</button>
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
    [`${review.game_count || 0}`, "局对局"],
    [`${review.external_artifact_count || 0}`, "场回放"],
    [`${review.llm_export_count || 0}`, "份导出"],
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
      clearGameViews("从列表选择一局查看场面。");
      activateWorkflow("review");
    } else {
      clearGameViews("这条复盘记录没有对局。");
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
    "删除这条复盘及其报告吗？原始日志归档会保留。"
  );
  if (!confirmed) return;
  try {
    const payload = await api(`/api/reviews/${importId}`, {method: "DELETE"});
    const gamePathPrefix = `/api/imports/${encodeURIComponent(importId)}/games/`;
    for (const path of state.aiAnalyses.keys()) {
      if (path.startsWith(gamePathPrefix)) state.aiAnalyses.delete(path);
    }
    state.savedReviews = payload.reviews || [];
    renderSavedReviews();
    await loadMatchList();
    await refreshSidebarStatus();
    renderSettingsReadiness();
    if (state.importId === importId) {
      state.importId = null;
      state.games = [];
      state.selectedGame = null;
      renderGames();
      clearGameViews("已删除复盘。");
      els.importMeta.textContent = "已删除复盘，原始日志归档已保留。";
    }
  } catch (error) {
    els.importMeta.textContent = `删除复盘失败： ${error.message}`;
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
  const prefix = options.prefix || (options.saved ? "已加载复盘：" : "");
  const companion = payload.untapped_companion?.discovery || {};
  const companionText = companion.enabled
    ? `，Untapped 本地回放： ${companion.attached_count || 0}/${companion.matched_count || 0} 个已关联， ${companion.archived_log_count || 0}  个 Companion 日志已归档`
    : "";
  const duplicateText = duplicateCount ? `，已跳过 ${numberLabel(duplicateCount)} 局已保存的对局` : "";
  const gameLabel = options.saved ? "局对局" : "局新对局";
  const cardStage = payload.pipeline?.stages?.find((stage) => stage.name === "card_catalog");
  const cardWarning = cardStage?.refresh_error
    ? `。卡库更新失败。 ${cardStage.card_records ? "正在使用上一次的卡库。" : "部分卡牌可能仅显示数字 ID。"}`
    : "";
  els.importMeta.textContent =
    `${prefix}${gameCount} ${gameLabel}, ${lossCount} 场败局， ${deckCount} 份牌表, ${snapshotCount} 个场面快照， ${payload.entries} 条记录， ${logCount} 个日志文件，已归档 ${archiveCount} 个${duplicateText}${companionText}，详细日志： ${labelZh(payload.detailed_logs)}${latest ? `，最近 ${latest}` : ""}${cardWarning}`;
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
    .map(([level, count]) => `${labelZh(level)}：${count}`)
    .join(", ") || "无";
  els.validationSummary.innerHTML = `
    <strong>解析校验</strong>
    <span>${summary.review_games || 0} 局复盘，覆盖程度 ${escapeHtml(coverage)}</span>
    <span>${summary.damage_assignment_cards || 0} 张含伤害分配的牌， ${summary.multi_blocker_attackers || 0} 个被多个生物阻挡的攻击者， ${summary.non_player_attack_targets || 0} 个战役或鹏洛客目标</span>
    ${missing.length ? `<ul>${missing.map((item) => `<li>${escapeHtml(labelZh(item))}</li>`).join("")}</ul>` : '<p class="muted">本次导入未发现证据缺口。</p>'}
  `;
}

let gameSelectionRequest = 0;

async function selectGame(index, {importId = state.importId, openReview = false} = {}) {
  if (!importId) return;
  const request = ++gameSelectionRequest;
  try {
    const payload = await api(`/api/imports/${encodeURIComponent(importId)}/games/${encodeURIComponent(index)}?max_pivots=8&transport=review-v2`);
    if (request !== gameSelectionRequest) return;
    if (openReview) {
      state.importId = importId;
      state.games = [payload.game];
      renderGames();
    }
    state.selectedGame = payload;
    renderGame(payload);
    if (openReview) activateWorkflow("review");
  } catch (error) {
    if (request !== gameSelectionRequest) return;
    state.selectedGame = null;
    clearGameViews(error.message);
    els.importMeta.textContent = error.message;
    els.importMeta.hidden = false;
  }
}

function renderGame(payload) {
  const game = payload.game;
  els.gameTitle.textContent = t("review.result_title", {result: labelZh(game.result), queue: queueLabel(game)});
  const deckMeta = game.deck_card_count ? ` | ${game.deck_card_count} 张牌` : "";
  const coverageMeta = game.parser_evidence?.coverage_level
    ? ` | ${labelZh(game.parser_evidence.coverage_level)}证据`
    : "";
  els.gameMeta.textContent =
    `对局 ${game.match_id} | ${game.max_turn} 回合 | ${game.snapshot_count} 个快照${deckMeta}${coverageMeta}`;
  const snapshotIndex = payload.snapshot_index?.length ? payload.snapshot_index : payload.snapshots;
  renderSnapshotSelect(snapshotIndex || []);
  selectSnapshot(snapshotIndex?.at(-1)?.index);
  renderAnalysis(payload.analysis, payload.parser_evidence || game.parser_evidence, game.log_stats);
  renderAIAnalysis();
  renderUntappedReplayHelper(payload);
  renderExternalEvidence(payload.external_artifacts || []);
  renderDownloadReplayLink(payload.external_artifacts || []);
  loadPrivacyPreview(game.index);
  renderTimeline(payload.reduced_timeline);
  els.exportPacketButton.disabled = false;
  els.untappedImportButton.disabled = false;
  document.body.dataset.gameSelected = "1";
}

function aiAnalysisPath() {
  const index = state.selectedGame?.game.index;
  if (!state.importId || index === undefined) return null;
  return `/api/imports/${encodeURIComponent(state.importId)}/games/${encodeURIComponent(index)}/ai-analysis`;
}

function createAIReportRenderer(markdownIt) {
  const markdown = markdownIt({html: false, linkify: false});
  markdown.validateLink = (url) => /^https:\/\//i.test(url);
  markdown.renderer.rules.link_open = (tokens, index, options, env, renderer) => {
    const token = tokens[index];
    token.attrSet("target", "_blank");
    token.attrSet("rel", "noopener noreferrer");
    return renderer.renderToken(tokens, index, options);
  };
  // Keep image descriptions without issuing requests for model-generated URLs.
  markdown.renderer.rules.image = (tokens, index) => markdown.utils.escapeHtml(tokens[index].content);
  markdown.renderer.rules.table_open = () => '<div class="ai-markdown-table" tabindex="0"><table>\n';
  markdown.renderer.rules.table_close = () => '</table></div>\n';
  return markdown;
}

const aiReportRenderer = createAIReportRenderer(window.markdownit);
let aiReportFrame = null;
let displayedAIReport = "";
let displayedAIPath = null;
let displayedAIReportGame = null;

function renderAIAnalysis() {
  const path = aiAnalysisPath();
  const analysis = state.aiAnalyses.get(path);
  const savedReport = state.selectedGame?.ai_report || (analysis?.saved ? analysis.report : "");
  els.aiAnalysisButton.hidden = Boolean(savedReport);
  els.aiAnalysisButton.disabled = !path || Boolean(analysis?.pending) || Boolean(savedReport);
  els.aiAnalysisButton.textContent = t(analysis?.pending ? "review.ai_running" : "review.ai_action");
  els.aiAnalysisPanel.hidden = !analysis && !savedReport;
  const status = savedReport ? t("review.ai_saved")
    : analysis?.error || (analysis?.pending ? t(`review.ai_${analysis.stage}`) : "");
  els.aiAnalysisStatus.hidden = !status;
  els.aiAnalysisStatus.classList.toggle("error", !savedReport && Boolean(analysis?.error));
  if (els.aiAnalysisStatus.textContent !== status) els.aiAnalysisStatus.textContent = status;
  if (path !== displayedAIPath) {
    displayedAIPath = path;
    renderAIReport(savedReport || analysis?.report || "");
  }
  if (analysis?.pending && !savedReport) {
    if (aiReportFrame === null) {
      aiReportFrame = requestAnimationFrame(() => {
        aiReportFrame = null;
        renderAIReport(state.aiAnalyses.get(aiAnalysisPath())?.report || "");
      });
    }
  } else {
    if (aiReportFrame !== null) cancelAnimationFrame(aiReportFrame);
    aiReportFrame = null;
    renderAIReport(savedReport || analysis?.report || "");
  }
}

function renderAIReport(report) {
  const game = state.selectedGame;
  if (report === displayedAIReport && game === displayedAIReportGame) return;
  hideAIReportCardPreview();
  els.aiAnalysisResult.innerHTML = aiReportRenderer.render(report);
  if (report && game) markAIReportCardNames(els.aiAnalysisResult, game);
  displayedAIReport = report;
  displayedAIReportGame = game;
}

function aiReportCards(game) {
  const cards = new Map();
  const snapshot = game.snapshots?.at(-1) || {};
  const rows = [
    ...(game.deck || []),
    ...(game.reduced_timeline || []),
    ...["known_hands", "battlefield", "graveyards"].flatMap((zone) =>
      Object.values(snapshot[zone] || {}).flat()
    ),
    ...(snapshot.exile || []),
    ...(snapshot.stack || []),
  ];
  for (const row of rows) {
    const name = row.card_name;
    if (!name) continue;
    const key = aiCardNameKey(name);
    const arenaId = Number.isSafeInteger(row.card_id) && row.card_id > 0 ? row.card_id : null;
    const current = cards.get(key);
    if (current?.arenaId && arenaId && current.arenaId !== arenaId) continue;
    cards.set(key, {
      name: current?.name || name,
      arenaId: current?.arenaId || arenaId,
      typeLine: current?.typeLine || row.card_type_line,
      manaCost: current?.manaCost || row.mana_cost,
      oracleText: current?.oracleText || row.oracle_text,
    });
  }
  return cards;
}

function aiCardNameKey(name) {
  return name.replaceAll("’", "'").toLowerCase();
}

function markAIReportCardNames(article, game) {
  const cards = aiReportCards(game);
  if (!cards.size) return;
  const names = [...cards.keys()].sort((a, b) => b.length - a.length)
    .map((name) => name.replace(/[.*+?^$(){}|[\]\\]/g, "\\$&").replaceAll("'", "['’]"));
  // ASCII boundaries let an English card name sit directly beside Chinese prose.
  const pattern = new RegExp("(?<![A-Za-z0-9])(?:" + names.join("|") + ")(?![A-Za-z0-9])", "gi");
  const walker = document.createTreeWalker(article, NodeFilter.SHOW_TEXT);
  const textNodes = [];
  while (walker.nextNode()) textNodes.push(walker.currentNode);
  for (const node of textNodes) {
    if (node.parentElement.closest("a, code, pre")) continue;
    const text = node.textContent;
    const matches = [...text.matchAll(pattern)];
    if (!matches.length) continue;
    const fragment = document.createDocumentFragment();
    let start = 0;
    for (const match of matches) {
      const card = cards.get(aiCardNameKey(match[0]));
      fragment.append(text.slice(start, match.index));
      const name = document.createElement("span");
      name.className = "ai-card-name";
      name.tabIndex = 0;
      name.textContent = match[0];
      name.dataset.cardName = card.name;
      if (card.arenaId) name.dataset.arenaId = card.arenaId;
      aiReportCardDetails.set(name, card);
      fragment.append(name);
      start = match.index + match[0].length;
    }
    fragment.append(text.slice(start));
    node.replaceWith(fragment);
  }
}

const aiReportCardDetails = new WeakMap();
let aiCardPreviewAnchor = null;
let aiCardPreviewTimer = null;

function hideAIReportCardPreview() {
  clearTimeout(aiCardPreviewTimer);
  aiCardPreviewAnchor = null;
  els.aiCardPreview.hidden = true;
  els.aiCardPreview.replaceChildren();
}

function queueAIReportCardPreview(anchor) {
  if (anchor === aiCardPreviewAnchor) return;
  hideAIReportCardPreview();
  aiCardPreviewAnchor = anchor;
  aiCardPreviewTimer = setTimeout(() => {
    const card = aiReportCardDetails.get(anchor);
    if (!card) return;
    const preview = els.aiCardPreview;
    const header = document.createElement("div");
    header.className = "ai-card-preview-header";
    const title = document.createElement("strong");
    title.textContent = card.name;
    header.append(title);
    if (card.manaCost) {
      const cost = document.createElement("span");
      cost.className = "ai-card-cost";
      appendAIReportCardText(cost, card.manaCost);
      header.append(cost);
    }
    preview.append(header);

    const art = document.createElement("div");
    art.className = "ai-card-art";
    art.textContent = t(card.arenaId ? "review.ai_card_loading" : "review.ai_card_unavailable");
    preview.append(art);
    const details = document.createElement("div");
    details.className = "ai-card-preview-details";
    if (card.typeLine) {
      const typeLine = document.createElement("strong");
      typeLine.textContent = card.typeLine;
      details.append(typeLine);
    }
    if (card.oracleText) {
      const rules = document.createElement("div");
      appendAIReportCardText(rules, card.oracleText);
      details.append(rules);
    }
    if (details.hasChildNodes()) preview.append(details);
    preview.hidden = false;
    positionAIReportCardPreview(anchor, preview);

    if (!card.arenaId) return;
    const image = new Image();
    image.alt = card.name;
    image.onload = () => art.replaceChildren(image);
    image.onerror = () => {
      art.textContent = t("review.ai_card_unavailable");
    };
    image.src = "/api/card-art/" + card.arenaId + ".jpg";
  }, 100);
}

function appendAIReportCardText(container, text) {
  const normalized = text.replace(/\{(o[^{}]+)\}/g, "$1")
    .replace(/o(?:\(([0-9A-Z/]+)\)|([WUBRGCTQSXYZP]|[0-9]+))/g, (_, hybrid, single) =>
      "{" + (hybrid || single) + "}"
    );
  let start = 0;
  for (const symbol of normalized.matchAll(/\{([0-9A-Z/]+)\}/g)) {
    container.append(normalized.slice(start, symbol.index));
    const badge = document.createElement("span");
    badge.className = "ai-card-symbol";
    badge.dataset.symbol = symbol[1];
    badge.textContent = symbol[1] === "T" ? "↷" : symbol[1];
    if (symbol[1] === "T") badge.title = t("review.ai_card_tap");
    container.append(badge);
    start = symbol.index + symbol[0].length;
  }
  container.append(normalized.slice(start));
}

function positionAIReportCardPreview(anchor, preview) {
  const rect = anchor.getBoundingClientRect();
  const gap = 10;
  const maxLeft = Math.max(gap, window.innerWidth - preview.offsetWidth - gap);
  const maxTop = Math.max(gap, window.innerHeight - preview.offsetHeight - gap);
  let left = rect.right + gap;
  let top = rect.top;
  if (left > maxLeft) {
    left = rect.left - preview.offsetWidth - gap;
    if (left < gap) {
      left = rect.left;
      top = rect.bottom + gap <= maxTop ? rect.bottom + gap : rect.top - preview.offsetHeight - gap;
    }
  }
  preview.style.left = Math.min(Math.max(gap, left), maxLeft) + "px";
  preview.style.top = Math.min(Math.max(gap, top), maxTop) + "px";
}

function handleAIReportCardPreview(event) {
  const anchor = event.target.closest(".ai-card-name");
  if (!anchor || anchor.contains(event.relatedTarget)) return;
  if (event.type === "pointerover" || event.type === "focusin") {
    queueAIReportCardPreview(anchor);
  } else if (anchor === aiCardPreviewAnchor) {
    hideAIReportCardPreview();
  }
}

for (const type of ["pointerover", "pointerout", "focusin", "focusout"]) {
  els.aiAnalysisResult.addEventListener(type, handleAIReportCardPreview);
}
window.addEventListener("resize", hideAIReportCardPreview);
window.addEventListener("scroll", () => {
  const anchor = aiCardPreviewAnchor;
  if (!anchor) return;
  const rect = anchor.getBoundingClientRect();
  if (anchor === document.activeElement && rect.bottom > 0 && rect.top < window.innerHeight) {
    if (!els.aiCardPreview.hidden) positionAIReportCardPreview(anchor, els.aiCardPreview);
  } else {
    hideAIReportCardPreview();
  }
}, {capture: true, passive: true});
els.aiAnalysisResult.addEventListener("keydown", (event) => {
  if (event.key === "Escape") hideAIReportCardPreview();
});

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
  rows.push(["已解析对局", `${game.max_turn || 0} 回合， ${counts.snapshots || 0} 个场面快照， ${counts.timeline_events || 0} 个时间线事件`]);
  rows.push(["我方牌表", game.deck_card_count ? `${game.deck_card_count} 张牌` : "未还原"]);
  if (artifacts.length) {
    const decks = artifacts[0].parsed_payload?.summary?.deck_names || [];
    const status = artifacts[0].parsed_payload?.corroboration?.status || "attached";
    rows.push([t("export.untapped"), `${labelZh(status)}${decks.length ? ` (${decks.join(", ")})` : ""}`]);
  } else {
    rows.push([t("export.untapped"), "未关联"]);
  }
  if (meta) {
    const deckCount = (state.meta.status?.deck_count) ?? (meta.decklists || []).length;
    rows.push(["环境参考", `${meta.source_name || "环境数据"}, ${deckCount} 份牌表${metaMatch ? `，最接近： ${metaMatch.name}` : ""}`]);
  } else {
    rows.push(["环境参考", "暂无，可在设置中刷新"]);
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
    els.downloadReplayLink.innerHTML = "这局尚未关联 Untapped 回放。";
    return;
  }
  els.downloadReplayLink.classList.remove("empty");
  els.downloadReplayLink.innerHTML = `
    <div>
      <strong>对局回放</strong>
      <span>${escapeHtml(replaySourceLabel(replayArtifacts[0]))}</span>
    </div>
    <div class="replay-link-list">
      ${replayArtifacts.map((artifact, index) => `
        <a href="${escapeHtml(artifact.source_url)}" target="_blank" rel="noreferrer">
          ${replayArtifacts.length > 1 ? `回放 ${index + 1}` : "打开 Untapped 回放"}
        </a>
      `).join("")}
    </div>
  `;
}

function replaySourceLabel(artifact) {
  if (artifact.source_type === "untapped_companion_local_log") {
    return "从本地 Untapped Companion 日志自动找到。";
  }
  return "通过粘贴的 Untapped 链接关联。";
}

function renderUntappedReplayHelper(payload) {
  const game = payload.game || {};
  const deckHints = (payload.deck || [])
    .map((entry) => entry.card_name || entry.label || "")
    .filter(Boolean)
    .slice(0, 8);
  const opponentHints = opponentCardHints(payload).slice(0, 8);
  const timeHint = game.last_timestamp || game.first_timestamp || "时间未知";
  const rows = [
    ["最近记录", timeHint],
    ["对局 ID", game.match_id || "未知"],
    ["队列", queueLabel(game)],
    ["结果", labelZh(game.result || "unknown")],
    [t("review.turn_label"), game.max_turn || "未知"],
  ];
  els.untappedReplayHelper.innerHTML = `
    <strong>回放匹配</strong>
    <dl class="hint-grid">
      ${rows.map(([label, value]) => `
        <div><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd></div>
      `).join("")}
    </dl>
    <small>我方牌表： ${deckHints.length ? deckHints.map((name) => escapeHtml(name)).join(", ") : "未还原牌表"}</small>
    <small>对手卡牌： ${opponentHints.length ? opponentHints.map((name) => escapeHtml(name)).join(", ") : "场面快照中没有对手已公开的卡牌"}</small>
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
      ${escapeHtml(turnLabel(snapshot.turn))} ${escapeHtml(labelZh(snapshot.phase))} ${escapeHtml(labelZh(snapshot.step))}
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
    els.snapshotView.innerHTML = '<div class="empty">未找到场面快照。</div>';
    return;
  }
  const life = Object.entries(snapshot.life_totals)
    .map(([seat, value]) => `<span>${seatLabel(seat, game)}: ${value}</span>`)
    .join("");
  const hands = Object.entries(snapshot.hand_counts)
    .map(([seat, value]) => `<span>${seatLabel(seat, game)} 手牌： ${value}</span>`)
    .join("");
  els.snapshotView.innerHTML = `
    <div class="stat-line">${life}${hands}</div>
    ${zoneGroup("战场", snapshot.battlefield, game)}
    ${zoneGroup("已知手牌", snapshot.known_hands, game)}
    ${zoneGroup("坟场", snapshot.graveyards, game)}
    ${flatZone("堆叠", snapshot.stack)}
    ${flatZone("放逐区", snapshot.exile)}
  `;
}

function zoneGroup(title, groups, game) {
  const entries = Object.entries(groups || {});
  if (!entries.length) return `<div class="zone"><h3>${title}</h3><p class="muted">无</p></div>`;
  return `<div class="zone"><h3>${title}</h3>${entries.map(([seat, cards]) => `
    <div class="seat-group">
      <div class="seat-name">${seatLabel(seat, game)}</div>
      <div class="cards">${cards.map(cardPill).join("") || '<span class="muted">无</span>'}</div>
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
    <h3>关键时刻</h3>
    <ol class="pivots">${analysis.pivotal_moments.map((pivot) => `
      <li>
        <strong>${turnLabel(pivot.turn)} ${escapeHtml(labelZh(pivot.category))}</strong>
        <span>${escapeHtml(pivot.summary)}</span>
        <small>评分 ${pivot.score}, ${escapeHtml(labelZh(pivot.confidence))}</small>
        ${evidenceDetails(pivot.evidence)}
      </li>
    `).join("")}</ol>
  `;
}

function renderLogStats(stats) {
  if (!stats || !Array.isArray(stats.seats)) return "";
  const rows = stats.seats.map((seat) => `
    <div class="log-stat-row">
      <strong>${escapeHtml(labelZh(seat.label || `座位 ${seat.seat_id}`))}</strong>
      <span>${escapeHtml(`${seat.cards_drawn || 0} 次抓牌`)}</span>
      <span>${escapeHtml(`${seat.spells_cast || 0} 次施法`)}</span>
      <span>${escapeHtml(`${seat.lands_played || 0} 次下地`)}</span>
      <span>${escapeHtml(`${seat.mulligan_choices || 0} 次调度`)}</span>
      <span>${escapeHtml(`生命 ${emptyStat(seat.first_life_total)} -> ${emptyStat(seat.last_life_total)}`)}</span>
    </div>
  `).join("");
  const limitations = Array.isArray(stats.limitations)
    ? stats.limitations.map((item) => `<small>${escapeHtml(item)}</small>`).join("")
    : "";
  return `
    <h3>日志中的对局统计</h3>
    <div class="log-stats">
      ${(stats.first_active_label || stats.winner_label) ? `
        <div class="log-stat-row summary">
          ${stats.first_active_label ? `<span>先手： ${escapeHtml(labelZh(stats.first_active_label))}</span>` : ""}
          ${stats.winner_label ? `<span>胜者： ${escapeHtml(labelZh(stats.winner_label))}</span>` : ""}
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
    `${evidence.reduced_timeline_events || 0} 个归纳事件`,
    `${evidence.snapshots || 0} 个快照`,
    `${evidence.combat_events || 0} 个战斗事件`,
    `${evidence.combat_snapshot_cards || 0} 张带战斗标记的牌`,
    `${evidence.damage_assignment_cards || 0} 张含伤害分配的牌`,
  ];
  const warnings = evidence.warnings || [];
  return `
    <h3>解析证据覆盖</h3>
    <div class="parser-evidence">
      <strong>${escapeHtml(labelZh(evidence.coverage_level || "unknown"))} 覆盖</strong>
      <span>${counts.map((item) => escapeHtml(item)).join(" | ")}</span>
      ${warnings.length ? `<ul>${warnings.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>` : '<p class="muted">暂无解析证据警告。</p>'}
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
        <strong>已关联： ${escapeHtml(labelZh(artifact.source_type || "外部回放"))}</strong>
        <span>${escapeHtml(labelZh(corroboration.status || "未检查"))} (${escapeHtml(labelZh(artifact.confidence || "unknown"))})</span>
        <small>${escapeHtml(artifact.source_url || "")}</small>
        <small>${summary.log_characters || 0} 个回放日志字符， ${summary.deck_count || 0} 份牌表数据</small>
        ${deckNames.length ? `<small>牌表： ${deckNames.map((name) => escapeHtml(name)).join(", ")}</small>` : ""}
        ${replayDiagnosticsBlock(schema, parseDiagnostics)}
        ${notes.length ? `<ul>${notes.map((note) => `<li>${escapeHtml(note)}</li>`).join("")}</ul>` : ""}
        ${comparisonBlock("两边均已确认", comparison.confirmed_by_both)}
        ${comparisonBlock("仅 Arena 日志", comparison.arena_log_only)}
        ${comparisonBlock("仅 Untapped 回放", comparison.untapped_replay_only)}
        ${comparisonBlock("证据冲突", comparison.conflicts)}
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
      <summary>回放导入诊断</summary>
      <small>格式： ${escapeHtml(schema.schema_name || "未知")} (${schema.valid ? "有效" : "未验证"})</small>
      <small>解析器： ${escapeHtml(labelZh(parseDiagnostics.status || "unknown"))} | ${parseDiagnostics.game_count || 0} 局对局, ${parseDiagnostics.json_entries || 0} 个 JSON 事件</small>
      ${matchIds.length ? `<small>回放对局 ID： ${matchIds.map((item) => escapeHtml(item)).join(", ")}</small>` : ""}
      ${payloadKeys.length ? `<small>数据字段： ${payloadKeys.map((item) => escapeHtml(item)).join(", ")}</small>` : ""}
      ${missingOptional.length ? `<small>缺少的可选字段： ${missingOptional.map((item) => escapeHtml(item)).join(", ")}</small>` : ""}
      ${warnings.length ? `<ul>${warnings.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>` : '<p class="muted">回放导入无警告。</p>'}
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
      <summary>证据</summary>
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
    els.timelineView.innerHTML = '<div class="empty">未找到归纳后的时间线事件。</div>';
    return;
  }
  state.selectedTimelineEventKey = null;
  els.timelineView.innerHTML = events.map((event, index) => {
    const snapshotIndex = snapshotIndexForEvent(event);
    const eventKey = `${event.entry_index}-${index}`;
    const ariaLabel = t("review.timeline_jump", {turn: turnLabel(event.turn), kind: labelZh(event.kind), summary: event.summary});
    return `
    <button type="button"
      class="timeline-event ${classToken(event.kind)}"
      data-event-key="${escapeHtml(eventKey)}"
      data-snapshot-index="${escapeHtml(snapshotIndex)}"
      aria-label="${escapeHtml(ariaLabel)}">
      <div class="event-time">${turnLabel(event.turn)}</div>
      <div class="event-body">
        <strong>${escapeHtml(labelZh(event.kind))}</strong>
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
  state.selectedGame = null;
  els.gameTitle.textContent = t("review.no_game");
  els.gameMeta.textContent = "";
  els.snapshotSelect.innerHTML = "";
  els.snapshotSelect.disabled = true;
  els.snapshotView.innerHTML = `<div class="empty">${escapeHtml(message)}</div>`;
  els.analysisView.innerHTML = `<div class="empty">${escapeHtml(message)}</div>`;
  renderAIAnalysis();
  els.privacyPreview.innerHTML = "";
  if (els.downloadReplayLink) {
    els.downloadReplayLink.classList.add("empty");
    els.downloadReplayLink.textContent = t("export.replay_empty");
  }
  els.untappedReplayHelper.innerHTML = '<div class="empty">选择一局查看回放匹配线索。</div>';
  els.externalEvidenceView.innerHTML = "";
  els.timelineView.innerHTML = `<div class="empty">${escapeHtml(message)}</div>`;
  els.exportPacketButton.disabled = true;
  els.untappedImportButton.disabled = true;
  if (els.untappedAttachedBadge) els.untappedAttachedBadge.hidden = true;
  delete document.body.dataset.gameSelected;
}

loadDefaultPaths();
loadSavedReviews();
pollLiveImport();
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

.ai-analysis-card .pane-head { align-items: center; }
.ai-analysis-button { padding: 6px 12px; }
.ai-analysis-panel {
  display: grid;
  gap: 12px;
  min-width: 0;
}
#ai-analysis-panel[hidden] { display: none; }
#ai-analysis-title { margin: 0; }
.ai-analysis-result {
  overflow-wrap: anywhere;
  line-height: 1.7;
}
.ai-analysis-result:empty { display: none; }
.ai-analysis-result > :first-child { margin-top: 0; }
.ai-analysis-result > :last-child { margin-bottom: 0; }
.ai-analysis-result :is(h1, h2, h3, h4, h5, h6) {
  margin: 1.25em 0 .4em;
  font-size: 1.13em;
  line-height: 1.4;
  letter-spacing: normal;
}
.ai-analysis-result :is(p, ul, ol, blockquote, pre, .ai-markdown-table) { margin: .65em 0; }
.ai-analysis-result :is(ul, ol) { padding-inline-start: 1.5em; }
.ai-analysis-result li + li { margin-top: .25em; }
.ai-analysis-result a { color: var(--accent); text-decoration: underline; }
.ai-analysis-result blockquote {
  margin-inline: 0;
  padding-inline-start: .8em;
  border-inline-start: 2px solid var(--brand);
  color: var(--muted);
}
.ai-analysis-result :is(code, pre) { background: var(--panel-2); border-radius: 4px; }
.ai-analysis-result code { padding: .1em .3em; }
.ai-analysis-result pre { overflow: auto; padding: .7em .9em; }
.ai-analysis-result pre code { padding: 0; }
.ai-analysis-result .ai-markdown-table { overflow-x: auto; }
.ai-analysis-result table { width: 100%; border-collapse: collapse; }
.ai-analysis-result :is(th, td) { padding: .45em .6em; border: 1px solid var(--line); }
.ai-analysis-result th { text-align: start; background: var(--panel-2); }
.ai-card-name {
  color: var(--accent);
  text-decoration: underline dotted;
  text-underline-offset: 3px;
  cursor: help;
}
.ai-card-name:hover, .ai-card-name:focus-visible { text-decoration-style: solid; }
.ai-card-preview {
  position: fixed;
  z-index: 100;
  pointer-events: none;
  display: grid;
  width: min(270px, calc(100vw - 20px));
  max-height: calc(100dvh - 20px);
  overflow: hidden;
  border: 1px solid var(--line-2);
  border-radius: 12px;
  color: var(--text);
  background: var(--panel);
  font-size: 12px;
  box-shadow: var(--shadow);
}
.ai-card-preview[hidden] { display: none; }
.ai-card-preview-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 4px 8px;
  padding: 8px 10px;
  line-height: 1.3;
}
.ai-card-preview-header strong { font-size: 14px; }
.ai-card-cost { white-space: nowrap; }
.ai-card-art {
  display: grid;
  place-items: center;
  height: min(134px, 26dvh);
  background: var(--bg);
  color: var(--muted);
}
.ai-card-art img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: contain;
}
.ai-card-preview-details {
  display: grid;
  gap: 5px;
  padding: 8px 10px 10px;
  white-space: pre-line;
}
.ai-card-preview-details > strong { color: var(--muted); }
.ai-card-symbol {
  display: inline-block;
  min-width: 1.3em;
  margin-inline: .06em;
  padding-inline: .19em;
  border-radius: 999px;
  color: #171a21;
  background: #c4c2c8;
  font-size: .9em;
  font-weight: 700;
  text-align: center;
}
.ai-card-symbol[data-symbol="W"] { background: #f4ecc9; }
.ai-card-symbol[data-symbol="U"] { background: #b4dcf2; }
.ai-card-symbol[data-symbol="B"] { background: #bebabf; }
.ai-card-symbol[data-symbol="R"] { background: #f1afa0; }
.ai-card-symbol[data-symbol="G"] { background: #afd2b4; }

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
  .hero { flex-direction: column; align-items: flex-start; }
  .topbar { align-items: stretch; flex-direction: column; }
  .snapshot-control { width: 100%; }
  .snapshot-control select { flex: 1; min-width: 0; }
}

@media (max-width: 560px) {
  .dashboard-metrics { grid-template-columns: 1fr; }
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
.match-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, .95fr) 5em 5em auto;
  align-items: center;
  gap: 12px;
  padding: 13px 16px;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--panel-2);
  color: var(--text);
  text-align: left;
}
.match-row:hover, .match-row:focus-visible { border-color: var(--brand); background: var(--panel-3); }
.match-time { font-variant-numeric: tabular-nums; }
.match-queue, .match-turns { color: var(--muted); }
.match-result { font-weight: 700; }
.match-result.won { color: var(--accent); }
.match-result.lost { color: var(--danger); }
.match-arrow { color: var(--muted); font-size: 22px; line-height: 1; }
.match-pagination { display: flex; align-items: center; justify-content: center; gap: 12px; margin-top: 12px; }
.match-pagination[hidden] { display: none; }
#log-history { margin-top: 14px; }
#log-history summary { cursor: pointer; margin-bottom: 8px; }
#log-history input { margin-bottom: 8px; }
@media (max-width: 620px) {
  .match-row { grid-template-columns: minmax(0, 1fr) auto auto; gap: 5px 12px; }
  .match-time { grid-row: 1; grid-column: 1; }
  .match-queue { grid-row: 2; grid-column: 1; }
  .match-result { grid-row: 1; grid-column: 2; }
  .match-turns { grid-row: 2; grid-column: 2; }
  .match-arrow { grid-row: span 2; grid-column: 3; }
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
          <h2>@@nav.settings@@</h2>
        </div>""",
        """        <div class="screen-head classic-settings-head">
          <h2>@@nav.settings@@</h2>
          <a class="classic-modern-link" href="/" title="@@nav.modern_title@@">@@nav.modern@@</a>
        </div>""",
    )
)
APP_JS = DEFAULT_LOCALE.browser_script() + APP_JS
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
          <span class="brand-kicker">@@app.subtitle@@</span>
          <h1>Replay Coach</h1>
        </div>
      </div>""",
    )
    .replace(
        """        <div class="screen-head">
          <h2>@@nav.settings@@</h2>
        </div>""",
        """        <div class="screen-head settings-head">
          <h2>@@nav.settings@@</h2>
          <a class="classic-ui-link" href="/classic" title="@@nav.classic_title@@">@@nav.classic@@</a>
        </div>""",
    )
    .replace(
        '<body data-workflow-view="dashboard">',
        '<body data-workflow-view="dashboard">\n'
        '  <a class="skip-link" href="#main-stage">@@app.skip@@</a>',
    )
    .replace('<aside class="sidebar">', '<header class="sidebar">')
    .replace('    </aside>\n\n    <section class="stage">', '    </header>\n\n    <section class="stage">')
    .replace('<section class="stage">', '<section id="main-stage" class="stage">')
    .replace('id="setup-status" class="setup-status"', 'id="setup-status" class="setup-status" aria-live="polite"')
    .replace('id="import-meta" class="meta"', 'id="import-meta" class="meta" aria-live="polite"')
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

for (const button of document.querySelectorAll(".workflow-step")) {
  button.addEventListener("click", syncModernNavigationState);
}
syncModernNavigationState();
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
.screen-head h2 { font-size: clamp(25px, 2.4vw, 35px); letter-spacing: -0.04em; }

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
.packet-breakdown > div {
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
    grid-template-areas:
      "ai board"
      "analysis board"
      "timeline board";
    align-items: start;
    gap: 20px;
  }
  .review-main > .ai-analysis-card { grid-area: ai; }
  .review-main > .review-analysis-card { grid-area: analysis; }
  .review-main > .timeline-panel { grid-area: timeline; }
  .review-main > .review-board-card {
    grid-area: board;
    position: sticky;
    top: 91px;
    max-height: calc(100vh - 116px);
    overflow: auto;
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

.settings-head { display: flex; align-items: center; justify-content: space-between; gap: 18px; padding: 0 2px 2px; }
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
