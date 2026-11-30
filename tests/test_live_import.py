import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults

from mtga_replay_coach import web_app
from mtga_replay_coach.storage import ReviewStore


def match_record(match_id, *, winning_seat=None, queue="Standard Ranked"):
    room = {
        "stateType": "MatchGameRoomStateType_Playing",
        "gameRoomConfig": {
            "matchId": match_id,
            "queueName": queue,
            "reservedPlayers": [{"systemSeatId": 1}],
        },
    }
    if winning_seat is not None:
        room["stateType"] = "MatchGameRoomStateType_MatchCompleted"
        room["finalMatchResult"] = {
            "resultList": [{"scope": "MatchScope_Match", "winningTeamId": winning_seat}],
        }
    payload = {"matchGameRoomStateChangedEvent": {"gameRoomInfo": room}}
    return "[UnityCrossThreadLogger]11/30/2026 10:00:00\n" + json.dumps(payload) + "\n"


class LiveImportTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = root / "Player.log"
        self.previous = root / "Player-prev.log"
        self.store = ReviewStore(root / "reviews.sqlite3")
        self.enterContext(patch.object(web_app, "default_log_paths", return_value=[self.log, self.previous]))
        self.enterContext(patch.object(web_app, "DEFAULT_CARD_DB_PATH", root / "missing-card-db.json"))
        self.enterContext(patch.object(web_app, "default_card_source", return_value="https://example.invalid"))
        self.app = web_app.create_app(self.store)

    def append(self, text):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(text)

    def get(self, path):
        environ = {"PATH_INFO": path}
        setup_testing_defaults(environ)

        def start_response(status, _headers):
            self.assertEqual(status, "200 OK")

        return json.loads(b"".join(self.app(environ, start_response)))

    def test_only_new_complete_matches_are_saved_and_exposed_to_the_ui(self):
        worker = self.app.live_import
        self.append(match_record("history", winning_seat=1) + match_record("win"))
        worker._poll(baseline=True)
        terminal = match_record("win", winning_seat=1)
        self.append(terminal[:-12])
        worker._poll()
        self.assertEqual(self.get("/api/reviews")["reviews"], [])

        self.append(terminal[-12:])
        worker._poll()
        self.assertEqual(self.get("/api/live-import"), {"status": "watching", "revision": 1})
        self.assertEqual(len(self.get("/api/reviews")["reviews"]), 1)

        self.append(
            terminal + match_record("loss", winning_seat=2) + match_record("ongoing")
            + match_record("bot", winning_seat=1, queue="AIBotMatch")
        )
        worker._poll()
        matches = self.store.best_existing_games_for_match_ids(["history", "win", "loss", "ongoing", "bot"])
        self.assertEqual({key: value["result"] for key, value in matches.items()}, {"win": "won", "loss": "lost"})

        self.app = web_app.create_app(self.store)
        self.app.live_import._poll(baseline=True)
        self.append(terminal)
        self.app.live_import._poll()
        self.assertEqual(len(self.get("/api/reviews")["reviews"]), 2)
        self.assertEqual(self.get("/api/live-import")["status"], "watching")

    def test_rotated_log_preserves_a_finish_written_between_polls(self):
        worker = self.app.live_import
        self.append(match_record("before-rotation"))
        self.previous.write_text(match_record("older", winning_seat=1), encoding="utf-8")
        worker._poll(baseline=True)
        self.append(match_record("before-rotation", winning_seat=2))
        self.log.replace(self.previous)
        self.append(match_record("after-rotation", winning_seat=1))
        worker._poll()
        matches = self.store.best_existing_games_for_match_ids(["before-rotation", "after-rotation", "older"])
        self.assertEqual(set(matches), {"before-rotation", "after-rotation"})

    def test_temporary_save_failure_retries_without_another_log_write(self):
        worker = self.app.live_import
        worker._poll(baseline=True)
        self.assertEqual(self.get("/api/live-import")["status"], "waiting")
        self.append(match_record("retry", winning_seat=1))
        with patch.object(self.store, "save_import", side_effect=OSError("disk busy")), self.assertLogs():
            worker._poll()
        self.assertEqual(self.get("/api/live-import"), {"status": "retrying", "revision": 0})
        worker._poll()
        self.assertEqual(self.get("/api/live-import"), {"status": "watching", "revision": 1})
        self.assertEqual(len(self.get("/api/reviews")["reviews"]), 1)

    def test_match_library_orders_games_by_play_time_before_paginating(self):
        batch = [
            {"index": 0, "match_id": "morning", "result": "won", "last_timestamp": "11/30/2026 9:45:00 AM"},
            {"index": 1, "match_id": "afternoon", "result": "lost", "last_timestamp": "11/30/2026 1:10:00 PM"},
            {"index": 2, "match_id": "undated", "result": "unknown"},
        ]
        backfill = [
            {"index": 0, "match_id": "older", "result": "won", "first_timestamp": "11/29/2026 11:55:00 PM"},
        ]
        for import_id, games in (("batch", batch), ("later-import", backfill)):
            payload = {"games": games, "entries": 1, "json_entries": 1, "detailed_logs": "enabled"}
            self.store.save_import(import_id, payload, [{"game": {**game, "max_turn": 5}} for game in games])

        result = self.get("/api/library")
        self.assertEqual([row["match_id"] for row in result["games"]], ["afternoon", "morning", "older", "undated"])
        self.assertEqual(result["games"][0]["game_index"], 1)
        self.assertTrue(result["games"][0]["played_at"].startswith("2026-11-30T13:10:00"))
        self.assertIsNone(result["games"][-1]["played_at"])
        self.assertEqual(self.store.list_game_library(limit=1, offset=1)["games"][0]["match_id"], "morning")
        self.assertEqual(self.store.list_game_library(query="2026-11-29")["total"], 1)
