from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from tests.integration._final_fixture import FinalScenarioCase
from elo_bot.extensions.final import FinalCommands
from elo_bot.extensions.match import MatchCommands
from elo_bot.extensions.tokens import TokenCommands
from elo_bot.config.ids import FINAL_CHANNEL, LVL1_ROLES, LVL2_ROLES
from elo_bot.config.game import DISTRICT_CODES
from elo_bot.config.emojis import ERROR_EMOJI, LOSS_EMOJI, STAR_EMOJI, SUCCESS_EMOJI, TOKEN_EMOJI, WIN_EMOJI
from elo_bot.core.finals import FINAL_DISTRICTS
from elo_bot.features.finals.lifecycle import confirm_bracket, final_for_view
from elo_bot.features.finals.matches import bind_thread, prepare_match, schedule_final_match
from elo_bot.features.finals.profile_ui import profile_view
from elo_bot.features.finals.bracket_editor import editor_view
from elo_bot.features.finals.bracket import automatic_pairs
from elo_bot.db.final_draft_models import FinalResultDraft
from elo_bot.features.finals.results import FinalResultSubmission, submit_result
from elo_bot.features.finals.leaderboards import FinalBoardRow, final_board_text
from elo_bot.features.tokens.bets import BetAction, apply_bet, open_market, void_market
from elo_bot.features.tokens.presentation import bet_review
from elo_bot.features.tokens.round_betting import publish_betting_round, round_betting_components
from elo_bot.features.tokens.wallets import adjust_balance
from elo_bot.db import EloFinal, Match, Player
from elo_bot.db.final_models import FinalMatchResult, FinalPlayerProfile
from elo_bot.db.token_models import FinalBet, FinalBettingMarket, TokenLedgerEntry, TokenWallet


