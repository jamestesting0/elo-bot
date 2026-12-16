import unittest
from functools import partialmethod
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image, ImageDraw

from elo_bot.core.finals import FinalError
from elo_bot.db import EloFinal
from elo_bot.db.final_models import FinalResultSnapshot
from elo_bot.features.finals.rendering import render_scoreboard


ROW_Y = (473, 535, 597, 659, 721, 783, 845)
STAR_RIGHTS = (441, 1005)
TOTAL_STAR_RIGHTS = (451.5, 1015.5)


class TestFinalScoreboard(unittest.TestCase):
    def setUp(self):
        self.final = EloFinal.model_construct(season_number=15, player_nicknames={"1": "SenFGr", "2": "Kaito"})
        self.snapshot = FinalResultSnapshot(contestants=["1", "2"], winner="2", scores={
            "1": ["2.83", "3.100", "2.71", "3.100", "3.100", "2.58", "3.100"], "2": ["3.100"] * 7})

    def test_scoreboard_renders_valid_image_for_long_cjk_and_corrupt_avatars(self):
        with Image.new("RGB", (120, 80), "#32a783") as avatar, BytesIO() as buf:
            avatar.save(buf, format="PNG")
            avatar_bytes = buf.getvalue()
        self.final.player_nicknames = {"1": "Long contestant " * 5, "2": "王者" * 15}
        with patch.object(Image.Image, "save", partialmethod(Image.Image.save, compress_level=0)), \
                Image.open(BytesIO(render_scoreboard(
                    self.final, self.snapshot, {"1": avatar_bytes, "2": b"invalid-avatar"}))) as rendered:
            self.assertEqual(rendered.size, (1672, 1033))

    def test_each_district_and_total_uses_saved_scores_in_the_correct_side_and_row(self):
        drawn = []
        draw_text = ImageDraw.ImageDraw.text

        def record(draw, position, text, *args, **kwargs):
            drawn.append((draw.textbbox(position, text, font=kwargs["font"], stroke_width=1,
                                        anchor=kwargs.get("anchor")), text))
            return draw_text(draw, position, text, *args, **kwargs)

        with patch.object(ImageDraw.ImageDraw, "text", record), \
                patch.object(Image.Image, "save", partialmethod(Image.Image.save, compress_level=0)):
            render_scoreboard(self.final, self.snapshot, {})
        expected = (("2", "3", "2", "3", "3", "2", "3"),
                    ("3", "3", "3", "3", "3", "3", "3"))
        for side, values in enumerate(expected):
            stars = sorted((bounds, text) for bounds, text in drawn
                           if text.isdecimal() and abs(bounds[2] - STAR_RIGHTS[side]) <= 1)
            self.assertEqual([text for _bounds, text in stars], list(values))
            for (_left, top, _right, bottom), _text in stars[:-1]:
                self.assertTrue(any(y - 22 <= top and bottom <= y + 22 for y in ROW_Y))
            total = next((bounds for bounds, text in drawn if text == str((18, 21)[side])
                          and abs(bounds[2] - TOTAL_STAR_RIGHTS[side]) <= 1), None)
            self.assertIsNotNone(total)

    def test_missing_or_wrong_sized_templates_report_image_unavailability(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "scoreboard.png"
            for size in (None, (100, 100)):
                with self.subTest(size=size):
                    if size:
                        with Image.new("RGB", size) as image:
                            image.save(path)
                    with patch("elo_bot.features.finals.rendering.SCOREBOARD_TEMPLATE", path):
                        with self.assertRaises(FinalError):
                            render_scoreboard(self.final, self.snapshot, {})
