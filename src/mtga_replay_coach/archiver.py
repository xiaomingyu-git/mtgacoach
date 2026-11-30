from __future__ import annotations

import gzip
import hashlib
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mtga_replay_coach.paths import DEFAULT_ARCHIVE_DIR, app_relative_path, resolve_app_path


LOG_COMPRESSION = "gzip"
LOG_ARCHIVE_SUFFIX = ".log.gz"


def archive_log_file(
    path: str | Path,
    archive_dir: str | Path = DEFAULT_ARCHIVE_DIR,
    session_label: str | None = None,
    ingested_import_id: str | None = None,
) -> dict[str, Any]:
    source = Path(path)
    stat_before = source.stat()
    captured_at = _utc_now()
    archive_root = Path(archive_dir)
    archive_root.mkdir(parents=True, exist_ok=True)
    partial_path = archive_root / f".capture-{secrets.token_hex(10)}.log.gz.partial"
    digest = hashlib.sha256()
    captured_size = 0
    source_stat_after = stat_before
    try:
        with source.open("rb") as source_handle, partial_path.open("xb") as raw_target:
            with gzip.GzipFile(
                filename="",
                mode="wb",
                compresslevel=6,
                fileobj=raw_target,
                mtime=0,
            ) as compressed_target:
                for chunk in iter(lambda: source_handle.read(1024 * 1024), b""):
                    digest.update(chunk)
                    captured_size += len(chunk)
                    compressed_target.write(chunk)
            raw_target.flush()
            os.fsync(raw_target.fileno())
            source_stat_after = os.fstat(source_handle.fileno())
    except Exception:
        partial_path.unlink(missing_ok=True)
        raise

    sha256 = digest.hexdigest()
    archive_id = _archive_id(source, sha256)
    content_path = archive_root / f"{archive_id}{LOG_ARCHIVE_SUFFIX}"
    if content_path.exists():
        if _archive_digest(content_path) == (sha256, captured_size):
            partial_path.unlink(missing_ok=True)
        else:
            quarantine = content_path.with_name(
                f"{content_path.name}.corrupt-{secrets.token_hex(6)}"
            )
            content_path.replace(quarantine)
            partial_path.replace(content_path)
    else:
        partial_path.replace(content_path)

    if _archive_digest(content_path) != (sha256, captured_size):
        raise OSError(f"Archived log verification failed: {content_path}")
    return {
        "archive_id": archive_id,
        "source_path": str(source),
        "captured_at": captured_at,
        "file_size": captured_size,
        "modified_time_ns": source_stat_after.st_mtime_ns,
        "sha256": sha256,
        "content_path": app_relative_path(content_path),
        "compression": LOG_COMPRESSION,
        "uncompressed_size": captured_size,
        "capture_version": 2,
        "source_size_at_open": stat_before.st_size,
        "source_size_after_capture": source_stat_after.st_size,
        "source_modified_time_ns_at_open": stat_before.st_mtime_ns,
        "source_modified_time_ns_after_capture": source_stat_after.st_mtime_ns,
        "capture_consistent": captured_size == source_stat_after.st_size,
        "session_label": session_label,
        "ingested_import_id": ingested_import_id,
    }


def read_archived_log_text(archive: dict[str, Any]) -> str:
    path = resolve_app_path(str(archive["content_path"]))
    compression = str(archive.get("compression") or "").lower()
    if compression == LOG_COMPRESSION or path.name.endswith(".gz"):
        raw = gzip.decompress(path.read_bytes())
    else:
        raw = path.read_bytes()
    expected_sha = str(archive.get("sha256") or "")
    if expected_sha:
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != expected_sha:
            raise OSError(f"Archived log checksum mismatch: {path}")
    return raw.decode("utf-8", errors="replace")


def archive_existing_logs(
    paths: list[str | Path],
    archive_dir: str | Path = DEFAULT_ARCHIVE_DIR,
    session_label: str | None = None,
    ingested_import_id: str | None = None,
) -> list[dict[str, Any]]:
    archives = []
    for path in paths:
        source = Path(path)
        if not source.exists():
            continue
        archives.append(
            archive_log_file(
                source,
                archive_dir=archive_dir,
                session_label=session_label,
                ingested_import_id=ingested_import_id,
            )
        )
    return archives


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _archive_digest(path: Path) -> tuple[str, int] | None:
    digest = hashlib.sha256()
    size = 0
    try:
        with gzip.open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
    except (OSError, EOFError, gzip.BadGzipFile):
        return None
    return digest.hexdigest(), size


def _archive_id(path: Path, sha256: str) -> str:
    source_hash = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:10]
    return f"{sha256[:16]}-{source_hash}"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
