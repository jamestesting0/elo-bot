import interactions as ipy


class ChannelLookupUnverified(RuntimeError):
    """Discord did not verify access to an existing channel."""


async def fetch_existing_channel(bot: ipy.Client, channel_id: int) -> ipy.BaseChannel | None:
    """Check Discord, not the cache. Only a definitive missing channel returns None."""
    try:
        channel = await bot.fetch_channel(channel_id, force=True)
    except ipy.errors.NotFound:
        # Client.fetch_channel normally normalizes a 404 to None.
        return None
    # The SDK cache converts Forbidden into a bare BaseChannel without real channel data.
    if type(channel) is ipy.BaseChannel:
        raise ChannelLookupUnverified(f"Discord did not verify access to channel {channel_id}.")
    return channel
