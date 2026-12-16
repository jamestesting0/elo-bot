import unittest
from functools import lru_cache, partialmethod
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

from elo_bot.core.finals import FinalError
from elo_bot.db import EloFinal
from elo_bot.db.final_models import FinalPrediction
from elo_bot.features.finals.bracket import advance_nodes, automatic_pairs, build_bracket
from elo_bot.features.finals.graphic_labels import fitted_label
from elo_bot.features.finals.prediction_display import prediction_statuses
from elo_bot.features.finals.rendering import bracket_labels, render_bracket, render_elo_kings


class TestFinalRendering(unittest.TestCase):
    def edition(self, count):
        final = EloFinal.model_construct(season_number=1, active=True,
                                         entrant_ids=[str(i) for i in range(count)],
                                         player_nicknames={str(i): f"Player {i}" for i in range(count)})
        final.nodes = build_bracket(final, automatic_pairs(final))
        return final

    def test_bracket_and_leaderboard_render_valid_images_for_normal_long_and_cjk_names(self):
        for count in (5, 8):
            with self.subTest(count=count):
                labels = bracket_labels(self.edition(count))
                self.assertEqual(len(labels), 15)
                self.assertEqual(labels.count("BYE"), 8 - count)

        final = self.edition(8)
        final.player_nicknames = {
            "0": "Player 0", "1": "Long contestant " * 3,
            "2": "王者" * 5, "3": "Ελληνικά" * 3,
            **{str(i): f"Player {i}" for i in range(4, 8)},
        }
        final.champion = "0"
        with patch("elo_bot.features.finals.rendering.fitted_label", lru_cache(maxsize=None)(fitted_label)), \
                patch.object(Image.Image, "save", partialmethod(Image.Image.save, compress_level=0)):
            with Image.open(BytesIO(render_bracket(final))) as rendered:
                self.assertEqual(rendered.size, (1672, 1033))
            rows = (("Hera | S11 King", 1824, None), ("Héloïse | S12 King", 1751, None),
                    ("王者 | S13 King", 1678, None), ("Hank | S14 King", 1605, None))
            with Image.open(BytesIO(render_elo_kings(rows))) as board:
                self.assertEqual(board.size, (1672, 941))

    def test_completed_bracket_labels_follow_each_round_in_plate_order(self):
        final = self.edition(8)
        final.nodes = build_bracket(final, {f"QF{i + 1}": [str(2 * i), str(2 * i + 1)] for i in range(4)})
        for i in range(4):
            final.nodes[f"QF{i + 1}"].winner = str(2 * i)
        advance_nodes(final.nodes)
        final.nodes["SF1"].winner = "0"
        final.nodes["SF2"].winner = "4"
        advance_nodes(final.nodes)
        final.nodes["F1"].winner = final.champion = "0"
        self.assertEqual(bracket_labels(final), [f"Player {i}" for i in range(8)]
                         + ["Player 0", "Player 2", "Player 4", "Player 6", "Player 0", "Player 4", "Player 0"])

    def test_prediction_labels_and_statuses_do_not_mutate_official_bracket(self):
        final = self.edition(5)
        final.nodes["QF2"].winner = "4"
        final.champion = "4"
        before = final.model_dump()
        picks = {"QF1": "0", "QF2": "3", "QF3": "1", "QF4": "2",
                 "SF1": "3", "SF2": "2", "F1": "2"}
        labels = bracket_labels(final, picks)
        self.assertEqual(labels[:8].count("BYE"), 3)
        self.assertEqual(labels[8:], ["Player 0", "Player 3", "Player 1", "Player 2",
                                      "Player 3", "Player 2", "Player 2"])
        self.assertEqual(final.model_dump(), before)

        eight = self.edition(8)
        for node_id, winner, outcome in (("QF1", "0", "Played"), ("QF2", "4", "Played"),
                                         ("QF3", "1", "Forfeit")):
            node = eight.nodes[node_id]
            node.winner, node.outcome, node.result_id = winner, outcome, node_id
        prediction = FinalPrediction.model_construct(submitted={"QF1": "0", "QF2": "3", "QF3": "1", "QF4": "2"})
        self.assertEqual(prediction_statuses(eight, prediction),
                         {"QF1": "correct", "QF2": "incorrect", "QF3": "excluded"})

    def test_measured_long_name_is_shortened_to_box_width(self):
        label, font = fitted_label("Long contestant " * 3)
        bounds = font.getbbox(label, stroke_width=1)
        self.assertLessEqual(bounds[2] - bounds[0], 168)
        self.assertTrue(label.endswith("…"))

    def test_bracket_renders_saved_names_when_only_the_bundled_font_is_available(self):
        final = self.edition(8)
        final.player_nicknames.update({"0": "Al Pal | (っ◔ᴗ◔)っ ♥ asmo ♥", "1": "👾\u200d🎮"})
        with patch("elo_bot.features.finals.graphic_labels.FALLBACK_FONTS", ()), \
                patch.object(Image.Image, "save", partialmethod(Image.Image.save, compress_level=0)):
            actual = render_bracket(final, usernames={"0": "al.pall"})
            final.player_nicknames.update({"0": "Al Pal asmo", "1": "1"})
            self.assertEqual(actual, render_bracket(final))

    def test_graphic_labels_normalize_stylized_names_and_replace_invisible_names(self):
        cases = ((" 𝓐𝓵\u202e \nＰａｌ ", "Al Pal"), ("\u200b\u200d\u2800", "al.pal"),
                 ("\u0301" * 20, "al.pal"))
        with patch("elo_bot.features.finals.graphic_labels.FALLBACK_FONTS", ()):
            for name, expected in cases:
                with self.subTest(name=name):
                    label, font = fitted_label(name, username="al.pal")
                    self.assertEqual(label, expected)
                    self.assertIsNotNone(font.getmask(label).getbbox())

    def test_missing_template_reports_truthful_error(self):
        with patch("elo_bot.features.finals.rendering.TEMPLATE", Path("absent-final-template.png")):
            with self.assertRaises(FinalError):
                render_bracket(self.edition(5))

    def test_unmapped_template_size_keeps_text_fallback(self):
        with TemporaryDirectory() as directory:
            template = Path(directory) / "bracket.png"
            with Image.new("RGB", (100, 100)) as image:
                image.save(template)
            with patch("elo_bot.features.finals.rendering.TEMPLATE", template):
                with self.assertRaisesRegex(FinalError, "template dimensions changed"):
                    render_bracket(self.edition(8))

    def test_changed_pairing_leaves_the_advancement_label_blank(self):
        final = self.edition(8)
        final.nodes["SF1"].state = "NEEDS_MANAGER"
        self.assertEqual(bracket_labels(final)[12], "")

    def test_removed_champion_is_not_rendered_after_correction(self):
        final = self.edition(8)
        final.champion = "3"
        self.assertEqual(bracket_labels(final)[-1], "Player 3")
        final.champion = None
        self.assertEqual(bracket_labels(final)[-1], "")
