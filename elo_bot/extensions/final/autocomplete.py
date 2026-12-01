import interactions as ipy

from elo_bot.core.finals import FinalError
from elo_bot.db import EloFinal
from elo_bot.db.token_models import FinalBettingMarket
from elo_bot.extensions.final.betting import Betting
from elo_bot.features.finals.labels import pairing_label
from elo_bot.features.tokens.bet_view import VIEWABLE_STATES


class Autocomplete:
    @ipy.global_autocomplete(option_name="final_season")
    async def final_season_autocomplete(self, ctx: ipy.AutocompleteContext):
        finals = {row["season_number"] for row in await EloFinal.get_pymongo_collection().find(
            {}, {"season_number": 1}).to_list()}
        typed = ctx.input_text.strip()
        choices = [ipy.SlashCommandChoice(name=f"Season {number} Final", value=number)
                   for number in sorted(finals, reverse=True) if typed in str(number)]
        await ctx.send(choices=choices[:25])

    async def _market_choices(self, ctx: ipy.AutocompleteContext, edition: EloFinal, states: list[str], *,
                              undecided: bool = False) -> None:
        rows = await FinalBettingMarket.find({"final_id": str(edition.id), "state": {"$in": states}}).to_list()
        allowed = {(row.node_id, row.contestant_revision) for row in rows}
        nodes = [node for node in edition.nodes.values() if not node.bye and all(node.contestants)
                 and (not undecided or node.winner is None) and (node.id, node.contestant_revision) in allowed]
        choices = [ipy.SlashCommandChoice(name=pairing_label(edition, node)[:100], value=node.id)
                   for node in nodes if ctx.input_text.casefold() in pairing_label(edition, node).casefold()]
        await ctx.send(choices=choices[:25])

    async def _betting_match_choices(self, ctx: ipy.AutocompleteContext, *, for_void: bool) -> None:
        try:
            edition = await self._ongoing_edition(ctx)
        except FinalError:
            await ctx.send(choices=[])
            return
        await self._market_choices(ctx, edition, ["OPEN", "CLOSED"] if for_void else ["OPEN"], undecided=for_void)

    @Betting.final_betting_close.autocomplete("match")
    async def final_close_autocomplete(self, ctx: ipy.AutocompleteContext):
        await self._betting_match_choices(ctx, for_void=False)

    @Betting.final_betting_void.autocomplete("match")
    async def final_void_autocomplete(self, ctx: ipy.AutocompleteContext):
        await self._betting_match_choices(ctx, for_void=True)

    @Betting.final_betting_view.autocomplete("match")
    async def final_view_autocomplete(self, ctx: ipy.AutocompleteContext):
        # Bets are shown once betting closes, so only closed markets are offered.
        try:
            edition = await self._edition(ctx, ctx.kwargs.get("final_season"))
        except FinalError:
            await ctx.send(choices=[])
            return
        await self._market_choices(ctx, edition, list(VIEWABLE_STATES))
