from hashlib import sha256
from secrets import token_hex
import logging

import anyio
import interactions as ipy
from beanie import PydanticObjectId
from pymongo.errors import PyMongoError
import json

from elo_bot.features.finals.rendering import render_bracket
from elo_bot.core.finals import FinalError
from elo_bot.discord.mentions import fetch_members, member_usernames
from elo_bot.discord.message_edits import MessageEditUnconfirmed
from elo_bot.discord.files import memory_file
from elo_bot.db import EloFinal
from elo_bot.features.finals.bracket_ui import bracket_controls, bracket_embed
from elo_bot.features.finals.lifecycle import refresh_display_names, reload_final
from elo_bot.features.finals.labels import PairingActivity, final_player_link, pairing_activity
from elo_bot.features.finals.posts import PUBLICATION_LOCKS, PostContent, PostReference, locate_post, publish_post
from elo_bot.features.finals.predictions import submitted_predictions


async def bracket_signature(final: EloFinal, submitted: int | None = None,
                            activity: PairingActivity | None = None) -> str:
    """Fingerprint everything the public bracket post shows, including its predictions line and live matches."""
    if submitted is None:
        submitted = await submitted_predictions(final)
    if activity is None:
        activity = await pairing_activity(final)
    # Bump "presentation" whenever the post's layout changes so recovery edits existing posts.
    # 11: the match select lists the newest round first.
    content = {"presentation": 11, "season": final.season_number, "state": final.state, "champion": final.champion,
               "live": sorted(activity.live), "war": sorted(activity.war),
               "names": final.player_nicknames, "nickname_overrides": sorted(final.nickname_overrides), "active": final.active,
               "predictions": [final.predictions_ever_opened, final.prediction_state, submitted],
               "nodes": {key: node.model_dump(mode="json") for key, node in final.nodes.items()}}
    return sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def _bracket_reference(bot: ipy.Client, final: EloFinal) -> PostReference:
    nonce = final.bracket_send_nonce or sha256(f"final-bracket|{final.id}".encode()).hexdigest()[:24]
    return PostReference(nonce, bot.user.id, final.bracket_message_id, final.bracket_send_attempted)


async def release_missing_bracket(bot: ipy.Client, final: EloFinal) -> bool:
    """Forget an ongoing Final's deleted bracket post so it can be posted again.

    The replacement gets a new send nonce: Discord may answer a repeated nonce with the deleted message.
    """
    async with PUBLICATION_LOCKS.setdefault(str(final.id), anyio.Lock()):
        final = await reload_final(final)
        if not final.active or final.state in {"CANCELLING", "CANCELLED"} or not final.nodes:
            return False
        try:
            channel = await bot.fetch_channel(final.channel_id)
            if channel is None:
                raise FinalError("The Final channel is unavailable.")
            if await locate_post(channel, _bracket_reference(bot, final)) is not None:
                return False
        except ipy.errors.HTTPException as error:
            raise FinalError("The bracket post could not be checked. Use `/final recover` again.") from error
        await _forget_bracket_post(final)
        return True


async def _forget_bracket_post(final: EloFinal, **also: str | None) -> bool:
    """Let the next publication send a new bracket post, under a new nonce; False if the bracket post changed.

    ``also`` sets further fields in the same write.
    """
    forgotten = await EloFinal.get_pymongo_collection().update_one({
        "_id": final.id, "bracket_message_id": final.bracket_message_id,
        "bracket_send_nonce": final.bracket_send_nonce,
    }, {"$set": {"bracket_message_id": None, "bracket_send_attempted": False, "bracket_send_nonce": token_hex(12),
                 **also}})
    return bool(forgotten.matched_count)


async def repost_bracket(bot: ipy.Client, final: EloFinal, round_name: str) -> tuple[bool, str | None]:
    """Post the bracket again at the bottom of the Final channel when a later round starts, then delete the old post.

    Match announcements push the bracket up the channel. Each round reposts it once: the round is claimed in the same
    write that releases the old post, so a retried or concurrent round start does not post it again. If nothing was
    posted, the old post stays the bracket and the error is raised. Once the new post exists, the old one is deleted
    even if a later step failed. Returns whether this call posted it, and a note if only the old post could not be
    deleted.
    """
    lock = PUBLICATION_LOCKS.setdefault(str(final.id), anyio.Lock())
    async with lock:
        final = await reload_final(final)
        if final.bracket_reposted_round == round_name or not final.bracket_message_id or not final.active:
            return False, None
        old_id, old_nonce, previous_round = final.bracket_message_id, final.bracket_send_nonce, final.bracket_reposted_round
        if not await _forget_bracket_post(final, bracket_reposted_round=round_name):
            raise FinalError("The bracket changed while it was being posted again. Start the round again.")

    async def keep_old_post() -> bool:
        """Point back at the old post if nothing was posted; the round can then repost on its next start."""
        async with lock:
            if (await reload_final(final)).bracket_message_id is not None:
                return False
            await EloFinal.get_pymongo_collection().update_one(
                {"_id": final.id, "bracket_message_id": None, "bracket_reposted_round": round_name},
                {"$set": {"bracket_message_id": old_id, "bracket_send_attempted": True,
                          "bracket_send_nonce": old_nonce, "bracket_reposted_round": previous_round}})
            return True

    try:
        message = await publish_bracket(bot, final, allow_create=True)
    except FinalError:
        if not await keep_old_post():
            # The new post exists and only a later step failed; /final recover finishes it. The old post goes now.
            await _delete_bracket_post(bot, final, old_id)
        raise
    if message is None:
        # The Final was cancelled meanwhile, so no new post was made.
        await keep_old_post()
        return False, None
    return True, await _delete_bracket_post(bot, final, old_id)


