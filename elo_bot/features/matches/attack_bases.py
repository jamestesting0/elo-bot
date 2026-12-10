import random
from datetime import datetime

import interactions as ipy
from pydantic import BaseModel, Field
from pymongo.asynchronous.client_session import AsyncClientSession

from elo_bot.config.emojis import IMPORTANT_EMOJI, ERROR_EMOJI
from elo_bot.config.presentation import FOOTER_TEXT, UNAVAILABLE_IMAGE
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.db import BaseLayout, BaseLink, Match, Player
from elo_bot.discord import runtime
from elo_bot.core.finals import is_final_match, FinalError
from elo_bot.features.bases.layouts.queries import MIN_RANKED_BASE_DEFENSES, base_performance
from elo_bot.features.matches.base_history import attack_time, final_base_history
from elo_bot.features.matches.base_selection import district_base_quality, ensure_secondary_base_index, get_base_quality
from elo_bot.features.matches.helper_base_rotation import rotate_helper_bases
from elo_bot.features.finals.lifecycle import ongoing_final
from elo_bot.features.finals.matches import require_current_match, require_ongoing_match
from elo_bot.features.finals.persistence import transaction
from elo_bot.features.finals.scout_images import request_scout_views


# Last-attack values for ranking exposure: never attacked, then attacked in a record written before
# attack times were stored (so older than any dated attack), then the attack time itself.
UNSEEN_ATTACK = -1


class _BaseCandidate(BaseModel):
    link: str
    image_url: str
    quality: str
    records: list = Field(default_factory=list)


class _RankedBaseCandidate(_BaseCandidate):
    builder_id: str | None = None


async def _ongoing_base_links(player_id: str) -> list[str]:
    links = []
    for match in await Match.find({"participants.user_id": player_id}).to_list():
        opponent = next(p for p in match.participants if p.user_id != player_id)
        links.extend(base.link for base in opponent.bases if base)
    return links


async def assign_bases(bot: ipy.Client, token: str, player: int, opponent: int) -> None:
    match = await Match.find_one(Match.token == token)
    player_user = await bot.fetch_user(match.participants[player].user_id)
    opponent_user = await bot.fetch_user(match.participants[opponent].user_id)
    await choose_bases(token, player_user, opponent_user)


async def choose_live_bases(match: Match) -> Match:
    if all(all(p.bases) for p in match.participants):
        return match
    ids = [participant.user_id for participant in match.participants]
    player = await Player.find_one(Player.user_id == ids[0])
    opponent = await Player.find_one(Player.user_id == ids[1])
    qualities = get_base_quality(player, opponent, match)
    for defender in (0, 1):
        match = await ensure_secondary_base_index(match, defender, *qualities)
    return await rotate_helper_bases(match, (1, 0), qualities)


def missing_bases_message(match: Match, sides: tuple[int, ...] = (0, 1)) -> str | None:
    missing = []
    for index, district in enumerate(match.final_districts):
        for side in sides:
            bases = match.participants[side].bases
            if index >= len(bases) or not bases[index] or not bases[index].link:
                missing.append(district)
                break
    if not missing:
        return None
    where = ("any district" if len(missing) == len(match.final_districts)
             else ", ".join(f"**{district}**" for district in missing))
    if is_final_match(match):
        return (f"{ERROR_EMOJI} No eligible Excellent Helper base is available for {where}. "
                "If submissions are open, use `/match base submit`.")
    return f"{ERROR_EMOJI} No base is available for {where}. Players can submit their own with `/match base submit`."


async def choose_bases(token: str, player: ipy.User, opponent: ipy.User,
                       return_match_data: bool = False) -> list[ipy.Embed] | Match:
    # determine the quality of the bases
    player_doc = await Player.find_one(Player.user_id == str(player.id))
    opponent_doc = await Player.find_one(Player.user_id == str(opponent.id))
    match = await Match.find_one(Match.token == token)
    final = is_final_match(match)
    if final:
        await require_ongoing_match(match)
    primary_quality, secondary_quality = get_base_quality(player_doc, opponent_doc, match)

    opponent_index = next(i for i, participant in enumerate(match.participants)
                          if participant.user_id == str(opponent.id))
    match = await ensure_secondary_base_index(match, opponent_index, primary_quality, secondary_quality)
    if final:
        async def draw(session):
            edition = await ongoing_final(match.final_id, session=session)
            current = await Match.get(match.id, session=session)
            if current is None:
                raise FinalError("This Final match is unavailable.")
            require_current_match(edition, current)
            used = set(edition.used_helper_base_links or ())
            if edition.used_helper_base_links is None:
                previous = await Match.find({"final_id": match.final_id}, session=session).to_list()
                used.update(base.link for prior in previous for side in prior.participants
                            for base in side.bases if base and base.base_quality)
            embeds, assigned = await _select_bases(current, player, opponent_index, primary_quality,
                                                   secondary_quality, used, session=session)
            if assigned:
                result = await Match.get_pymongo_collection().update_one({
                    "_id": current.id, "final_result_id": None, "final_result_operation": None,
                    **dict.fromkeys(assigned),
                }, {"$set": assigned, "$inc": {"final_base_page_revision": 1}}, session=session)
                if not result.matched_count:
                    raise FinalError("The match changed. Its bases were not changed.")
            if assigned or edition.used_helper_base_links is None:
                await edition.set({"used_helper_base_links": sorted(used)}, session=session)
            return current, embeds, bool(assigned)

        match, embeds, assigned = await transaction(draw)
        if assigned and (bot := getattr(runtime, "bot", None)) is not None:
            request_scout_views(bot, match.id, opponent_index)
    else:
        match = await rotate_helper_bases(match, (opponent_index,), (primary_quality, secondary_quality))
        if return_match_data:
            return match
        embeds = [_base_image_embed(district, base.image) for district, base in zip(
            match.final_districts, match.participants[opponent_index].bases, strict=True,
        ) if base]
    return match if return_match_data else embeds