class TestFinalUIConsistency(FinalScenarioCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for target, payload in (
            ("elo_bot.features.finals.publication.render_bracket", b"bracket-image"),
            ("elo_bot.features.finals.prediction_board.render_bracket", b"bracket-image"),
            ("elo_bot.extensions.final.views.render_bracket", b"bracket-image"),
            ("elo_bot.extensions.final.predictions.render_bracket", b"bracket-image"),
            ("elo_bot.features.finals.result_publication.render_scoreboard", b"scoreboard-image"),
            ("elo_bot.extensions.final.views.render_scoreboard", b"scoreboard-image"),
            ("elo_bot.features.finals.head_to_head.render_head_to_head", b"h2h-image"),
        ):
            patcher = patch(target, return_value=payload)
            patcher.start()
            self.addCleanup(patcher.stop)
        sleep_patch = patch("elo_bot.discord.message_edits._sleep", new=AsyncMock())
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)
        self.final = await confirm_bracket(await self.roster(8), "manager")
        source = await prepare_match(self.final, "QF1")
        source = await schedule_final_match(source, 2000000000)
        await source.set({"thread": "777"})
        await bind_thread(self.final, source, "777")
        self.final = await final_for_view()
        self.bot = MagicMock(ext={}, user=SimpleNamespace(id=42))
        self.cog = FinalCommands(self.bot)
        self.match_cog = MatchCommands(self.bot)
        self.ctx = self.context()
        node = self.final.nodes["QF1"]
        self.ctx.custom_id = f"finalres|{self.final.id}|QF1|9|0|{node.contestant_revision}|{node.attempt}|-|0"
        self.confirmation = self.context()
        self.message = SimpleNamespace(id=123, timestamp=datetime(2026, 11, 19), edited_timestamp=None)
        self.ctx.send.return_value = self.message
        message = MagicMock(id=888, pin=AsyncMock(), edit=AsyncMock())
        channel = MagicMock(send=AsyncMock(return_value=message), fetch_message=AsyncMock(return_value=message))
        channel.guild.fetch_member = AsyncMock(return_value=None)
        self.bot.fetch_channel = AsyncMock(return_value=channel)

    def context(self, user=9):
        ctx = MagicMock(id=100, guild_id=self.final.guild_id, channel=MagicMock(id=self.final.channel_id),
            send=AsyncMock(), defer=AsyncMock(), edit=AsyncMock(), edit_origin=AsyncMock(), send_modal=AsyncMock())
        ctx.author.id = user
        ctx.guild.fetch_member = AsyncMock(return_value=None)
        ctx.author.mention = f"<@{user}>"
        ctx.author.has_role.side_effect = lambda role: role in LVL1_ROLES or role in LVL2_ROLES
        return ctx

    async def submit(self):
        await self.cog.final_result_modal.callback.func(self.cog, self.ctx,
            player1="\n".join(["3.100"] * 7), player2="\n".join(["2.80"] * 7))

    async def confirm(self, *, cancel=False):
        draft = await FinalResultDraft.find_all().sort("-_id").first_or_none()
        self.confirmation.custom_id = f"final{'cancel' if cancel else 'confirm'}|{draft.id}"
        await self.cog.final_result_confirmation.callback.func(self.cog, self.confirmation)

    async def test_preview_is_ephemeral_and_confirmation_commits_once_before_success(self):
        before = [player.model_dump() for player in await Player.find_all().to_list()]

        await self.submit()
        self.assertEqual(await FinalMatchResult.count(), 0)
        self.assertEqual((await final_for_view()).nodes["QF1"].result_version, 0)
        preview = self.ctx.send.await_args
        self.assertTrue(preview.kwargs["ephemeral"])
        self.assertEqual([button.label for button in preview.kwargs["components"][-1].components], ["Cancel", "Confirm"])
        embed = preview.kwargs["embed"]
        rows = [line for line in embed.description.splitlines() if any(district in line for district in FINAL_DISTRICTS)]
        self.assertEqual(len(rows), 7)
        for district in FINAL_DISTRICTS:
            row = next(line for line in rows if district in line)
            self.assertIn(f"3{STAR_EMOJI} 100%", row)
            self.assertIn(f"2{STAR_EMOJI} 80%", row)
        self.assertEqual(next(field.value for field in embed.fields if field.name.strip("*_") == "Total"),
                         f"21{STAR_EMOJI} 700% — 14{STAR_EMOJI} 560%")
        self.assertIn(str(WIN_EMOJI), embed.description.splitlines()[0])
        self.assertNotIn("Revision", [field.name.strip("*_") for field in preview.kwargs["embed"].fields])

        async def success(**kwargs):
            self.assertEqual(await FinalMatchResult.count(), 1)
            self.assertEqual((await final_for_view()).nodes["QF1"].result_version, 1)
            self.assertIn("advances to SF1.", kwargs["content"])
            self.assertEqual(kwargs["components"], [])
            self.assertNotIn("Official result", [field.name.strip("*_") for field in kwargs["embed"].fields])

        self.confirmation.edit_origin.side_effect = success
        await self.confirm()
        self.confirmation.defer.assert_awaited_once_with(edit_origin=True)
        self.assertEqual(before, [player.model_dump() for player in await Player.find_all().to_list()])

    async def test_cancel_and_timeout_leave_results_and_profiles_unchanged(self):
        profiles = [row.model_dump() for row in await FinalPlayerProfile.find_all().to_list()]
        await self.submit()
        await self.confirm(cancel=True)
        self.assertEqual(self.confirmation.edit_origin.await_args.kwargs["content"],
                         f"{SUCCESS_EMOJI} Submission cancelled.")
        self.assertEqual(self.confirmation.edit_origin.await_args.kwargs["components"], [])
        await self.submit()
        draft = await FinalResultDraft.find_all().sort("-_id").first_or_none()
        await draft.set({"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
        await self.confirm()
        self.assertIn("expired", self.confirmation.edit_origin.await_args.kwargs["content"])
        self.assertTrue(self.confirmation.edit_origin.await_args.kwargs["content"].startswith(str(ERROR_EMOJI)))
        self.assertEqual(self.confirmation.edit_origin.await_args.kwargs["components"], [])
        self.assertEqual(await FinalMatchResult.count(), 0)
        self.assertEqual(profiles, [row.model_dump() for row in await FinalPlayerProfile.find_all().to_list()])
        self.bot.fetch_channel.assert_not_awaited()

    async def test_stale_pairing_and_revoked_role_reject_confirmation(self):
        await self.submit()
        await EloFinal.get_pymongo_collection().update_one({"_id": self.final.id},
            {"$inc": {"nodes.QF1.contestant_revision": 1}})
        await self.confirm()
        self.assertIn("match changed", self.confirmation.edit_origin.await_args.kwargs["content"])
        self.assertEqual(await FinalMatchResult.count(), 0)
        await EloFinal.get_pymongo_collection().update_one({"_id": self.final.id},
            {"$inc": {"nodes.QF1.contestant_revision": -1}})
        self.confirmation.author.has_role.return_value = False
        self.confirmation.author.has_role.side_effect = None
        await self.submit()
        await self.confirm()
        self.assertTrue(self.confirmation.edit_origin.await_args.kwargs["content"].startswith(str(ERROR_EMOJI)))
        self.assertEqual(self.confirmation.edit_origin.await_args.kwargs["components"], [])
        self.assertEqual(await FinalMatchResult.count(), 0)

    async def test_invalid_scores_do_not_open_confirmation_and_database_failure_has_no_success(self):
        await self.cog.final_result_modal.callback.func(self.cog, self.ctx, player1="3.100", player2="2.80")
        self.assertEqual(await FinalResultDraft.count(), 0)
        await self.submit()
        await self.client.admin.command({"configureFailPoint": "failCommand", "mode": {"times": 1},
            "data": {"failCommands": ["insert"], "errorCode": 2}})
        try:
            await self.confirm()
        finally:
            await self.client.admin.command({"configureFailPoint": "failCommand", "mode": "off"})
        self.assertIn("Could not confirm the save", self.confirmation.edit_origin.await_args.kwargs["content"])
        self.assertTrue(self.confirmation.edit_origin.await_args.kwargs["content"].startswith(str(ERROR_EMOJI)))
        self.assertEqual(await FinalMatchResult.count(), 0)
        self.bot.fetch_channel.assert_not_awaited()

    async def test_profile_and_board_use_established_labels_without_refresh_or_revision(self):
        user = ipy.User.from_dict({"id": "1", "username": "james", "global_name": "James",
                                   "discriminator": "0", "avatar": None}, self.bot)
        embed, controls = await profile_view(self.final, user, "9", guild=self.ctx.guild)
        self.assertEqual(embed.title, "**Final Profile**")
        self.assertEqual((embed.author.name, embed.author.url, embed.author.icon_url),
                         ("James", "https://discord.com/users/1", user.display_avatar.url))
        self.assertIsNone(embed.thumbnail)
        self.ctx.guild.fetch_member.return_value = SimpleNamespace(
            id=1, display_name="James in Elo", display_avatar=SimpleNamespace(url="https://cdn.discordapp.com/guild-avatar.png"))
        self.ctx.custom_id = controls[0].components[0].custom_id
        self.ctx.values = [str(self.final.season_number)]
        await self.cog.final_profile_navigation.callback.func(self.cog, self.ctx)
        edited = self.ctx.edit_origin.await_args.kwargs["embed"]
        self.assertEqual((edited.author.name, edited.author.url, edited.author.icon_url),
                         ("James in Elo", "https://discord.com/users/1", "https://cdn.discordapp.com/guild-avatar.png"))
        self.assertTrue(all("**" in field.name for field in embed.fields))
        text = "\n".join(field.value for field in embed.fields)
        self.assertIn("**Avg. Stars:** 0.00", text)
        self.assertIn("**Avg. Destruction:** 0.00%", text)
        self.assertIn("No bets.", text)
        self.assertEqual(len(controls), 1)
        self.assertTrue(all(field.name.startswith("__**") for field in embed.fields))
        self.assertEqual(embed.description.splitlines()[0], "[#P1](https://link.clashofclans.com/en?action=OpenPlayerProfile&tag=%23P1)")
        row = FinalBoardRow("9", 2, 1, "Season 7 Final", eligible=3)
        self.assertEqual(final_board_text([row], "Predictions"),
                         "🥇 **[❌Invalid Player](<https://discordapp.com/users/9>)** `2/3` → `66.67%`")
        self.assertEqual(final_board_text([FinalBoardRow("9", 5000, 1, "Lifetime")], "Tokens"),
                         f"🥇 **[❌Invalid Player](<https://discordapp.com/users/9>)** `5,000` {TOKEN_EMOJI}")
        self.final.manual_draft = automatic_pairs(self.final)
        pairing, rows = editor_view(self.final, {})
        self.assertEqual(pairing.title, "**Bracket**")
        self.assertEqual(pairing.author.name, "Season 7 Final")
        self.assertEqual(len(rows[0].components[0].options), 8)

    async def test_history_arrows_page_jump_boundaries_and_owner_preserve_results(self):
        node = self.final.nodes["QF1"]
        for version in range(3):
            await submit_result(FinalResultSubmission(final_id=self.final.id, node_id=node.id,
                actor_id="manager", operation_key=f"pages:{version}", expected_version=version,
                contestant_revision=node.contestant_revision, attempt=node.attempt,
                scores={node.contestants[0]: ["3.100"] * 7, node.contestants[1]: ["2.80"] * 7},
                reason=f"Correction {version}" if version else None))
            await self.cog._recover(await final_for_view())
        before = [row.model_dump() for row in await FinalMatchResult.find_all().to_list()]
        await self.cog.final_matches.callback.func(self.cog, self.ctx, player=MagicMock(id=1), final_season=7)
        player_page = self.ctx.send.await_args.kwargs
        self.assertEqual([button.label for button in player_page["components"]], ["◀️️", "1/1", "▶️"])
        self.assertEqual([button.disabled for button in player_page["components"]], [True, False, True])
        self.assertEqual([field.name for field in player_page["embed"].fields], ["**Total**"])
        self.assertNotIn("Correction", player_page["embed"].description)
        self.assertEqual([row["reason"] for row in before], [None, "Correction 1", "Correction 2"])
        await self.cog.final_matches.callback.func(self.cog, self.ctx, final_season=7)
        payload = self.ctx.send.await_args.kwargs
        self.assertEqual([button.label for button in payload["components"]], ["◀️️", "1/3", "▶️"])
        self.assertEqual([button.style for button in payload["components"]],
                         [ipy.ButtonStyle.PRIMARY, ipy.ButtonStyle.SECONDARY, ipy.ButtonStyle.PRIMARY])
        self.assertEqual([button.disabled for button in payload["components"]], [True, False, False])
        self.assertNotIn("**History**", [field.name for field in payload["embed"].fields])
        self.assertNotIn("**Reason**", [field.name for field in payload["embed"].fields])
        self.ctx.custom_id = payload["components"][2].custom_id
        await self.cog.final_history_page.callback.func(self.cog, self.ctx)
        middle = self.ctx.edit_origin.await_args.kwargs
        self.assertEqual([button.label for button in middle["components"]], ["◀️️", "2/3", "▶️"])
        self.assertEqual([button.disabled for button in middle["components"]], [False, False, False])
        self.assertIn("**History**", [field.name for field in middle["embed"].fields])
        self.assertNotIn("**Reason**", [field.name for field in middle["embed"].fields])
        self.ctx.custom_id = middle["components"][1].custom_id
        await self.cog.final_history_jump.callback.func(self.cog, self.ctx)
        modal = self.ctx.send_modal.await_args.args[0]
        self.assertEqual(modal.title, "Jump to page")
        modal_ctx = self.context()
        modal_ctx.__class__ = ipy.ModalContext
        modal_ctx.message = self.message
        modal_ctx.custom_id = modal.custom_id
        await self.cog.final_history_jump_modal.callback.func(self.cog, modal_ctx, "3")
        modal_ctx.edit.assert_awaited_once()
        self.assertIs(modal_ctx.edit.await_args.args[0], self.message)
        last = modal_ctx.edit.await_args.kwargs
        self.assertEqual([button.label for button in last["components"]], ["◀️️", "3/3", "▶️"])
        self.assertEqual([button.disabled for button in last["components"]], [False, False, True])
        self.ctx.custom_id = last["components"][0].custom_id
        await self.cog.final_history_page.callback.func(self.cog, self.ctx)
        self.assertEqual(self.ctx.edit_origin.await_args.kwargs["components"][1].label, "2/3")
        modal_ctx.edit.reset_mock()
        await self.cog.final_history_jump_modal.callback.func(self.cog, modal_ctx, "4")
        modal_ctx.edit.assert_not_awaited()
        self.assertIn("between 1 and 3", modal_ctx.send.await_args.args[0])
        self.ctx.author.id = 8
        self.ctx.edit_origin.reset_mock()
        await self.cog.final_history_page.callback.func(self.cog, self.ctx)
        self.ctx.edit_origin.assert_not_awaited()
        self.assertIn("another user", self.ctx.send.await_args.args[0])
        await self.cog.final_history_jump.callback.func(self.cog, self.ctx)
        self.assertEqual(self.ctx.send_modal.await_count, 1)
        self.assertEqual(before, [row.model_dump() for row in await FinalMatchResult.find_all().to_list()])

    async def test_public_betting_embed_omits_saved_staff_refund_notes(self):
        market = await open_market(self.final, "QF1")
        await void_market(market.id, "manager", "Internal QA refund note")
        await self.cog._recover(await final_for_view())
        saved = await FinalBettingMarket.get(market.id)
        [board] = round_betting_components(self.final, "Quarterfinals", [saved],
                                           dict.fromkeys(saved.contestants), [])
        self.assertNotIn("REFUNDED", board[1].content)
        self.assertEqual(saved.state, "REFUNDED")
        self.assertNotIn("Internal QA", board[1].content)
        self.assertEqual(saved.void_reason, "Internal QA refund note")
        self.assertIn(f" · Refunded · 0 {TOKEN_EMOJI}", board[1].content)
        self.assertFalse(any(isinstance(part, ipy.ActionRow) for part in board))

    async def test_stale_history_arrows_disable_paging_when_no_entries_remain(self):
        self.ctx.custom_id = f"finalhist|{self.ctx.author.id}|7|-|2"
        await self.cog.final_history_page.callback.func(self.cog, self.ctx)
        final = self.ctx.edit_origin.await_args.kwargs
        self.assertEqual(final["embed"].description, "No results.")
        self.assertTrue(all(button.disabled for button in final["components"]))

        cog = TokenCommands(self.bot)
        await TokenWallet(id="998", user_id="998").insert()
        self.ctx.guild.fetch_member.return_value = ipy.User.from_dict(
            {"id": "998", "username": "Player 998", "discriminator": "0", "avatar": None}, self.bot,
        )
        self.ctx.custom_id = f"tokenpage|{self.ctx.author.id}|2|998"
        await cog.token_page.callback.func(cog, self.ctx)
        tokens = self.ctx.edit_origin.await_args.kwargs
        self.assertEqual(tokens["embed"].description, "No token activity.")
        self.assertTrue(all(button.disabled for button in tokens["components"][:3]))
        self.assertEqual((tokens["components"][3].label, tokens["components"][3].disabled), ("Back", False))

    async def test_token_history_uses_standard_arrows_and_jump_without_wallet_changes(self):
        market = await open_market(self.final, "QF1")
        for version in range(20):
            await apply_bet(BetAction(market_id=market.id, user_id="9", contestant="1", amount=100 + version,
                expected_version=version, action_key=f"token-pages:{version}"))
        before = (await TokenWallet.get("9")).model_dump()
        ledger = [row.model_dump() for row in await TokenLedgerEntry.find_all().to_list()]
        cog = TokenCommands(self.bot)
        self.ctx.custom_id = "tokenhistory|9|9"
        await cog.token_balance_control.callback.func(cog, self.ctx)
        payload = self.ctx.edit_origin.await_args.kwargs
        self.assertIn(f"-1 {TOKEN_EMOJI} · S7 QF1", payload["embed"].description)
        self.assertEqual(len(payload["embed"].description.splitlines()), 10)
        self.assertEqual(payload["embed"].description.count(":R>"), 10)
        self.assertNotIn(" tokens", payload["embed"].description)
        self.assertEqual([button.label for button in payload["components"]], ["◀️️", "1/3", "▶️", "Back"])
        self.assertEqual([button.style for button in payload["components"]],
                         [ipy.ButtonStyle.PRIMARY, ipy.ButtonStyle.SECONDARY, ipy.ButtonStyle.PRIMARY,
                          ipy.ButtonStyle.SECONDARY])
        self.assertEqual([button.disabled for button in payload["components"]], [True, False, False, False])
        self.ctx.custom_id = payload["components"][2].custom_id
        await cog.token_page.callback.func(cog, self.ctx)
        middle = self.ctx.edit_origin.await_args.kwargs
        self.assertEqual([button.label for button in middle["components"]], ["◀️️", "2/3", "▶️", "Back"])
        self.assertEqual([button.disabled for button in middle["components"]], [False, False, False, False])
        self.ctx.custom_id = middle["components"][1].custom_id
        await cog.token_jump.callback.func(cog, self.ctx)
        modal_ctx = self.context()
        modal_ctx.__class__ = ipy.ModalContext
        modal_ctx.message = self.message
        modal_ctx.custom_id = self.ctx.send_modal.await_args.args[0].custom_id
        await cog.token_jump_modal.callback.func(cog, modal_ctx, "3")
        last = modal_ctx.edit.await_args.kwargs
        self.assertEqual([button.label for button in last["components"]], ["◀️️", "3/3", "▶️", "Back"])
        self.assertEqual([button.disabled for button in last["components"]], [False, False, True, False])
        modal_ctx.edit.reset_mock()
        await cog.token_jump_modal.callback.func(cog, modal_ctx, "0")
        modal_ctx.edit.assert_not_awaited()
        self.assertIn("positive integer", modal_ctx.send.await_args.args[0])
        self.ctx.author.id = 8
        self.ctx.edit_origin.reset_mock()
        await cog.token_page.callback.func(cog, self.ctx)
        self.ctx.edit_origin.assert_not_awaited()
        self.assertIn("another user", self.ctx.send.await_args.args[0])
        self.assertEqual(before, (await TokenWallet.get("9")).model_dump())
        self.assertEqual(ledger, [row.model_dump() for row in await TokenLedgerEntry.find_all().to_list()])

    async def test_token_history_navigation_keeps_the_selected_wallet_and_invoker(self) -> None:
        for amount in range(101, 111):
            await adjust_balance("7", amount, "9", f"view-other:{amount}")
        target = ipy.User.from_dict({"id": "7", "username": "nasa", "discriminator": "0", "avatar": None}, self.bot)
        self.ctx.guild.fetch_member.return_value = target
        self.ctx.author.has_role.side_effect = lambda _: False
        cog = TokenCommands(self.bot)

        self.ctx.custom_id = "tokenhistory|9|7"
        await cog.token_balance_control.callback.func(cog, self.ctx)
        first = self.ctx.edit_origin.await_args.kwargs
        self.assertEqual(first["components"][3].custom_id, "tokenbalance|9|7")
        self.assertEqual(first["embed"].title, "**Token History**")
        self.assertEqual(first["embed"].author.name, "nasa")
        self.assertEqual(first["embed"].author.url, "https://discord.com/users/7")
        self.assertFalse(first["embed"].fields)
        self.assertIsNone(first["embed"].thumbnail)
        self.assertIn(f"+110 {TOKEN_EMOJI}", first["embed"].description)

        self.ctx.custom_id = first["components"][2].custom_id
        await cog.token_page.callback.func(cog, self.ctx)
        last = self.ctx.edit_origin.await_args.kwargs
        self.assertEqual(last["components"][1].label, "2/2")
        self.assertIn(f"+5,000 {TOKEN_EMOJI}", last["embed"].description)

        self.ctx.custom_id = last["components"][1].custom_id
        await cog.token_jump.callback.func(cog, self.ctx)
        modal_ctx = self.context()
        modal_ctx.__class__ = ipy.ModalContext
        modal_ctx.guild.fetch_member.return_value = target
        modal_ctx.message = self.message
        modal_ctx.custom_id = self.ctx.send_modal.await_args.args[0].custom_id
        await cog.token_jump_modal.callback.func(cog, modal_ctx, "1")
        self.assertEqual(modal_ctx.edit.await_args.kwargs["embed"].to_dict(), first["embed"].to_dict())

        target_ctx = self.context(user=7)
        target_ctx.custom_id = first["components"][2].custom_id
        await cog.token_page.callback.func(cog, target_ctx)
        target_ctx.edit_origin.assert_not_awaited()
        self.assertTrue(target_ctx.send.await_args.kwargs["ephemeral"])
        self.assertIsNone(await TokenWallet.get("9"))

    async def test_bet_review_shows_profit_and_required_debt_without_changing_the_bet(self):
        market = await open_market(self.final, "QF1")
        await apply_bet(BetAction(market_id=market.id, user_id="7", contestant=market.contestants[1], amount=200,
            expected_version=0, action_key="review:opponent"))
        await apply_bet(BetAction(market_id=market.id, user_id="9", contestant="1", amount=100,
            expected_version=0, action_key="review:existing"))
        market = await FinalBettingMarket.get(market.id)
        before = (await FinalBet.find_one({"user_id": "9"})).model_dump()
        wallet = (await TokenWallet.get("9")).model_dump()
        embed, controls = await bet_review(market, "9", "1", 300, 1, guild=self.ctx.guild)
        self.assertEqual(embed.description, f"**[❌Invalid Player](<https://discordapp.com/users/1>)** · 300 {TOKEN_EMOJI}")
        self.assertEqual([(field.name, field.value) for field in embed.fields],
                         [("**Estimated Profit**", f"200 {TOKEN_EMOJI}")])
        self.assertEqual([button.label for button in controls], ["Confirm Bet", "Back"])
        self.assertEqual(before, (await FinalBet.find_one({"user_id": "9"})).model_dump())
        self.assertEqual(wallet, (await TokenWallet.get("9")).model_dump())
        self.ctx.custom_id = f"betopen|{market.id}"
        await self.cog.bet_open.callback.func(self.cog, self.ctx)
        chooser = self.ctx.send.await_args.kwargs["embed"]
        self.assertEqual([(field.name, field.value) for field in chooser.fields][0], ("**Estimated Profit**", f"200 {TOKEN_EMOJI}"))
        self.assertEqual(chooser.fields[1].name, "**Available Tokens**")
        self.assertIn(f"100 {TOKEN_EMOJI}", chooser.description)
        await TokenWallet.get_pymongo_collection().update_one({"_id": "9"}, {"$set": {"balance": -100}})
        debt_review, _ = await bet_review(market, "9", "1", 50, 1, guild=self.ctx.guild)
        self.assertEqual([(field.name, field.value) for field in debt_review.fields],
                         [("**Estimated Profit**", f"200 {TOKEN_EMOJI}"), ("**Debt**", f"100 {TOKEN_EMOJI}")])
        cancellation, cancel_controls = await bet_review(market, "9", "1", 0, 1, guild=self.ctx.guild)
        self.assertEqual(cancellation.description, f"Cancel bet · Refund: 100 {TOKEN_EMOJI}")
        self.assertEqual([(field.name, field.value) for field in cancellation.fields],
                         [("**Debt**", f"100 {TOKEN_EMOJI}")])
        self.assertEqual(cancel_controls[0].label, "Cancel Bet")
        self.assertEqual(before, (await FinalBet.find_one({"user_id": "9"})).model_dump())
        self.assertEqual((await TokenWallet.get("9")).balance, -100)

    async def base_setup(self):
        self.enterContext(patch("elo_bot.extensions.match.bases.store_scout_image",
                                new=AsyncMock(side_effect=lambda _bot, link, _by, ctx: f"https://cdn.example/{link[-6:]}.webp")))
        source = await prepare_match(self.final, "QF1")
        await source.set({"thread": "777"})
        ctx = self.context(int(source.participants[0].user_id))
        message = SimpleNamespace(id=888, author=SimpleNamespace(id=42), pinned=True,
            embeds=[ipy.Embed(fields=[ipy.EmbedField(name=str(n), value="value") for n in range(4)])],
            edit=AsyncMock(), components=[ipy.ActionRow(ipy.Button(label="Submit Result",
                style=ipy.ButtonStyle.GRAY, custom_id=f"submit_button|{source.token}"))])
        ctx.channel = MagicMock(id=777, fetch_message=AsyncMock(return_value=message),
                                fetch_pinned_messages=AsyncMock(return_value=[message]))
        await source.set({"thread_message_id": 888})
        return source, ctx, message

    async def test_recent_matches_show_opponent_and_latest_seven_district_totals(self):
        node = self.final.nodes["QF1"]
        own, opponent = node.contestants
        before = [player.model_dump() for player in await Player.find_all().to_list()]
        for version in (0, 1):
            await submit_result(FinalResultSubmission(final_id=self.final.id, node_id=node.id,
                actor_id="manager", operation_key=f"recent:{version}", expected_version=version,
                contestant_revision=node.contestant_revision, attempt=node.attempt,
                scores={own: ["3.100" if version == 0 else "2.80"] * 7,
                        opponent: ["2.80" if version == 0 else "3.100"] * 7},
                reason="Correct the test scores" if version else None))
            await self.cog._recover(await final_for_view())
        embed, _ = await profile_view(await final_for_view(), MagicMock(id=int(own), avatar=None), "9",
                                     guild=self.ctx.guild)
        recent = next(field for field in embed.fields if "Recent Matches" in field.name)
        self.assertEqual(recent.name, "__**Recent Matches**__")
        self.assertEqual(recent.value.count("vs."), 1)
        self.assertIn(f"vs. **[❌Invalid Player](<https://discordapp.com/users/{opponent}>)**", recent.value)
        self.assertIn(f"({LOSS_EMOJI})", recent.value)
        self.assertNotIn("Loss", recent.value)
        self.assertIn("560% - 21", recent.value)
        self.assertIn("700%", recent.value)
        self.assertNotIn("revision", recent.value.lower())
        self.assertEqual(await FinalMatchResult.count(), 2)
        self.assertEqual(before, [player.model_dump() for player in await Player.find_all().to_list()])

    async def test_command_saves_and_replaces_all_seven_bases_before_publication(self):
        source, ctx, message = await self.base_setup()
        before = [player.model_dump() for player in await Player.find_all().to_list()]
        for index, district in enumerate(source.final_districts):
            link = f"https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%{DISTRICT_CODES[district]}%3ATEST"
            await self.match_cog.match_base_submit.callback.func(self.match_cog, ctx, link)
            saved = await Match.get(source.id)
            self.assertEqual(saved.participants[0].bases[index].link, link)
            self.assertIn("Base submitted", ctx.send.await_args.args[0])
        replacement = saved.participants[0].bases[6].link.replace("TEST", "REPLACED")
        await self.match_cog.match_base_submit.callback.func(self.match_cog, ctx, replacement)
        self.assertEqual((await Match.get(source.id)).participants[0].bases[6].link, replacement)
        self.assertEqual((await Match.get(source.id)).final_base_page_revision, 8)
        self.assertTrue(all(base is None for base in (await Match.get(source.id)).participants[1].bases))
        self.assertEqual(before, [player.model_dump() for player in await Player.find_all().to_list()])
        self.assertEqual(message.edit.await_count, 8)

        self.bot.fetch_user = AsyncMock(return_value=ctx.author)
        await self.match_cog.match_base_view.callback.func(self.match_cog, ctx)
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])
        self.assertEqual(ctx.send.await_args.kwargs["embeds"][6].description, f"[Base Link]({replacement})")

    async def test_base_command_rejects_foreign_finished_and_concurrent_changes(self):
        source, ctx, message = await self.base_setup()
        link = f"https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%{DISTRICT_CODES[source.final_districts[6]]}%3ATEST"
        ctx.author.id = 9
        await self.match_cog.match_base_submit.callback.func(self.match_cog, ctx, link)
        self.assertIn("Only the players", ctx.send.await_args.args[0])
        ctx.author.id = int(source.participants[0].user_id)
        await source.set({"final_result_id": "test-result"})
        await self.match_cog.match_base_submit.callback.func(self.match_cog, ctx, link)
        self.assertIn("finished", ctx.send.await_args.args[0])
        await source.set({"final_result_id": None})

        collection = Match.get_pymongo_collection()
        update_one = collection.update_one

        async def concurrent_update(query, update, **kwargs):
            if "final_base_page_revision" in query:
                await update_one({"_id": source.id}, {"$inc": {"final_base_page_revision": 1}})
            return await update_one(query, update, **kwargs)

        with patch.object(collection, "update_one", side_effect=concurrent_update):
            await self.match_cog.match_base_submit.callback.func(self.match_cog, ctx, link)
        self.assertIn("not saved", ctx.send.await_args.args[0])
        self.assertTrue(all(base is None for base in (await Match.get(source.id)).participants[0].bases))
        message.edit.assert_not_awaited()

    async def test_base_delivery_failure_retains_saved_base_and_old_modal_is_retired(self):
        source, ctx, message = await self.base_setup()
        link = f"https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%{DISTRICT_CODES[source.final_districts[6]]}%3ATEST"
        message.edit.side_effect = ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden"))
        await self.match_cog.match_base_submit.callback.func(self.match_cog, ctx, link)
        self.assertEqual((await Match.get(source.id)).participants[0].bases[6].link, link)
        self.assertIn("Base saved.", ctx.send.await_args.args[0])
        ctx.custom_id = f"submit_bases|{source.token}"
        await self.match_cog.submit_bases_button.callback.func(self.match_cog, ctx)
        ctx.send_modal.assert_not_awaited()
        self.assertIn("`/match base submit`", ctx.send.await_args.args[0])
        self.assertEqual((await Match.get(source.id)).participants[0].bases[6].link, link)

    async def test_announcement_targets_final_channel_and_reuses_stored_channel_on_retry(self):
        await self.final.set({"channel_id": 123})
        market = await open_market(self.final, "QF1")
        message = SimpleNamespace(id=888, edit=AsyncMock(), attachments=[])
        channel = MagicMock(id=FINAL_CHANNEL, send=AsyncMock(return_value=message),
                            fetch_message=AsyncMock(return_value=message))
        channel.guild.fetch_member = AsyncMock(return_value=None)
        self.bot.fetch_channel = AsyncMock(return_value=channel)
        await publish_betting_round(self.bot, self.final, "Quarterfinals")
        self.bot.fetch_channel.assert_awaited_once_with(FINAL_CHANNEL)
        card, row = channel.send.await_args.kwargs["components"]
        self.assertEqual(row.components[0].placeholder, "⚔️ Choose a match")
        self.assertEqual(row.components[0].options[0].value, market.id)
        self.assertIn(f"· Open · 0 {TOKEN_EMOJI}", card[1].content)
        stored = (await final_for_view()).betting_posts["Quarterfinals"]
        self.assertEqual(stored.channel_id, FINAL_CHANNEL)
        await self.final.set({"channel_id": 456})
        await market.set({"state": "CLOSED"})
        await publish_betting_round(self.bot, self.final, "Quarterfinals")
        self.assertEqual(self.bot.fetch_channel.await_args.args[0], FINAL_CHANNEL)
        channel.send.assert_awaited_once()
