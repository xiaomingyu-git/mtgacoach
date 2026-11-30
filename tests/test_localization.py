import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from wsgiref.util import setup_testing_defaults

from mtga_replay_coach.localization import DEFAULT_LOCALE, review_for_display
from mtga_replay_coach.reporting import markdown_report_from_detail
from mtga_replay_coach.storage import ReviewStore
from mtga_replay_coach.web_app import create_app


class ChinesePresentationTests(unittest.TestCase):
    def test_summary_translation_preserves_card_text(self):
        self.assertEqual(DEFAULT_LOCALE.prose("Opponent cast Go for the Throat."), "对手施放 Go for the Throat。")
        self.assertEqual(DEFAULT_LOCALE.prose("Lightning Strike dealt 3 damage to Player."), "Lightning Strike 对 我方 造成 3 点伤害。")
        self.assertEqual(DEFAULT_LOCALE.prose("Unrecognized log text."), "Unrecognized log text.")
        self.assertEqual(DEFAULT_LOCALE.prose("Opponent began selecting targets."), "对手开始选择目标。")
        self.assertEqual(DEFAULT_LOCALE.prose("Game result: lost"), "对局结果：落败")
        self.assertEqual(DEFAULT_LOCALE.prose("Exile moved from battlefield to graveyard (Sacrifice)."), "Exile 从战场移至坟场（牺牲）。")

    def test_catalog_controls_static_and_saved_text(self):
        locale = replace(
            DEFAULT_LOCALE,
            code="en",
            web_messages={"app.title": 'Review <game> & "cards"'},
            labels={**DEFAULT_LOCALE.labels, "Opponent": "Opponent"},
            summary_messages={**DEFAULT_LOCALE.summary_messages, "cast": "{0} cast {1}."},
        )
        self.assertEqual(
            locale.render_html('<html lang="@@locale@@"><title>@@app.title@@</title>'),
            '<html lang="en"><title>Review &lt;game&gt; &amp; &quot;cards&quot;</title>',
        )
        self.assertEqual(locale.prose("Opponent cast Seek and Destroy."), "Opponent cast Seek and Destroy.")

    def test_saved_review_translation_preserves_evidence(self):
        event = {
            "kind": "zone_transfer:CastSpell",
            "turn": 2,
            "summary": "Opponent cast Go for the Throat.",
            "card_name": "Go for the Throat",
            "oracle_text": "Destroy target nonartifact creature.",
        }
        detail = {
            "game": {
                "index": 0,
                "match_id": "fixture",
                "result": "lost",
                "max_turn": 3,
            },
            "reduced_timeline": [event],
            "snapshots": [],
        }
        view = review_for_display(detail)
        self.assertEqual(view["reduced_timeline"][0]["card_name"], event["card_name"])
        self.assertEqual(view["reduced_timeline"][0]["oracle_text"], event["oracle_text"])
        self.assertEqual(view["reduced_timeline"][0]["kind"], event["kind"])
        self.assertIn("对手施放 Go for the Throat", markdown_report_from_detail(detail))
        with tempfile.TemporaryDirectory() as folder:
            store = ReviewStore(Path(folder) / "review.sqlite3")
            import_payload = {
                "entries": 1,
                "json_entries": 1,
                "detailed_logs": "enabled",
                "games": [detail["game"]],
            }
            store.save_import("imp_fixture", import_payload, [detail])
            app = create_app(store=store)
            path = "/api/imports/imp_fixture/games/0"
            rendered = json.loads(self.get(app, path, "transport=review-v2"))
            self.assertEqual(rendered["reduced_timeline"][0]["summary"], view["reduced_timeline"][0]["summary"])
            raw = json.loads(self.get(app, path))
            self.assertEqual(raw["reduced_timeline"][0]["summary"], event["summary"])

    def test_both_web_pages_declare_chinese(self):
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(store=ReviewStore(Path(folder) / "review.sqlite3"))
            for path, link_text in (("/", "切换到经典版"), ("/classic", "切换到新版")):
                with self.subTest(path=path):
                    page = self.get(app, path).decode("utf-8")
                    self.assertIn('lang="zh-CN"', page)
                    self.assertNotIn('data-workflow-target="removal"', page)
                    self.assertIn(link_text, page)
                    self.assertNotIn("@@", page)
                    self.assertRegex(
                        page, r'</section>\s*<div class="panel review-analysis-card">\s*'
                        r'<div class="pane-title">对局分析</div>\s*<div id="analysis-view"',
                    )
                    self.assertIn('class="panel ai-analysis-card"', page)
                    self.assertIn('<script src="/assets/markdown-it.min.js"></script>', page)
            renderer = self.get(app, "/assets/markdown-it.min.js")
            self.assertTrue(renderer.startswith(b"/*! markdown-it "))
            runtime = json.loads(self.get(app, "/api/runtime"))
            self.assertTrue(runtime["required_ui_markers"]["untapped_replay"])

    def get(self, app, path, query=""):
        environ = {"PATH_INFO": path, "QUERY_STRING": query}
        setup_testing_defaults(environ)

        def start_response(status, headers):
            self.assertEqual(status, "200 OK")

        return b"".join(app(environ, start_response))
