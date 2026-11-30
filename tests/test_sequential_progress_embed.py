import time
import unittest

from elo_bot.config.emojis import CLASHING_SWORD_EMOJI, SUCCESS_EMOJI
from elo_bot.core.finals import FINAL_DISTRICTS
from elo_bot.db import Match
from elo_bot.db.match_models import Participant
from elo_bot.db.sequential_models import LIVE_SIDE, HelperSequentialRun
from elo_bot.features.hosting.sequential import ui


class TestSequentialProgressEmbed(unittest.TestCase):
    def test_progress_lists_each_district_with_its_state_and_stored_scores(self):
        pending = {"status": "pending", "attacks": []}
        snapshot = {
            "active_round": 2,
            "active_districts": {"player_1": "BL", "player_2": "BL"},
            "challenges": {key: {
                "BC": {"posted_at": 1.0, "completed_at": 2.0, "closed_at": 3.0, "score": pending},
                "BL": {"posted_at": 4.0, "completed_at": None, "closed_at": None, "score": pending},
            } for key in ("player_1", "player_2")},
        }
        run = HelperSequentialRun.model_construct(
            final_node_id="QF4", side=LIVE_SIDE, state="ACTIVE", job_status="running", job_id="job",
            last_polled_at=time.time(), districts=list(FINAL_DISTRICTS), close_reason=None, snapshot=snapshot)
        match = Match.model_construct(participants=[
            Participant.model_construct(result=["2.83"] + [None] * 6),
            Participant.model_construct(result=["3.100"] + [None] * 6),
        ])
        embed = ui.progress_embed(run, match)
        self.assertEqual(embed.fields, [])
        self.assertIn(f"**Waiting for attacks** · <t:{int(run.last_polled_at)}:R>", embed.description)
        rows = embed.description.split("\n\n", 1)[1].splitlines()
        self.assertEqual(len(rows), len(FINAL_DISTRICTS))
        self.assertTrue(all(district in row for district, row in zip(FINAL_DISTRICTS, rows, strict=True)))
        self.assertTrue(rows[0].startswith(str(SUCCESS_EMOJI)))
        self.assertIn("`2⭐ 83%`", rows[0])
        self.assertIn("`3⭐ 100%`", rows[0])
        self.assertTrue(rows[1].startswith(str(CLASHING_SWORD_EMOJI)))
        self.assertIn("Challenge sent", rows[1])
        self.assertTrue(all(row.startswith("➖") and "`" not in row for row in rows[2:]))
        self.assertNotIn("job", embed.description)

    def test_attacks_helper_reports_appear_live_until_scores_are_stored(self):
        def challenge(score: dict, completed: float | None = None) -> dict:
            return {"posted_at": 1.0, "completed_at": completed, "closed_at": completed, "score": score}

        def attack(number: int, destruction: float | None, *, selected: bool | None = None, stars=None) -> dict:
            return {"attack_number": number, "invalid_replay": selected is False, "selected_for_score": selected,
                    "stars": stars, "destruction": destruction}

        snapshot = {
            "active_round": 2,
            "active_districts": {"player_1": "BL", "player_2": "BL"},
            "challenges": {
                "player_1": {
                    "BC": challenge({"status": "complete", "stars_gained": 2, "destruction_gained": 73.0, "attacks": [
                        attack(1, 35.0, selected=True), attack(2, 35.0, selected=False),
                        attack(3, 73.0, selected=True, stars=2)]}, completed=2.0),
                    "BL": challenge({"status": "running", "attacks": [attack(1, 35.0), attack(2, 35.0, selected=False)]}),
                },
                "player_2": {
                    "BC": challenge({"status": "running", "stars_gained": 3, "destruction_gained": 100.0, "attacks": [
                        attack(1, 62.0), attack(2, 100.0, stars=3)]}, completed=2.0),
                    "BL": challenge({"status": "pending", "attacks": []}),
                },
            },
        }
        run = HelperSequentialRun.model_construct(
            final_node_id="QF4", side=LIVE_SIDE, state="ACTIVE", job_status="running", job_id="job",
            last_polled_at=time.time(), districts=list(FINAL_DISTRICTS[:3]), close_reason=None, snapshot=snapshot,
            replay_baseline=None)
        match = Match.model_construct(participants=[
            Participant.model_construct(result=[None] * 7), Participant.model_construct(result=[None] * 7)])

        rows = ui.progress_embed(run, match).description.split("\n\n", 1)[1].splitlines()

        # A verified score shows its stars; an unverified one shows counted attacks and the latest destruction.
        self.assertIn("**Barbarian Camp** · Attacked · Scores pending · P1 `2⭐ 73%` · P2 `2 attacks · 100%`", rows[0])
        # The invalid second attempt is not counted while the challenge is still being attacked.
        self.assertIn("**Balloon Lagoon** · Challenge sent · P1 `1 attack · 35%` · P2 `-`", rows[1])
        self.assertEqual(rows[2], "➖ Builder's Workshop")

        # A score stored for one player (here by hand, unlike Helper's 2⭐ 73%) wins over Helper's value.
        match.participants[0].result[0] = "2.70"
        rows = ui.progress_embed(run, match).description.split("\n\n", 1)[1].splitlines()
        self.assertIn("P1 `2⭐ 70%` · P2 `2 attacks · 100%`", rows[0])

        match.participants[0].result[0], match.participants[1].result[0] = "2.73", "3.100"
        rows = ui.progress_embed(run, match).description.split("\n\n", 1)[1].splitlines()
        self.assertEqual(rows[0], f"{SUCCESS_EMOJI} **Barbarian Camp** · Scores stored · P1 `2⭐ 73%` · P2 `3⭐ 100%`")
