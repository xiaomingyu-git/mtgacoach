import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults
from zipfile import ZipFile

from mtga_replay_coach.ai_evidence import _board, coach_evidence_view
from mtga_replay_coach.coach_packet import build_coach_packet, build_coach_packet_bundle
from mtga_replay_coach.coach_review import COACH_REVIEW_STEPS
from mtga_replay_coach.log_parser import GameSummary, TimelineEvent
from mtga_replay_coach.reducer import ReducedTimelineBuilder, _mana_cost_payload
from mtga_replay_coach.serializers import game_detail_payload
from mtga_replay_coach.snapshots import BoardStateBuilder
from mtga_replay_coach.storage import ReviewStore
from mtga_replay_coach.web_app import create_app


class AICoachTests(unittest.TestCase):
    def test_damage_uses_arena_type_and_keeps_life_delta_separate(self):
        def state(entry, step, life, annotations=()):
            return TimelineEvent(entry, "game_state", raw={"gameStateMessage": {
                "turnInfo": {"turnNumber": 3, "phase": "Phase_Combat", "step": step, "activePlayer": 2},
                "players": [{"systemSeatNumber": 1, "lifeTotal": life}],
                "zones": [{"zoneId": 7, "type": "ZoneType_Battlefield", "objectInstanceIds": [40, 41]}],
                "gameObjects": [
                    {"instanceId": instance, "grpId": instance, "zoneId": 7, "controllerSeatId": 2}
                    for instance in (40, 41)
                ],
                "annotations": list(annotations),
            }})

        def damage(source, amount, damage_type=None):
            details = [{"key": "damage", "valueInt32": [amount]}]
            if damage_type is not None:
                details.append({"key": "type", "valueInt32": [damage_type]})
            return {"type": ["AnnotationType_DamageDealt"], "affectorId": source,
                    "affectedIds": [1], "details": details}

        game = GameSummary("typed-damage", player_seat_id=1, opponent_seat_id=2, max_turn=3)
        game.timeline = [
            state(8, "Step_DeclareBlock", 6),
            state(9, "Step_DeclareBlock", 4, [damage(40, 2, 2)]),
            state(10, "Step_CombatDamage", 0, [damage(41, 3, 1), damage(40, 1)]),
        ]
        game.reduced_timeline = ReducedTimelineBuilder(game).build()
        game.snapshots = BoardStateBuilder(game).build()
        self.assertTrue(all(not card.damage_assignments for card in game.snapshots[1].battlefield[2]))
        cards = {card.instance_id: card for card in game.snapshots[2].battlefield[2]}
        self.assertFalse(cards[40].damage_assigned)
        self.assertEqual(cards[41].damage_assignments[0].amount, 3)

        detail = game_detail_payload(0, game, redact_names=True)
        packet = build_coach_packet({}, detail, [])
        observed_damage = [event.kind for event in game.reduced_timeline if "damage" in event.kind]
        self.assertEqual(observed_damage, ["damage", "combat_damage", "damage"])
        evidence = coach_evidence_view(packet, "")
        first, last = evidence["damage_windows"]["windows"]
        self.assertEqual([row["type"] for row in first["damage"]], ["noncombat"])
        self.assertEqual([row["type"] for row in last["damage"]], ["combat", "unknown"])
        self.assertEqual([(row["source_id"], row["target_seat"], row["amount"]) for row in last["damage"]],
                         [(41, 1, 3), (40, 1, 1)])
        self.assertEqual([(row["before"], row["after"]) for row in last["life_changes"]], [(4, 0)])
        self.assertTrue(last["prior_snapshot_ref"].endswith("/snapshots/1"))
        self.assertTrue(last["same_entry_snapshot_ref"].endswith("/snapshots/2"))
        with ZipFile(BytesIO(build_coach_packet_bundle(packet)["bytes"])) as archive:
            start = json.loads(archive.read("START-HERE.json"))
        self.assertEqual(start["damage_windows"], evidence["damage_windows"])

    def test_spell_resolution_follows_instance_across_name_changes_and_same_name_spells(self):
        def event(kind, name, instance_id, entry, source, destination):
            return {"kind": kind, "card_name": name, "instance_id": instance_id,
                    "entry_index": entry, "turn": 3, "from_zone": source, "to_zone": destination}

        detail = {
            "game": {"match_id": "renamed-spell", "max_turn": 3},
            "reduced_timeline": [
                event("zone_transfer:CastSpell", "Superior Spider-Man", 47, 6, "hand", "stack"),
                event("zone_transfer:CastSpell", "Superior Spider-Man", 48, 7, "hand", "stack"),
                event("zone_transfer:Resolve", "Superior Spider-Man", 48, 8, "stack", "battlefield"),
                event("zone_transfer:Resolve", "Bringer of the Last Gift", 47, 9, "stack", "battlefield"),
                event("zone_transfer:CastSpell", "Lightning Strike", 49, 10, "hand", "stack"),
                event("zone_transfer:Resolve", "Lightning Strike", None, 11, None, "graveyard"),
                event("zone_transfer:Countered", "Lightning Strike", 49, 12, "stack", "graveyard"),
                event("zone_transfer:CastSpell", "Opt", 50, 13, "hand", "stack"),
                event("zone_transfer:Resolve", "Opt", None, 14, None, "graveyard"),
            ],
        }
        packet = build_coach_packet({}, detail, [])
        first, second, countered, unverified = [
            anchor["resolution"] for anchor in packet["coaching_evidence"]["interaction_anchors"]
        ]
        self.assertEqual((first["status"], first["name"], first["instance_id"]),
                         ("resolved", "Bringer of the Last Gift", 47))
        self.assertTrue(first["identity_changed"])
        self.assertEqual(second["instance_id"], 48)
        self.assertEqual(countered["status"], "countered")
        self.assertEqual(unverified["status"], "unverified_match_by_name")

    def test_coach_counts_basic_and_multitype_lands(self):
        board = _board({"battlefield": {"1": [
            {"card_name": "Island", "card_type_line": "Basic Land - Island", "is_tapped": False},
            {"card_name": "Watery Grave", "card_type_line": "Land — Island Swamp", "is_tapped": True},
            {"card_name": "Darksteel Citadel", "card_type_line": "Artifact Land", "is_tapped": None},
            {"card_name": "Town Greeter", "card_type_line": "Creature - Druid", "is_tapped": False},
        ]}}, "1", "2")
        self.assertEqual(board["player_lands_tap_state"], {
            "untapped": ["Island"], "tapped": ["Watery Grave"], "unknown": ["Darksteel Citadel"],
        })

    def test_coach_preserves_hybrid_alternatives_and_terminal_object_evidence(self):
        cost = _mana_cost_payload([{"color": ["ManaColor_Blue", "ManaColor_Black"], "count": 2}])
        self.assertEqual(cost["text"], "{U/B}{U/B}")
        legacy_cost = {**cost, "text": "{U}{U}{B}{B}"}
        attacker = {
            "card_name": "Umbral Collar Zealot", "instance_id": 33, "power": "3", "toughness": "2",
            "attack_target_id": 1, "ordered_blocker_ids": [34],
        }
        detail = {
            "game": {
                "match_id": "review-fixture", "result": "lost", "max_turn": 3,
                "player_seat_id": 1, "opponent_seat_id": 2,
            },
            "reduced_timeline": [{
                "kind": "payment_options", "turn": 3, "entry_index": 4, "actor_seat": 1,
                "summary": "Player had cost-payment choices.",
                "details": {"mana_cost": legacy_cost, "decision_package": {
                    "kind": "payment_options",
                    "options": [{"label": "choose cost", "availability": "unverified_payment"}],
                }},
            }],
            "snapshots": [
                {"index": 0, "entry_index": 3, "turn": 3, "life_totals": {1: 20, 2: 20}},
                {"index": 1, "entry_index": 4, "turn": 3, "life_totals": {1: 19, 2: 20}},
                {
                    "index": 2, "entry_index": 5, "turn": 3, "life_totals": {1: 19, 2: 20},
                    "hand_counts": {1: 6, 2: 5},
                    "battlefield": {2: [attacker]},
                    "stack": [attacker, {"instance_id": 37, "label": "object 37"}],
                },
            ],
        }
        packet = build_coach_packet({}, detail, [])
        evidence = coach_evidence_view(packet, "")
        terminal = evidence["terminal"]["last_snapshot"]
        self.assertEqual(terminal["opponent_board"][0]["blocked_by"], [34])
        self.assertEqual(terminal["stack_battlefield_overlap"], [33])
        self.assertEqual(terminal["stack"][1]["instance_id"], 37)
        self.assertEqual(evidence["payment_prompts"][0]["cost"], "{U/B}{U/B}")
        self.assertEqual(evidence["decisions"][0]["payment_prompt_cost"], "{U/B}{U/B}")
        self.assertEqual(evidence["decisions"][0]["options_reported_by_arena"][0]["availability"],
                         "unverified_payment")
        self.assertEqual(evidence["decisions"][0]["before"], "S0")
        self.assertEqual(evidence["before_snapshots"]["S0"]["life"][1], 20)

        with ZipFile(BytesIO(build_coach_packet_bundle(packet)["bytes"])) as archive:
            start = json.loads(archive.read("START-HERE.json"))
            arena = json.loads(archive.read("arena-log-replay.json"))
        self.assertEqual(start["analysis_workflow"], list(COACH_REVIEW_STEPS))
        self.assertEqual(arena["analysis_workflow"], start["analysis_workflow"])
        self.assertEqual(start["decision_windows"][0]["before_snapshot_index"], 0)
        self.assertEqual(start["decision_windows"][0]["nearest_snapshot_index"], 1)
        self.assertEqual(start["terminal_state"]["visible_state"]["stack_battlefield_overlap"], [33])
        self.assertEqual(arena["local_game_detail"]["reduced_timeline"][0]["details"]["mana_cost"], legacy_cost)

    def test_explicit_request_passes_only_the_selected_games_redacted_packet(self):
        games = [
            {
                "index": 0, "match_id": "selected-fixture", "result": "lost", "max_turn": 4,
                "player_name": "PrivateFixturePlayer", "opponent_name": "PrivateFixtureOpponent",
            },
            {"index": 1, "match_id": "different-fixture", "result": "won", "max_turn": 6},
        ]
        event = {
            "kind": "damage", "turn": 4, "entry_index": 1,
            "summary": "Lightning Strike dealt 3 damage to PrivateFixturePlayer.",
            "raw_text": "unique-private-log-line",
        }
        report = "## 第 4 回合\n\n值得回看。"

        def check_workdir(command, workdir, stopping, instructions, prompt):
            self.assertEqual(command, "codex")
            self.assertFalse(stopping.is_set())
            for name in (
                "mtga_coach_instructions.txt",
                "reid_duke_level_one.txt",
                "wizards_comprehensive_rules.txt",
            ):
                self.assertGreater((workdir / name).stat().st_size, 0)
            self.assertTrue((workdir / "START-HERE.json").is_file())
            self.assertIn("You are a Magic: The Gathering Arena", instructions)
            for step in COACH_REVIEW_STEPS:
                self.assertIn(step, instructions)
            self.assertIn("Lightning Strike", prompt)
            evidence = (workdir / "arena-log-replay.json").read_text(encoding="utf-8")
            self.assertIn("selected-fixture", evidence)
            self.assertIn("Lightning Strike dealt 3 damage to Player.", evidence)
            for excluded in (
                "different-fixture", "PrivateFixturePlayer", "PrivateFixtureOpponent",
                "unique-private-log-line",
            ):
                self.assertNotIn(excluded, evidence)
                self.assertNotIn(excluded, prompt)
            yield {"type": "delta", "text": "## 第 4 回合"}
            yield {"type": "delta", "text": "\n\n值得回看。"}
            yield {"type": "done", "report": report}

        with tempfile.TemporaryDirectory() as directory:
            store = ReviewStore(Path(directory) / "review.sqlite3")
            store.save_import(
                "imp_fixture",
                {"entries": 2, "json_entries": 2, "detailed_logs": "enabled", "games": games},
                [{"game": games[0], "reduced_timeline": [event]}, {"game": games[1]}],
            )
            app = create_app(store=store)
            path = "/api/imports/imp_fixture/games/0/ai-analysis"
            with (
                patch("mtga_replay_coach.web_app._load_card_catalog", return_value=None),
                patch("mtga_replay_coach.ai_coach._find_codex", return_value="codex"),
                patch("mtga_replay_coach.ai_coach._run_codex", side_effect=check_workdir) as call,
            ):
                self.assertEqual(self.request(app, "GET", path)[0], "404 Not Found")
                self.assertEqual(
                    self.request(app, "POST", path, "text/plain")[0],
                    "415 Unsupported Media Type",
                )
                call.assert_not_called()
                environ = {
                    "REQUEST_METHOD": "POST", "PATH_INFO": path,
                    "CONTENT_TYPE": "application/json", "HTTP_ACCEPT": "application/x-ndjson",
                }
                setup_testing_defaults(environ)
                statuses = []
                stream = app(environ, lambda status, headers: statuses.append((status, dict(headers))))
                try:
                    self.assertEqual(statuses[0][0], "200 OK")
                    self.assertIn("application/x-ndjson", statuses[0][1]["Content-Type"])
                    self.assertEqual(json.loads(next(stream)), {"type": "status", "stage": "preparing"})
                    self.assertEqual(json.loads(next(stream)), {"type": "delta", "text": "## 第 4 回合"})
                    self.assertEqual(json.loads(next(stream)), {"type": "delta", "text": "\n\n值得回看。"})
                    self.assertIsNone(store.get_game_ai_report(games[0]["match_id"]))
                    self.assertEqual(json.loads(next(stream)), {"type": "done", "report": report})
                    self.assertEqual(store.get_game_ai_report(games[0]["match_id"]), report)
                    with self.assertRaises(StopIteration):
                        next(stream)
                finally:
                    stream.close()
                reopened_app = create_app(store=ReviewStore(store.path))
                status, saved_game = self.request(
                    reopened_app, "GET", "/api/imports/imp_fixture/games/0?transport=review-v2",
                )
                self.assertEqual((status, saved_game["ai_report"]), ("200 OK", report))
                _, other_game = self.request(
                    reopened_app, "GET", "/api/imports/imp_fixture/games/1?transport=review-v2",
                )
                self.assertIsNone(other_game["ai_report"])
                self.assertEqual(
                    self.request(reopened_app, "POST", path, "application/json"),
                    ("200 OK", {"report": report}),
                )
                call.assert_called_once()

            # Reports follow the match ID through a replacement import, including index changes.
            moved_game = {**games[0], "index": 1}
            store.save_import(
                "imp_fixture",
                {"entries": 2, "json_entries": 2, "detailed_logs": "enabled", "games": [moved_game]},
                [{"game": moved_game}],
            )
            self.assertEqual(store.get_game_ai_report(games[0]["match_id"]), report)
            store.delete_import("imp_fixture")
            self.assertIsNone(store.get_game_ai_report(games[0]["match_id"]))

    def request(self, app, method, path, content_type=""):
        path, _, query = path.partition("?")
        environ = {
            "REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
            "CONTENT_TYPE": content_type,
        }
        setup_testing_defaults(environ)
        statuses = []
        response = b"".join(app(environ, lambda status, _: statuses.append(status)))
        return statuses[0], json.loads(response)
