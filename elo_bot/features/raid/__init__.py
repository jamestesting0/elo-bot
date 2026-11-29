import interactions as ipy


RAID_POST_COMMAND = "open-raid-post"
RAID_POST_FOOTER = "Report any scammers via support tickets."
_RAID_POST_FIELDS = frozenset(("**CH Level**", "**Capital Trophies**", "**Available Slots**", "**Join Method**"))


def raid_post_interaction(message: ipy.Message, bot_id: int):
    if message.author.id != bot_id:
        return None
    if (interaction := message.interaction) is not None:
        if interaction.type == ipy.InteractionType.APPLICATION_COMMAND and interaction.name == RAID_POST_COMMAND:
            return interaction
        return None
    metadata = message.interaction_metadata
    if metadata is not None and metadata.type == ipy.InteractionType.APPLICATION_COMMAND:
        # Modern metadata carries the interaction type and user but no command name.
        for embed in message.embeds:
            if (embed.footer and embed.footer.text == RAID_POST_FOOTER
                    and _RAID_POST_FIELDS <= {field.name for field in embed.fields}):
                return metadata
    return None
