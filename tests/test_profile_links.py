import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from beanie import PydanticObjectId

from elo_bot.db import EloFinal, EloFinalMatch
from elo_bot.db.final_models import FinalMatchResult, FinalResultSnapshot
from elo_bot.discord.mentions import mention_user
from elo_bot.features.finals import invitations
from elo_bot.features.finals.result_receipts import result_receipt


class TestProfileLinks(unittest.IsolatedAsyncioTestCase):
    """The wishlist tab only matters for links in message content; embed links stay short by default."""

    def test_links_omit_the_wishlist_tab_unless_asked(self):
        self.assertEqual(mention_user(None, 5, display_name="Five"), "**[Five](<https://discordapp.com/users/5>)**")
        self.assertEqual(mention_user(None, 5, display_name="Five", include_wishlist_tab=True),
                         "**[Five](<https://discordapp.com/users/5?tab=wishlist>)**")

    async def test_invitation_staff_notice_content_keeps_the_wishlist_tab(self):
        member = SimpleNamespace(id=5, display_name="Five")
        with patch.object(invitations, "staff_notice", new=AsyncMock()) as notice:
            await invitations.notify(object(), "accepted", "5", member, 3)
        self.assertIn("**[Five](<https://discordapp.com/users/5?tab=wishlist>)** accepted the invitation",
                      notice.await_args.args[1])

    def test_result_receipt_content_keeps_the_wishlist_tab_for_an_unresolved_winner(self):
        result = FinalMatchResult.model_construct(id="r", node_id="F1", snapshot=FinalResultSnapshot(
            contestants=["1", "2"], scores={"1": ["0.00"] * 7, "2": ["0.00"] * 7}, outcome="Forfeit",
            winner="1"))
        final = EloFinal.model_construct(id=PydanticObjectId(), season_number=7,
                                         nodes={"F1": EloFinalMatch(id="F1", contestants=["1", "2"])})
        self.assertIn("Champion: **[❌Invalid Player](<https://discordapp.com/users/1?tab=wishlist>)**.",
                      result_receipt(final, result, {}))


if __name__ == "__main__":
    unittest.main()
