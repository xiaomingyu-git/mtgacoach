import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults

from mtga_replay_coach.arena_card_art import ArenaCardArt
from mtga_replay_coach.storage import ReviewStore
from mtga_replay_coach.web_app import create_app


class ArenaCardArtTests(unittest.TestCase):
    def test_manifest_selects_exact_printing_and_refreshes_after_update(self):
        with TemporaryDirectory() as folder:
            data_dir = Path(folder) / "MTGA_Data"
            download_root = data_dir / "Downloads"
            raw = download_root / "Raw"
            bundles = download_root / "AssetBundle"
            raw.mkdir(parents=True)
            bundles.mkdir()
            (data_dir / "globalgamemanagers").write_bytes(b"\0\0" + b"6000.3.14f1\0")
            db = raw / "Raw_CardDatabase_example.mtga"
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute("CREATE TABLE Cards (GrpId INTEGER, ArtId INTEGER)")
                connection.executemany("INSERT INTO Cards VALUES (?, ?)", [(21, 9), (22, 10), (23, 11)])
            old = "000009_CardArt_ab-cd.mtga"
            alternate = "000010_CardArt_ef-ab.mtga"
            updated = "000009_CardArt_fa-ce.mtga"
            for filename in (old, alternate, updated):
                (bundles / filename).write_bytes(b"example")
            manifest = download_root / ("Manifest_" + "0" * 32 + ".mtga")
            manifest.write_text(json.dumps({"Assets": [{"Name": name} for name in (old, alternate)]}))

            reader = ArenaCardArt()
            with (
                patch("mtga_replay_coach.arena_card_art.default_arena_card_database_paths", return_value=[db]),
                patch("mtga_replay_coach.arena_card_art.monotonic", side_effect=[100, 101, 102, 106]),
                patch("mtga_replay_coach.arena_card_art._decode_bundle", side_effect=lambda bundle: bundle.path.name.encode()) as decode,
            ):
                self.assertEqual(reader.image(21), old.encode())
                self.assertEqual(reader.image(22), alternate.encode())
                self.assertIsNone(reader.image(23))
                self.assertEqual(decode.call_count, 2)
                self.assertEqual(decode.call_args.args[0].engine_version, "6000.3.14f1")
                manifest.unlink()
                newer = download_root / ("Manifest_" + "1" * 32 + ".mtga")
                newer.write_text(json.dumps({"Assets": [{"Name": updated}]}))
                self.assertEqual(reader.image(21), updated.encode())

    def test_image_route_returns_jpeg_or_a_local_miss(self):
        def request(app, path):
            env = {"REQUEST_METHOD": "GET", "PATH_INFO": path}
            setup_testing_defaults(env)
            captured = []
            body = b"".join(app(env, lambda status, headers: captured.append((status, dict(headers)))))
            return (*captured[0], body)

        with TemporaryDirectory() as folder:
            app = create_app(store=ReviewStore(Path(folder) / "review.sqlite3"))
            jpeg = b"\xff\xd8example\xff\xd9"
            with patch.object(app.card_art, "image", side_effect=[jpeg, None]) as image:
                status, headers, body = request(app, "/api/card-art/21.jpg")
                self.assertEqual((status, headers["Content-Type"], body), ("200 OK", "image/jpeg", jpeg))
                status, headers, _ = request(app, "/api/card-art/23.jpg")
                self.assertEqual((status, headers["Cache-Control"]), ("404 Not Found", "no-store"))
                self.assertEqual(request(app, "/api/card-art/99999999999.jpg")[0], "404 Not Found")
                self.assertEqual([call.args[0] for call in image.call_args_list], [21, 23])
