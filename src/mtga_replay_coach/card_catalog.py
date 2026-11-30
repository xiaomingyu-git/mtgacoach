from __future__ import annotations

import bz2
import gzip
import json
import lzma
import re
import sqlite3
import urllib.request
import zipfile
from dataclasses import asdict, dataclass, field
from io import BytesIO, TextIOWrapper
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse


COMPACT_SCHEMA = "mtga-replay-coach-card-db-v1"
DEFAULT_STANDARD_MTGJSON_URL = "https://mtgjson.com/api/v5/Standard.json.gz"


class CardCatalogError(ValueError):
    pass


@dataclass(frozen=True)
class CardRecord:
    arena_id: int
    name: str
    type_line: str | None = None
    oracle_text: str | None = None
    mana_cost: str | None = None
    mana_value: float | None = None
    colors: tuple[str, ...] = ()
    legalities: dict[str, str] = field(default_factory=dict)
    scryfall_id: str | None = None
    scryfall_oracle_id: str | None = None
    set_code: str | None = None
    collector_number: str | None = None

    @property
    def standard_legal(self) -> bool:
        return self.legalities.get("standard", "").lower() == "legal"


class CardCatalog:
    def __init__(self, records: Iterable[CardRecord] = ()) -> None:
        self._by_arena_id: dict[int, CardRecord] = {}
        for record in records:
            self._by_arena_id.setdefault(record.arena_id, record)

    def __len__(self) -> int:
        return len(self._by_arena_id)

    def lookup(self, arena_id: int | None) -> CardRecord | None:
        if arena_id is None:
            return None
        return self._by_arena_id.get(arena_id)

    def records(self) -> list[CardRecord]:
        return [self._by_arena_id[key] for key in sorted(self._by_arena_id)]

    def to_compact_payload(self, source: str | None = None) -> dict[str, Any]:
        return {
            "meta": {
                "schema": COMPACT_SCHEMA,
                "source": source,
                "record_count": len(self),
            },
            "cards": [_compact_card_record(record) for record in self.records()],
        }

    def write_compact(self, path: str | Path, source: str | None = None) -> None:
        payload = self.to_compact_payload(source=source)
        output_path = Path(path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    @classmethod
    def from_records(cls, records: Iterable[CardRecord]) -> CardCatalog:
        return cls(records)

    @classmethod
    def from_source(cls, source: str | Path) -> CardCatalog:
        if not _is_url(str(source)):
            path = Path(source)
            if _is_sqlite_path(path):
                return cls.from_arena_sqlite(path)
        payload = _load_json_source(source)
        return cls.from_payload(payload)

    @classmethod
    def from_payload(cls, payload: Any) -> CardCatalog:
        if not isinstance(payload, dict):
            raise CardCatalogError("Card catalog source must contain a JSON object.")
        if _is_compact_payload(payload):
            return cls.from_compact_payload(payload)
        return cls.from_mtgjson_payload(payload)

    @classmethod
    def from_compact_payload(cls, payload: dict[str, Any]) -> CardCatalog:
        cards = payload.get("cards")
        if not isinstance(cards, list):
            raise CardCatalogError("Compact card catalog is missing a cards list.")
        records: list[CardRecord] = []
        for item in cards:
            record = _record_from_compact_item(item)
            if record is not None:
                records.append(record)
        return cls(records)

    @classmethod
    def from_mtgjson_payload(cls, payload: dict[str, Any]) -> CardCatalog:
        records = [
            record
            for card, set_code in _iter_mtgjson_cards(payload)
            if (record := _record_from_mtgjson_card(card, set_code)) is not None
        ]
        if not records:
            raise CardCatalogError("No MTGJSON cards with mtgArenaId were found.")
        return cls(records)

    @classmethod
    def from_arena_sqlite(cls, path: str | Path) -> CardCatalog:
        records: list[CardRecord] = []
        connection = sqlite3.connect(Path(path))
        connection.row_factory = sqlite3.Row
        try:
            for row in connection.execute(
                """
                SELECT
                    GrpId,
                    TitleId,
                    TypeTextId,
                    SubtypeTextId,
                    AbilityIds,
                    OldSchoolManaText,
                    ExpansionCode,
                    CollectorNumber,
                    Colors
                FROM Cards
                """
            ):
                record = _record_from_arena_card_row(connection, row)
                if record is not None:
                    records.append(record)
        finally:
            connection.close()
        if not records:
            raise CardCatalogError("No Arena cards were found in the SQLite database.")
        return cls(records)


def default_arena_card_database_paths() -> list[Path]:
    candidates = [
        Path("C:/Program Files (x86)/Steam/steamapps/common/MTGA/MTGA_Data/Downloads/Raw"),
        Path("C:/Program Files/Steam/steamapps/common/MTGA/MTGA_Data/Downloads/Raw"),
        Path("C:/Program Files/Epic Games/MTGA/MTGA_Data/Downloads/Raw"),
        Path("C:/Program Files (x86)/Epic Games/MTGA/MTGA_Data/Downloads/Raw"),
        Path("C:/Program Files/Wizards of the Coast/MTGA/MTGA_Data/Downloads/Raw"),
        Path("C:/Program Files (x86)/Wizards of the Coast/MTGA/MTGA_Data/Downloads/Raw"),
    ]
    paths: list[Path] = []
    for directory in candidates:
        try:
            paths.extend(directory.glob("Raw_CardDatabase_*.mtga"))
        except OSError:
            continue
    return sorted(paths, key=_path_mtime, reverse=True)


def default_card_source() -> str:
    arena_paths = default_arena_card_database_paths()
    if arena_paths:
        return str(arena_paths[0])
    return DEFAULT_STANDARD_MTGJSON_URL


def _is_compact_payload(payload: dict[str, Any]) -> bool:
    meta = payload.get("meta")
    if isinstance(meta, dict) and meta.get("schema") == COMPACT_SCHEMA:
        return True
    cards = payload.get("cards")
    return (
        isinstance(cards, list)
        and bool(cards)
        and all(isinstance(item, dict) and "arena_id" in item for item in cards[:5])
    )


def _compact_card_record(record: CardRecord) -> dict[str, Any]:
    payload = asdict(record)
    payload["colors"] = list(record.colors)
    return {key: value for key, value in payload.items() if value not in (None, [], {})}


def _record_from_compact_item(item: Any) -> CardRecord | None:
    if not isinstance(item, dict):
        return None
    arena_id = _int_from_any(item.get("arena_id"))
    name = item.get("name")
    if arena_id is None or not isinstance(name, str) or not name:
        return None
    colors = item.get("colors")
    legalities = item.get("legalities")
    return CardRecord(
        arena_id=arena_id,
        name=name,
        type_line=_optional_str(item.get("type_line")),
        oracle_text=_optional_str(item.get("oracle_text")),
        mana_cost=_optional_str(item.get("mana_cost")),
        mana_value=_optional_float(item.get("mana_value")),
        colors=tuple(value for value in colors if isinstance(value, str))
        if isinstance(colors, list)
        else (),
        legalities={
            str(key): str(value)
            for key, value in legalities.items()
        }
        if isinstance(legalities, dict)
        else {},
        scryfall_id=_optional_str(item.get("scryfall_id")),
        scryfall_oracle_id=_optional_str(item.get("scryfall_oracle_id")),
        set_code=_optional_str(item.get("set_code")),
        collector_number=_optional_str(item.get("collector_number")),
    )


def _record_from_mtgjson_card(
    card: dict[str, Any],
    set_code: str | None,
) -> CardRecord | None:
    if card.get("language") not in (None, "English"):
        return None

    identifiers = card.get("identifiers")
    if not isinstance(identifiers, dict):
        return None
    arena_id = _int_from_any(identifiers.get("mtgArenaId"))
    name = card.get("name")
    if arena_id is None or not isinstance(name, str) or not name:
        return None

    legalities = card.get("legalities")
    colors = card.get("colors")
    return CardRecord(
        arena_id=arena_id,
        name=name,
        type_line=_optional_str(card.get("type")),
        oracle_text=_optional_str(card.get("text")),
        mana_cost=_optional_str(card.get("manaCost")),
        mana_value=_optional_float(card.get("manaValue")),
        colors=tuple(value for value in colors if isinstance(value, str))
        if isinstance(colors, list)
        else (),
        legalities={
            str(key).lower(): str(value)
            for key, value in legalities.items()
        }
        if isinstance(legalities, dict)
        else {},
        scryfall_id=_optional_str(identifiers.get("scryfallId")),
        scryfall_oracle_id=_optional_str(identifiers.get("scryfallOracleId")),
        set_code=_optional_str(card.get("setCode")) or set_code,
        collector_number=_optional_str(card.get("number")),
    )


def _record_from_arena_card_row(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
) -> CardRecord | None:
    arena_id = _int_from_any(row["GrpId"])
    if arena_id is None:
        return None
    name = _arena_localization(connection, row["TitleId"])
    if not name:
        return None
    oracle_text = _arena_ability_text(connection, row["AbilityIds"], name)
    return CardRecord(
        arena_id=arena_id,
        name=name,
        type_line=_arena_type_line(
            _arena_localization(connection, row["TypeTextId"]),
            _arena_localization(connection, row["SubtypeTextId"]),
        ),
        oracle_text=oracle_text,
        mana_cost=_arena_mana_text(row["OldSchoolManaText"]),
        colors=_arena_colors(row["Colors"]),
        set_code=_optional_str(row["ExpansionCode"]),
        collector_number=_optional_str(row["CollectorNumber"]),
    )


def _arena_localization(connection: sqlite3.Connection, loc_id: Any) -> str | None:
    loc_id = _int_from_any(loc_id)
    if loc_id in (None, 0):
        return None
    row = connection.execute(
        """
        SELECT Loc
        FROM Localizations_enUS
        WHERE LocId = ?
        ORDER BY Formatted
        LIMIT 1
        """,
        (loc_id,),
    ).fetchone()
    if row is None:
        return None
    return _optional_str(row["Loc"])


def _arena_ability_text(
    connection: sqlite3.Connection,
    ability_ids: Any,
    card_name: str,
) -> str | None:
    texts: list[str] = []
    seen: set[str] = set()
    for ability_id in _arena_ability_ids(ability_ids):
        row = connection.execute(
            "SELECT TextId FROM Abilities WHERE Id = ?",
            (ability_id,),
        ).fetchone()
        if row is None:
            continue
        text = _arena_localization(connection, row["TextId"])
        if not text:
            continue
        text = text.replace("CARDNAME", card_name)
        if text not in seen:
            seen.add(text)
            texts.append(text)
    return "\n".join(texts) if texts else None


def _arena_ability_ids(value: Any) -> Iterable[int]:
    for part in str(value or "").replace(":", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            yield int(part)
        except ValueError:
            continue


def _arena_type_line(type_text: str | None, subtype_text: str | None) -> str | None:
    if type_text and subtype_text:
        return f"{type_text} - {subtype_text}"
    return type_text or subtype_text


def _arena_mana_text(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return re.sub(r"o([0-9WUBRGXYZCSP]+)", r"{\1}", value)


def _arena_colors(value: Any) -> tuple[str, ...]:
    color_map = {
        "1": "W",
        "2": "U",
        "3": "B",
        "4": "R",
        "5": "G",
    }
    colors: list[str] = []
    for part in str(value or "").split(","):
        color = color_map.get(part.strip())
        if color is not None and color not in colors:
            colors.append(color)
    return tuple(colors)


def _iter_mtgjson_cards(payload: dict[str, Any]) -> Iterable[tuple[dict[str, Any], str | None]]:
    data = payload.get("data")
    if isinstance(data, dict):
        if isinstance(data.get("cards"), list):
            set_code = _optional_str(data.get("code")) or _optional_str(data.get("codeV3"))
            for card in data["cards"]:
                if isinstance(card, dict):
                    yield card, set_code
            return

        for set_code_key, set_payload in data.items():
            if not isinstance(set_payload, dict) or not isinstance(set_payload.get("cards"), list):
                continue
            set_code = (
                _optional_str(set_payload.get("code"))
                or _optional_str(set_payload.get("codeV3"))
                or str(set_code_key)
            )
            for card in set_payload["cards"]:
                if isinstance(card, dict):
                    yield card, set_code
        return

    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and isinstance(item.get("cards"), list):
                set_code = _optional_str(item.get("code")) or _optional_str(item.get("codeV3"))
                for card in item["cards"]:
                    if isinstance(card, dict):
                        yield card, set_code
            elif isinstance(item, dict):
                yield item, _optional_str(item.get("setCode"))


def _load_json_source(source: str | Path) -> Any:
    text = _read_text_source(source)
    return json.loads(text)


def _read_text_source(source: str | Path) -> str:
    source_text = str(source)
    if _is_url(source_text):
        return _read_text_url(source_text)
    return _read_text_path(Path(source_text))


def _read_text_url(url: str) -> str:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "mtga-replay-coach/0.1"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        raw = response.read()
    suffix = Path(urlparse(url).path).suffix.lower()
    return _decode_bytes(raw, suffix=suffix)


def _read_text_path(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".json":
        return path.read_text(encoding="utf-8")
    raw = path.read_bytes()
    return _decode_bytes(raw, suffix=suffix)


def _decode_bytes(raw: bytes, suffix: str) -> str:
    if suffix == ".gz":
        return gzip.decompress(raw).decode("utf-8")
    if suffix == ".bz2":
        return bz2.decompress(raw).decode("utf-8")
    if suffix == ".xz":
        return lzma.decompress(raw).decode("utf-8")
    if suffix == ".zip":
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            json_names = [
                name for name in archive.namelist()
                if name.lower().endswith(".json")
            ]
            if not json_names:
                raise CardCatalogError("Zip source did not contain a JSON file.")
            with archive.open(json_names[0]) as stream:
                return TextIOWrapper(stream, encoding="utf-8").read()
    return raw.decode("utf-8")


def _is_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _is_sqlite_path(path: Path) -> bool:
    with path.open("rb") as handle:
        return handle.read(16) == b"SQLite format 3\x00"


def _path_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _int_from_any(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _optional_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _optional_str(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None
