import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mtga_replay_coach import card_catalog, web_app
from mtga_replay_coach.card_catalog import CardCatalog, CardRecord
from mtga_replay_coach.storage import ReviewStore


class CardCatalogRefreshTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory)
        self.cache = self.root / "cards-arena.json"
        self.source = self.root / "Raw_CardDatabase_test.mtga"
        self.log = self.root / "Player.log"
        self.log.write_text("DETAILED LOGS: ENABLED\n", encoding="utf-8")
        self.enterContext(patch.object(web_app, "DEFAULT_CARD_DB_PATH", self.cache))
        self.default_source = self.enterContext(
            patch.object(web_app, "default_card_source", return_value=str(self.source))
        )
        self.download = self.enterContext(patch.object(card_catalog, "_read_text_url"))
        self.app = web_app.ReplayCoachApp(ReviewStore(self.root / "test.sqlite3"))

    def import_log(self, **options):
        result = self.app._create_import({
            "path": str(self.log), "persist": False, "auto_untapped_replays": False, **options,
        })
        return next(stage for stage in result["pipeline"]["stages"] if stage["name"] == "card_catalog")

    def write_catalog(self, path, card_id, source=None):
        CardCatalog.from_records([CardRecord(card_id, f"Card {card_id}")]).write_compact(path, source)

    def test_mac_steam_source_is_discovered_and_sorted(self):
        steam = self.root / "Library/Application Support/Steam/steamapps/common/MTGA/MTGA_Data/Downloads/Raw"
        steam.mkdir(parents=True)
        old = steam / "Raw_CardDatabase_old.mtga"
        fresh = steam / "Raw_CardDatabase_new.mtga"
        old.touch()
        fresh.touch()
        os.utime(old, (1, 1))
        with patch.object(card_catalog.sys, "platform", "darwin"), patch.object(Path, "home", return_value=self.root):
            self.assertEqual(card_catalog.default_arena_card_database_paths(), [fresh, old])

    def test_import_refreshes_legacy_cache_even_when_source_is_older(self):
        self.write_catalog(self.source, 2)
        os.utime(self.source, (1, 1))
        self.write_catalog(self.cache, 1, r"C:\MTGA\Raw_CardDatabase_test.mtga")

        self.assertEqual(web_app._default_card_db_payload()["status"], "stale")
        self.assertEqual(self.import_log()["status"], "completed")
        self.assertIsNotNone(CardCatalog.from_source(self.cache).lookup(2))
        self.assertEqual(web_app._default_card_db_payload()["status"], "exists")

        first_stat = self.cache.stat()
        self.import_log()
        self.assertEqual(self.cache.stat().st_mtime_ns, first_stat.st_mtime_ns)
        self.download.assert_not_called()

    def test_invalid_sqlite_source_preserves_usable_cache(self):
        self.write_catalog(self.cache, 1)
        previous = self.cache.read_bytes()
        with closing(sqlite3.connect(self.source)) as connection:
            connection.execute("CREATE TABLE wrong_table (id INTEGER)")

        result = self.import_log()
        self.assertEqual(result["status"], "failed_optional")
        self.assertEqual(result["card_records"], 1)
        self.assertEqual(self.cache.read_bytes(), previous)
        self.download.assert_not_called()

    def test_online_fallback_only_without_a_usable_cache(self):
        self.default_source.return_value = card_catalog.DEFAULT_STANDARD_MTGJSON_URL
        self.write_catalog(self.cache, 1)
        self.assertEqual(self.import_log()["card_records"], 1)
        self.download.assert_not_called()

        self.cache.write_text("{invalid", encoding="utf-8")
        self.download.side_effect = OSError("offline")
        stage = self.import_log()
        self.assertEqual(stage["status"], "failed_optional")
        self.assertEqual(stage["card_records"], 0)
        self.download.assert_called_once()

    def test_atomic_replacement_failure_cleans_up_temporary_file(self):
        self.write_catalog(self.source, 2)
        self.write_catalog(self.cache, 1)
        previous = self.cache.read_bytes()
        files_before = set(self.root.iterdir())
        with patch.object(Path, "replace", side_effect=PermissionError("destination busy")):
            with self.assertRaises(PermissionError):
                card_catalog.build_card_catalog(str(self.source), self.cache)

        self.assertEqual(self.cache.read_bytes(), previous)
        self.assertEqual(set(self.root.iterdir()), files_before)
