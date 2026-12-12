from dataclasses import dataclass
from time import time

import interactions as ipy
from pymongo.asynchronous.client_session import AsyncClientSession

from elo_bot.config.emojis import IMPORTANT_EMOJI, SUCCESS_EMOJI
from elo_bot.core.finals import FinalError, is_final_match
from elo_bot.core.match_results import is_match_finished
from elo_bot.db import Match, Player
from elo_bot.discord.mentions import mention_user
from elo_bot.features.finals.scouting import scout_opens_at
from elo_bot.features.matches.attack_bases import draw_final_bases
from elo_bot.features.matches.base_selection import get_base_quality, pick_secondary_index
from elo_bot.features.matches.helper_base_rotation import draw_normal_bases, run_pool_draw
from elo_bot.features.matches.timing import hosting_started


@dataclass(frozen=True)
class BaseAssignment:
    match: Match
    before: dict[int, tuple[bool, ...]]

    def added(self, attacker: int) -> bool:
        bases = self.match.participants[1 - attacker].bases
        return any(base and not existed for base, existed in zip(bases, self.before[attacker], strict=True))


def check_assignment(match: Match, attackers: tuple[int, ...], thread_created: float) -> None:
    if len(match.participants) != 2 or not all(match.final_districts):
        raise FinalError("Wait until the match districts are confirmed.")
    if (is_match_finished(match) or match.result_operation or match.final_result_operation
            or match.autowin_winner_id):
        raise FinalError("This match has ended or a result is being recorded.")
    now = time()
    for side in attackers:
        player = match.participants[side]
        defender = match.participants[1 - side]
        if (hosting_started(match, side if match.is_war else None) or any(player.result)
                or match.final_started_times[side] is not None):
            raise FinalError(f"Player {side + 1} has already started or finished.")
        if player.base_store or player.opponent_bases_stored:
            raise FinalError(f"Player {side + 1} already has a base storage reservation.")
        if is_final_match(match):
            opens = scout_opens_at(match, side)
            if opens is None or now < opens:
                raise FinalError(f"Scouting is not open for Player {side + 1}.")
        elif (match.base_submission and defender.submit_bases is not False and not all(defender.bases)
              and now < thread_created + 12 * 3600):
            raise FinalError(f"Player {2 - side} is still submitting bases. Try again after the submission window.")


async def assign_for_attackers(source: Match, attackers: tuple[int, ...], thread_created: float) -> BaseAssignment:
    async def draw(session: AsyncClientSession) -> BaseAssignment:
        match = await Match.get(source.id, session=session)
        if (not match or match.thread != source.thread or match.final_districts != source.final_districts
                or [p.user_id for p in match.participants] != [p.user_id for p in source.participants]):
            raise FinalError("The match changed. Run `/match base assign` again.")
        check_assignment(match, attackers, thread_created)
        before = {side: tuple(bool(b) for b in match.participants[1 - side].bases) for side in attackers}
        defenders = tuple(1 - side for side in attackers if not all(before[side]))
        if not defenders:
            return BaseAssignment(match, before)
        if is_final_match(match):
            await draw_final_bases(match, defenders, session)
        else:
            if match.primary_base_quality and match.secondary_base_quality:
                qualities = match.primary_base_quality, match.secondary_base_quality
            else:
                players = [await Player.find_one(Player.user_id == p.user_id, session=session)
                           for p in match.participants]
                if not all(players):
                    raise FinalError("A player profile is missing. Could not determine the base tiers.")
                qualities = get_base_quality(*players)
            seeds = {}
            for side in defenders:
                if match.participants[side].secondary_base_index is None:
                    try:
                        index = await pick_secondary_index(match, side, *qualities, session=session)
                    except ValueError as error:
                        raise FinalError(str(error)) from error
                    match.participants[side].secondary_base_index = index
                    seeds[f"participants.{side}.secondary_base_index"] = index
            if seeds:
                saved = await Match.get_pymongo_collection().update_one(
                    {"_id": match.id}, {"$set": seeds}, session=session,
                )
                if not saved.matched_count:
                    raise FinalError("The match changed before bases could be assigned.")
            await draw_normal_bases(match, defenders, session, qualities)
        return BaseAssignment(match, before)

    return await run_pool_draw(draw)


def may_view_assignment(match: Match, side: int, user_id: str, owner_id: str) -> bool:
    host = match.hosts[side if match.is_war else 0]
    return user_id in (host, owner_id) and all(user_id != p.user_id for p in match.participants)


def assignment_receipt(result: BaseAssignment, names: dict[int, str], actor: str, owner: str) -> dict:
    match = result.match
    sections = []
    buttons = []
    for side, before in result.before.items():
        bases = match.participants[1 - side].bases
        player = mention_user(None, match.participants[side].user_id, display_name=names[side],
                              include_wishlist_tab=True)
        if not all(bases):
            heading = f"{IMPORTANT_EMOJI} **Bases incomplete for** {player}"
        elif result.added(side):
            heading = f"{SUCCESS_EMOJI} **Bases assigned for** {player}"
        else:
            heading = f"{SUCCESS_EMOJI} **Bases already set for** {player}"
        lines = [heading]
        if not all(before):
            for district, base, existed in zip(match.final_districts, bases, before, strict=True):
                status = "Already set" if existed else "Assigned" if base else "**Unfilled**"
                lines.append(f"{district} · {status}")
        sections.append("\n".join(lines))
        if any(bases) and may_view_assignment(match, side, actor, owner):
            buttons.append(ipy.Button(
                style=ipy.ButtonStyle.SECONDARY,
                label="View Bases" if len(result.before) == 1 else f"View Bases · {names[side]}",
                custom_id=f"assigned_bases|{actor}|{match.id}|{side}",
            ))
    return {"content": "\n\n".join(sections), "ephemeral": True,
            "components": [ipy.ActionRow(*buttons)] if buttons else [],
            "allowed_mentions": ipy.AllowedMentions.none()}