async def _delete_bracket_post(bot: ipy.Client, final: EloFinal, message_id: str) -> str | None:
    try:
        channel = await bot.fetch_channel(final.channel_id)
        old = await channel.fetch_message(int(message_id)) if channel else None
        if old is not None:
            await old.delete()
    except ipy.errors.HTTPException:
        logging.exception("Could not delete the previous bracket post %s of Final %s", message_id, final.id)
        return "The bracket was posted again, but the previous bracket post could not be deleted."
    return None


async def publish_bracket(bot: ipy.Client, final: EloFinal, *, allow_create: bool = True) -> ipy.Message | None:
    async with PUBLICATION_LOCKS.setdefault(str(final.id), anyio.Lock()):
        final = await reload_final(final)
        collection = EloFinal.get_pymongo_collection()
        allow_create = allow_create and final.active and final.state != "CANCELLING"
        if not allow_create and not (final.bracket_message_id or final.bracket_send_attempted):
            await collection.update_one({"_id": final.id, "revision": final.revision},
                                        {"$set": {"publication_pending": False, "publication_error": None}})
            return None
        try:
            channel = await bot.fetch_channel(final.channel_id)
            guild = getattr(channel, "guild", None)
            if guild is None:
                raise FinalError("The Final channel is unavailable.")
            members = await fetch_members(guild, final.entrant_ids)
            final = await refresh_display_names(final, members)
            submitted = await submitted_predictions(final)
            activity = await pairing_activity(final)
            signature = await bracket_signature(final, submitted, activity)
            content_filter = {"_id": final.id, "state": final.state, "champion": final.champion,
                              "player_nicknames": final.player_nicknames, "active": final.active,
                              "nickname_overrides": final.nickname_overrides or {"$in": [[], None]},
                              "prediction_state": final.prediction_state,
                              "nodes": {key: node.model_dump() for key, node in final.nodes.items()}}
            names = {user: final_player_link(final, user, member) for user, member in members.items()}
            embed = bracket_embed(final, names, submitted, activity)
            render_error = None
            rendered = None
            if final.nodes:
                try:
                    rendered = await anyio.to_thread.run_sync(render_bracket, final, None, None,
                                                              member_usernames(members))
                    embed.set_image(url="attachment://bracket.png")
                except FinalError as error:
                    render_error = str(error)
                    embed.add_field(name="**Image**", value=render_error)
            reference = _bracket_reference(bot, final)
            claimed = await collection.update_one(content_filter, {"$set": {
                "publication_pending": True, "bracket_send_attempted": True, "bracket_send_nonce": reference.nonce,
            }})
            if not claimed.matched_count:
                raise FinalError("The bracket changed while rendering. Refresh to publish its current state.")
            file = memory_file(rendered, "bracket.png") if rendered else None
            message = await publish_post(channel, reference, PostContent(embed, await bracket_controls(final, activity), file),
                                         allow_create=allow_create)
            await collection.update_one({"_id": final.id}, {"$set": {
                "bracket_message_id": str(message.id) if message is not None else None,
                "bracket_send_attempted": message is not None,
            }})
            if message is None:
                render_error = None
            elif not message.pinned and final.active and final.state != "CANCELLING" and (allow_create or final.publication_pending):
                await message.pin()
            if await submitted_predictions(final) != submitted:
                raise FinalError("Predictions changed during publication. Its update remains pending.")
            published = await collection.update_one(content_filter, {"$set": {
                "bracket_signature": signature, "publication_pending": bool(render_error),
                "publication_error": render_error,
            }})
            if not published.matched_count:
                raise FinalError("The bracket changed during publication. Its update remains pending.")
            return message
        except (ipy.errors.HTTPException, FinalError, MessageEditUnconfirmed) as error:
            await collection.update_one({"_id": final.id}, {"$set": {
                "publication_pending": True, "publication_error": str(error),
            }})
            raise FinalError("Bracket publication is incomplete. Use `/final recover`.") from error


async def refresh_bracket(bot: ipy.Client, final_id: str) -> None:
    """Show a committed match start or abort on the bracket now; Final recovery republishes it if this fails."""
    try:
        final = await EloFinal.get(PydanticObjectId(final_id))
        if final is not None and final.bracket_message_id:
            await publish_bracket(bot, final, allow_create=False)
    except (FinalError, PyMongoError, ipy.errors.HTTPException, OSError):
        logging.exception("Bracket refresh for Final %s is pending", final_id)