def _base_image_embed(district: str, image_url: str | None = None) -> ipy.Embed:
    embed = ipy.Embed(
        title=f"**{district}**",
        footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()), color=embed_color(),
    )
    if image_url:
        embed.set_image(image_url)
    return embed


async def _select_bases(match: Match, player: ipy.User, opponent_index: int, primary_quality: str,
                        secondary_quality: str, used_helper_links: set[str], *,
                        session: AsyncClientSession | None = None):
    seed = match.participants[opponent_index].secondary_base_index
    embeds = []
    index = -1
    now = datetime.now().timestamp()
    player_id = str(player.id)
    opponent_participant = match.participants[opponent_index]
    player_participant = next(p for p in match.participants if p.user_id == player_id)
    assigned = {}
    on_going_bases: list[str] | None = None
    final_history: tuple[dict[str, float], dict[str, int]] | None = None
    for base in opponent_participant.bases:
        index += 1
        embed = _base_image_embed(match.final_districts[index])

        # determine the base quality in case the players have different base quality
        if index == seed:
            base_quality = secondary_quality
        else:
            base_quality = primary_quality

        if not base:
            bases_for_opponent = [b.link for b in player_participant.bases if b]

            if on_going_bases is None:
                on_going_bases = await _ongoing_base_links(player_id)

            district = match.final_districts[index]
            base_quality = district_base_quality(district, base_quality)
            pool = (
                BaseLayout.district == district,
                BaseLayout.quality == base_quality,
                BaseLayout.expiration_date > now,
            )
            ranked = await BaseLayout.find(
                *pool, {f"records.{MIN_RANKED_BASE_DEFENSES - 1}": {"$exists": True}}, session=session,
            ).project(_RankedBaseCandidate).to_list()
            ranked.sort(key=lambda layout: (base_performance(layout.records), layout.link))
            # Used links still count toward the cutoff, so they cannot promote lower-ranked bases.
            cutoff = (len(ranked) + 1) // 2
            excluded = used_helper_links.union(bases_for_opponent, on_going_bases)
            bases_filtered = [layout for layout in ranked[:cutoff]
                              if layout.builder_id != player_id and layout.link not in excluded]

            # no available base for the player
            if not bases_filtered:
                embed.set_image(UNAVAILABLE_IMAGE)
                embed.description = f"{IMPORTANT_EMOJI} Base missing.\n"
                continue

            if final_history is None:
                final_history = await final_base_history(player_id)
            final_hits, final_usage = final_history or ({}, {})

            def latest_player_attack_timestamp(base_layout: _BaseCandidate) -> int | float:
                latest_timestamp = final_hits.get(base_layout.link, UNSEEN_ATTACK)
                for record in base_layout.records:
                    if not isinstance(record, (list, tuple)) or not record or str(record[0]) != player_id:
                        continue

                    latest_timestamp = max(latest_timestamp, attack_time(record))

                return latest_timestamp

            # only bases tied for the player's oldest last hit are eligible, so unseen bases come first.
            bases_with_last_hit = [(base, latest_player_attack_timestamp(base)) for base in bases_filtered]
            oldest_last_hit = min(timestamp for _, timestamp in bases_with_last_hit)
            oldest_bases = [base for base, timestamp in bases_with_last_hit if timestamp == oldest_last_hit]

            # favor the least-used bases; equal usage is ordered randomly so input order cannot decide the shortlist.
            finalists = sorted(oldest_bases, key=lambda base: (
                len(base.records) + final_usage.get(base.link, 0), random.random()))[:3]

            # relative weights give 50/25/25 with three finalists and normalize for smaller pools.
            chosen_base = random.choices(finalists, weights=[2, 1, 1][:len(finalists)], k=1)[0]

            # set the bases for the opponent
            embed.set_image(chosen_base.image_url)
            opponent_participant.bases[index] = BaseLink(
                link=chosen_base.link,
                image=chosen_base.image_url,
                base_quality=chosen_base.quality,
            )
            used_helper_links.add(chosen_base.link)
            assigned[f"participants.{opponent_index}.bases.{index}"] = opponent_participant.bases[index].model_dump()
        else:
            embed.set_image(base.image)

        embeds.append(embed)

    return embeds, assigned
