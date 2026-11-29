import asyncio
import logging
import secrets
from datetime import datetime, timezone
from hashlib import sha256
from time import time

import interactions as ipy
from pymongo.errors import PyMongoError

from elo_bot.config.ids import BASE_SUBMISSION_CHANNEL, COMMAND_CHANNEL
from elo_bot.db import PendingBaseSubmission
from elo_bot.db.base_submission_models import SubmissionAcceptance, SubmissionDelivery
from elo_bot.discord.mentions import mention_user
from elo_bot.discord.message_edits import MessageEditUnconfirmed, edit_channel_message
from elo_bot.features.base_submission.models import ResolutionDecision
from elo_bot.features.base_submission.presentation import (
    build_resolution_embed,
    build_review_components,
    mark_review_embed,
)


def pending_delivery_filter(now: float) -> dict:
    """Saved decisions whose review edit or submitter notice is unconfirmed and still within the retry window."""
    return {
        "resolution.phase": {"$in": ["accepted", "rejected"]},
        "resolution_delivery.retry_until": {"$gt": now},
        "$or": [{"resolution_delivery.review_published": False},
                {"resolution_delivery.notification_message_id": None}],
    }


async def deliver_submission_resolution(
    bot: ipy.Client, submission: PendingBaseSubmission, decision: ResolutionDecision,
    message: ipy.Message | None = None, guild: ipy.Guild | None = None,
) -> tuple[bool, bool]:
    delivery = submission.resolution_delivery
    if not isinstance(delivery, SubmissionDelivery):
        await _publish_submission_resolution(bot, submission, decision, message, guild)
        return True, True
    published = delivery.review_published
    if not published:
        try:
            async with asyncio.timeout(30):
                await _publish_submission_resolution(bot, submission, decision, message, guild, confirm=True)
                published = await submission.update_delivery(expected={}, review_published=True)
        except (ipy.errors.HTTPException, MessageEditUnconfirmed, PyMongoError, TimeoutError):
            logging.warning("Base review %s publication remains pending", submission.id, exc_info=True)
    notified = delivery.notification_message_id is not None
    if not notified:
        try:
            async with asyncio.timeout(60):
                notified = await _deliver_submission_notice(bot, submission, decision)
        except (ipy.errors.HTTPException, MessageEditUnconfirmed, PyMongoError, TimeoutError):
            logging.warning("Base review %s notice remains pending", submission.id, exc_info=True)
    return published, notified


async def _publish_submission_resolution(
    bot: ipy.Client, submission: PendingBaseSubmission, decision: ResolutionDecision,
    message: ipy.Message | None, guild: ipy.Guild | None, *, confirm: bool = False,
) -> None:
    if message is None or guild is None:
        if submission.review_channel_id not in (None, str(BASE_SUBMISSION_CHANNEL)):
            raise MessageEditUnconfirmed("Unexpected base review channel")
        channel = await bot.fetch_channel(BASE_SUBMISSION_CHANNEL)
        guild = getattr(channel, "guild", None)
        if guild is None or not callable(getattr(guild, "fetch_member", None)):
            raise MessageEditUnconfirmed("Original base review guild is unavailable")
        if message is None:
            if not callable(getattr(channel, "fetch_message", None)):
                raise MessageEditUnconfirmed("Original base review channel cannot fetch messages")
            message = await channel.fetch_message(int(submission.id), force=True)
            if getattr(getattr(message, "author", None), "id", None) != bot.user.id:
                raise MessageEditUnconfirmed("Original base review message is unavailable")
    resolution = submission.resolution
    user_ids = {submission.submitter_id, resolution.reviewer_id}
    builder_id = resolution.builder_id if isinstance(resolution, SubmissionAcceptance) else submission.builder_id
    if builder_id:
        user_ids.add(builder_id)
    members = await asyncio.gather(*(guild.fetch_member(user_id) for user_id in user_ids))
    names = {user_id: mention_user(member, user_id, mention_type="Builder" if user_id == builder_id else "Player")
             for user_id, member in zip(user_ids, members)}
    await edit_channel_message(
        message,
        embed=mark_review_embed(submission, decision, resolution.reviewer_id, names),
        components=build_review_components(disabled=True),
        require_confirmation=confirm,
    )


