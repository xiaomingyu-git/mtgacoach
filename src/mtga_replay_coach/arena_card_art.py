from __future__ import annotations

import json
import logging
import re
import sqlite3
import warnings
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from importlib import import_module
from io import BytesIO
from pathlib import Path
from threading import Lock, Thread
from time import monotonic
from types import ModuleType

from mtga_replay_coach.card_catalog import default_arena_card_database_paths
from mtga_replay_coach.log_parser import default_log_paths


_MANIFEST_NAME = re.compile(r"Manifest_[a-f0-9]{32}\.mtga", re.IGNORECASE)
_ART_BUNDLE_NAME = re.compile(r"([0-9]+)_CardArt_[a-f0-9-]+\.mtga", re.IGNORECASE)
_ENGINE_VERSION = re.compile(rb"[0-9]{1,4}\.[0-9]+\.[0-9]+[abfp][0-9]+")
_logger = logging.getLogger(__name__)
_decoder_lock = Lock()


@dataclass(frozen=True)
class _InstallIndex:
    download_root: Path
    engine_version: str | None
    art_by_card: dict[int, int]
    bundles: dict[int, str]


@dataclass(frozen=True)
class _ArtBundle:
    path: Path
    art_id: int
    modified_ns: int
    size: int
    engine_version: str | None


class ArenaCardArt:
    """Resolve a printing's downloaded illustration without contacting Arena or the network."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._index: _InstallIndex | None = None
        self._sources: tuple[Path, int, Path, int] | None = None
        self._next_scan = 0.0

    def warm_up(self) -> None:
        Thread(target=self._prepare, daemon=True, name="replaycoach-arena-art").start()

    def _prepare(self) -> None:
        with self._lock:
            index = self._current_index()
        if index is not None:
            _decoder()

    def image(self, arena_id: int) -> bytes | None:
        with self._lock:
            index = self._current_index()
        if index is None:
            return None
        art_id = index.art_by_card.get(arena_id)
        filename = index.bundles.get(art_id) if art_id is not None else None
        if art_id is None or filename is None:
            return None
        directory = index.download_root / "AssetBundle"
        try:
            path = (directory / filename).resolve(strict=True)
            if path.parent != directory.resolve() or not path.is_file():
                return None
            info = path.stat()
        except OSError:
            return None
        return _decode_bundle(_ArtBundle(path, art_id, info.st_mtime_ns, info.st_size, index.engine_version))

    def _current_index(self) -> _InstallIndex | None:
        now = monotonic()
        if now < self._next_scan:
            return self._index
        self._next_scan = now + 5
        for database in default_arena_card_database_paths():
            root = database.parent.parent
            try:
                manifests = (
                    (path.stat().st_mtime_ns, path)
                    for path in root.glob("Manifest_*.mtga")
                    if _MANIFEST_NAME.fullmatch(path.name)
                )
                manifest_info = max(manifests, default=None)
                if manifest_info is None:
                    continue
                manifest_mtime, manifest = manifest_info
                sources = (database, database.stat().st_mtime_ns, manifest, manifest_mtime)
                if sources != self._sources:
                    self._index = _load_index(root, database, manifest)
                    self._sources = sources
                return self._index
            except (OSError, ValueError, sqlite3.Error):
                _logger.debug("Unable to read the Arena artwork index", exc_info=True)
        self._index = None
        self._sources = None
        return None


def _load_index(root: Path, database: Path, manifest: Path) -> _InstallIndex:
    with manifest.open(encoding="utf-8-sig") as source:
        payload = json.load(source)
    assets = payload.get("Assets") if isinstance(payload, dict) else None
    if not isinstance(assets, list):
        raise ValueError("Arena asset manifest has no Assets list")
    bundles: dict[int, str] = {}
    for asset in assets:
        filename = asset.get("Name") if isinstance(asset, dict) else None
        match = _ART_BUNDLE_NAME.fullmatch(filename) if isinstance(filename, str) else None
        if match:
            bundles[int(match[1])] = filename
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        art_by_card = dict(connection.execute("SELECT GrpId, ArtId FROM Cards WHERE ArtId > 0"))
    return _InstallIndex(root, _engine_version(root), art_by_card, bundles)


def _engine_version(download_root: Path) -> str | None:
    data_dir = download_root.parent
    mac_data = data_dir.parent / "MTGA.app/Contents/Resources/Data"
    for path in (data_dir / "globalgamemanagers", mac_data / "globalgamemanagers", *default_log_paths()):
        try:
            with path.open("rb") as source:
                match = _ENGINE_VERSION.search(source.read(4096))
        except OSError:
            continue
        if match:
            return match[0].decode("ascii")
    return None


@lru_cache(maxsize=128)
def _decode_bundle(bundle: _ArtBundle) -> bytes | None:
    decoder = _decoder()
    if decoder is None:
        return None
    UnityPy, fallback_warning = decoder

    # UnityPy keeps its fallback version in module settings. Keep local decodes
    # serialized so concurrent requests cannot change each other's version.
    with _decoder_lock, warnings.catch_warnings():
        previous_version = UnityPy.config.FALLBACK_UNITY_VERSION
        UnityPy.config.FALLBACK_UNITY_VERSION = bundle.engine_version
        warnings.simplefilter("ignore", fallback_warning)
        try:
            expected_name = f"{bundle.art_id:06d}_AIF"
            for obj in UnityPy.load(str(bundle.path)).objects:
                if obj.type.name != "Texture2D":
                    continue
                texture = obj.parse_as_object()
                if texture.m_Name.casefold() == expected_name.casefold():
                    image = texture.image.convert("RGB")
                    image.thumbnail((512, 512))
                    output = BytesIO()
                    image.save(output, format="JPEG", quality=85)
                    return output.getvalue()
        except Exception:
            _logger.debug("Unable to decode Arena artwork", exc_info=True)
        finally:
            UnityPy.config.FALLBACK_UNITY_VERSION = previous_version
    return None


@lru_cache(maxsize=1)
def _decoder() -> tuple[ModuleType, type[Warning]] | None:
    try:
        import UnityPy
        from UnityPy.exceptions import UnityVersionFallbackWarning

        # Texture2D.image imports the converters on its first access.
        import_module("UnityPy.export.Texture2DConverter")
    except (ImportError, OSError):
        _logger.debug("Arena artwork decoder is unavailable", exc_info=True)
        return None
    return UnityPy, UnityVersionFallbackWarning
