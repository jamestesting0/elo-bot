import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI, LOSS_EMOJI, TOKEN_EMOJI, WIN_EMOJI
from elo_bot.db import Player
from elo_bot.db.token_models import FinalBettingMarket
from elo_bot.features.finals.lifecycle import confirm_bracket
from elo_bot.features.tokens.bets import BetAction, apply_bet, close_market, open_market
from elo_bot.features.tokens.settlement import advance_settlement, set_settlement_intent
from tests.integration._final_ui_fixture import FinalUICase


def bettor(user: str) -> str:
    return f"https://discordapp.com/users/{user}"


class TestFinalBettingView(FinalUICase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.final = await confirm_bracket(self.final, "9")
        self.market = await open_market(self.final, "QF1")
        self.left, self.right = self.market.contestants

    async def bet(self, user: str, contestant: str, amount: int) -> None:
        # Only registered players get a token wallet.
        await Player(id=user, user_id=user, tag=f"#P{user}", elo=1000, highest_elo=1000).insert()
        await apply_bet(BetAction(market_id=self.market.id, user_id=user, contestant=contestant, amount=amount,
                                  expected_version=0, action_key=f"view:{user}"))

    async def view(self, user: int = 9, **options):
        ctx = self.context(user, manager=False)
        await self.cog.final_betting_view.callback.func(self.cog, ctx, match="QF1", **options)
        return ctx

    async def press(self, panel, custom_id: str, *, user: int = 9, values=None):
        ctx = self.context(user, manager=False, component=True)
        ctx.custom_id = custom_id
        ctx.values = values or []
        callback = {"side": self.cog.final_bets_side, "match": self.cog.final_bets_match}.get(
            custom_id.rsplit("|", 1)[1], self.cog.final_bets_page)
        await callback.callback.func(self.cog, ctx)
        return ctx

    @staticmethod
    def lines(payload) -> list[str]:
        return payload.kwargs["embed"].description.splitlines()

    async def test_bets_show_while_betting_is_open_and_list_each_side_by_stake(self):
        await self.bet("101", self.left, 1000)
        await self.bet("102", self.left, 3000)
        await self.bet("103", self.right, 2000)
        # Betting is casual, so bets show while the market is still open.
        live = self.lines((await self.view()).send.await_args)
        self.assertTrue(live[0].endswith(f"** · 6,000 {TOKEN_EMOJI}"))
        self.assertEqual(live[2], f"Open · 2 bets · 4,000 {TOKEN_EMOJI} (67%)")

        await close_market(self.market.id)
        # Public by default, like the other view commands; hidden keeps it private.
        self.assertTrue((await self.view(hidden=True)).send.await_args.kwargs["ephemeral"])
        panel = (await self.view()).send.await_args
        self.assertFalse(panel.kwargs["ephemeral"])
        self.assertEqual(panel.kwargs["embed"].title, "**QF1 · Bets on Player 1**")
        lines = self.lines(panel)
        self.assertTrue(lines[0].endswith(f"** · 6,000 {TOKEN_EMOJI}"))
        # The title already names the match, so the line leaves out the board's `QF1` code.
        self.assertFalse(lines[0].startswith("`QF1`"))
        self.assertEqual(lines[2], f"Closed · 2 bets · 4,000 {TOKEN_EMOJI} (67%)")
        # Largest stake first.
        self.assertIn(bettor("102"), lines[4])
        self.assertTrue(lines[4].startswith("1. ") and lines[4].endswith(f"· 3,000 {TOKEN_EMOJI}"))
        self.assertIn(bettor("101"), lines[5])
        matches, select, pager = panel.kwargs["components"]
        self.assertEqual([option.label for option in select.components[0].options],
                         ["Bets on Player 1 (2)", "Bets on Player 8 (1)"])
        self.assertEqual([(button.label, button.disabled) for button in pager.components],
                         [("◀️️", True), ("1/1", False), ("▶️", True)])

        other = await self.press(panel, select.components[0].custom_id, values=["1"])
        right = other.edit_origin.await_args
        self.assertEqual(right.kwargs["embed"].title, "**QF1 · Bets on Player 8**")
        self.assertEqual(self.lines(right)[2], f"Closed · 1 bet · 2,000 {TOKEN_EMOJI} (33%)")

        stranger = await self.press(panel, select.components[0].custom_id, user=5, values=["1"])
        self.assertIn("another user's components", stranger.send.await_args.args[0])
        stranger.edit_origin.assert_not_awaited()

    async def test_the_match_select_switches_between_markets(self):
        await self.bet("101", self.left, 1000)
        await close_market(self.market.id)
        later = await open_market(self.final, "QF2")
        await apply_bet(BetAction(market_id=later.id, user_id="101", contestant=later.contestants[1], amount=500,
                                  expected_version=0, action_key="view:later"))
        current = await open_market(self.final, "QF3")
        await close_market(later.id)

        panel = (await self.view()).send.await_args
        menu = panel.kwargs["components"][0].components[0]
        self.assertEqual(menu.placeholder, "🔍 Select a match")
        self.assertEqual([(option.label, option.description, option.default) for option in menu.options],
                         [("QF1 · Player 1 vs. Player 8", "Closed", True),
                          ("QF2 · " + " vs. ".join(f"Player {user}" for user in later.contestants), "Closed", False),
                          ("QF3 · " + " vs. ".join(f"Player {user}" for user in current.contestants), "Open", False)])

        switched = (await self.press(panel, menu.custom_id, values=[later.id])).edit_origin.await_args
        self.assertEqual(switched.kwargs["embed"].title, f"**QF2 · Bets on Player {later.contestants[0]}**")
        self.assertEqual([option.default for option in switched.kwargs["components"][0].components[0].options],
                         [False, True, False])

    async def test_a_paid_market_shows_each_winners_profit(self):
        await self.bet("101", self.left, 1000)
        await self.bet("102", self.left, 3000)
        await self.bet("103", self.right, 2000)
        await self.bet("104", self.right, 2000)
        await close_market(self.market.id)
        await set_settlement_intent(self.market.id, 1, winner=self.left)
        while await advance_settlement(self.market.id):
            pass
        self.assertEqual((await FinalBettingMarket.get(self.market.id)).state, "PAID")

        panel = (await self.view()).send.await_args
        lines = self.lines(panel)
        self.assertIn(f"users/{self.left}?tab=wishlist>)** {WIN_EMOJI}", lines[0])
        self.assertIn(f"users/{self.right}?tab=wishlist>)** {LOSS_EMOJI}", lines[0])
        # The 8,000 pool pays the winners in proportion to their 1,000 and 3,000 stakes.
        self.assertTrue(lines[4].endswith(f"· 3,000 {TOKEN_EMOJI} → +3,000 {TOKEN_EMOJI}"))
        self.assertTrue(lines[5].endswith(f"· 1,000 {TOKEN_EMOJI} → +1,000 {TOKEN_EMOJI}"))

        losers = await self.press(panel, panel.kwargs["components"][1].components[0].custom_id, values=["1"])
        self.assertTrue(all("→" not in line for line in self.lines(losers.edit_origin.await_args)))

    async def test_pages_of_fifteen_step_and_jump(self):
        for index in range(17):
            await self.bet(str(200 + index), self.left, 100 + index)
        await close_market(self.market.id)
        panel = (await self.view()).send.await_args
        self.assertEqual(len(self.lines(panel)[4:]), 15)
        pager = panel.kwargs["components"][2].components
        self.assertEqual([(button.label, button.disabled) for button in pager], [("◀️️", True), ("1/2", False), ("▶️", False)])

        second = (await self.press(panel, pager[2].custom_id)).edit_origin.await_args
        self.assertEqual([line.split(".")[0] for line in self.lines(second)[4:]], ["16", "17"])
        self.assertEqual([(button.label, button.disabled) for button in second.kwargs["components"][2].components],
                         [("◀️️", False), ("2/2", False), ("▶️", True)])

        jump = self.context(9, manager=False, component=True)
        jump.custom_id = pager[1].custom_id
        await self.cog.final_bets_jump.callback.func(self.cog, jump)
        modal_id = jump.send_modal.await_args.args[0].custom_id
        for value, expected in (("3", "Page must be between 1 and 2."), ("2", None)):
            with self.subTest(page=value):
                modal, transport = self.library_context(modal_id, modal=True)
                await self.cog.final_bets_jump_page.callback.func(self.cog, modal, page=value)
                if expected:
                    reply = transport.http.post_followup.await_args.args[0]
                    self.assertEqual(reply["content"], f"{ERROR_EMOJI} {expected}")
                    self.assertEqual(reply["flags"], int(ipy.MessageFlags.EPHEMERAL))
                    transport.http.edit_interaction_message.assert_not_awaited()
                else:
                    edit = transport.http.edit_interaction_message.await_args.kwargs
                    self.assertEqual(edit["message_id"], "@original")
                    payload = edit["payload"]
                    self.assertTrue(payload["embeds"][0]["description"].splitlines()[4].startswith("16. "))

    async def test_empty_bets_keep_filters_and_disable_the_pager(self):
        payload = (await self.view()).send.await_args
        self.assertIn("No bets on this player.", self.lines(payload))
        matches, sides, pager = payload.kwargs["components"]
        self.assertFalse(matches.components[0].disabled)
        self.assertFalse(sides.components[0].disabled)
        self.assertTrue(all(button.disabled for button in pager.components))