async def _deliver_submission_notice(
    bot: ipy.Client, submission: PendingBaseSubmission, decision: ResolutionDecision,
) -> bool:
    delivery = submission.resolution_delivery
    now = time()
    if delivery.notification_claim and delivery.notification_claim_expires > now:
        return False
    claim = secrets.token_hex(16)
    expected = {"notification_claim": delivery.notification_claim, "notification_message_id": None}
    if not await submission.update_delivery(
        expected=expected, notification_claim=claim, notification_claim_expires=now + 120,
    ):
        return False
    owns_claim = {"notification_claim": claim}
    try:
        message = await _send_submission_notice(bot, submission, decision, delivery, owns_claim)
        if message is None:
            raise MessageEditUnconfirmed("Discord did not confirm the submitter notice")
        return await submission.update_delivery(
            expected=owns_claim, notification_message_id=str(message.id),
            notification_claim=None, notification_claim_expires=0,
        )
    finally:
        if submission.resolution_delivery.notification_claim == claim:
            await submission.update_delivery(
                expected=owns_claim, notification_claim=None, notification_claim_expires=0,
            )


async def _send_submission_notice(
    bot: ipy.Client, submission: PendingBaseSubmission, decision: ResolutionDecision,
    previous: SubmissionDelivery, owns_claim: dict,
) -> ipy.Message | None:
    submitter = await bot.fetch_user(int(submission.submitter_id))
    if submitter is None:
        raise MessageEditUnconfirmed("The submitter is unavailable")
    embed = build_resolution_embed(submission, decision)
    reference = f"`{submission.id}`"
    embed.add_field(name="Review ID", value=reference)
    nonce = sha256(f"base-review:{submission.id}".encode()).hexdigest()[:24]

    async def recover(channel):
        if previous.notification_attempted_at is None:
            return None
        if not callable(getattr(channel, "history", None)):
            raise MessageEditUnconfirmed("Submitter notice history is unavailable")
        start = ipy.Snowflake.from_datetime(
            datetime.fromtimestamp(previous.notification_attempted_at - 5, timezone.utc),
        )
        async for posted in channel.history(limit=0, after=start):
            if getattr(posted.author, "id", None) == bot.user.id and (str(posted.nonce) == nonce or any(
                field.name == "Review ID" and field.value == reference
                for item in posted.embeds for field in item.fields
            )):
                return posted
        return None

    if not previous.notification_fallback:
        if previous.notification_attempted_at is not None:
            existing = await recover(await submitter.fetch_dm())
            if existing is not None:
                return existing
        if not await submission.update_delivery(expected=owns_claim, notification_attempted_at=time()):
            return None
        try:
            return await submitter.send(embed=embed, nonce=nonce, enforce_nonce=True)
        except ipy.errors.Forbidden:
            # Forbidden is a definite rejection, not an ambiguous delivery.
            if not await submission.update_delivery(
                expected=owns_claim, notification_fallback=True, notification_attempted_at=None,
            ):
                return None

    channel = await bot.fetch_channel(COMMAND_CHANNEL)
    if not callable(getattr(channel, "send", None)):
        raise MessageEditUnconfirmed("Submitter notice fallback channel cannot send messages")
    if previous.notification_fallback and (existing := await recover(channel)) is not None:
        return existing
    if not await submission.update_delivery(expected=owns_claim, notification_attempted_at=time()):
        return None
    return await channel.send(
        f"{submitter.mention}\n*This message is sent here because you have disabled direct messages.*",
        embed=embed, nonce=nonce, enforce_nonce=True,
        allowed_mentions=ipy.AllowedMentions(users=[int(submission.submitter_id)]),
    )
