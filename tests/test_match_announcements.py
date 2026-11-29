import unittest
from types import SimpleNamespace

import interactions as ipy

from elo_bot.features.matches.announcements import (
    ANNOUNCEMENT_FIELDS, THREAD_FIELDS, announcement_embed, clan_value, host_value, match_embed, set_fields,
    update_announcement,
)


def names(embed: ipy.Embed) -> list[str]:
    return [field.name for field in embed.fields]


class TestMatchAnnouncementFields(unittest.TestCase):
    def test_unset_host_and_clan_are_left_out_of_new_embeds(self):
        embed = announcement_embed("**Match Scheduled**", players="A vs. B", host=host_value(None, None),
                                   time="<t:1:F>", host_clan=clan_value(None), color=0)
        self.assertEqual(names(embed), ["**Players**", "**Time**"])
        self.assertIsNone(embed.description)
        thread = match_embed("**Match Scheduled**", THREAD_FIELDS, {"**Time**": "<t:1:F>", "**Host**": None,
                                                                    "**Host Clan**": "[Clan](link)"}, color=0)
        self.assertEqual(names(thread), ["**Time**", "**Host Clan**"])

    def test_set_values_are_inserted_in_canonical_order(self):
        embed = announcement_embed("**Match Scheduled**", players="A vs. B", host=None, time="<t:1:F>",
                                   host_clan=None, color=0)
        set_fields(embed, ANNOUNCEMENT_FIELDS, {"**Host Clan**": "[Clan](link)"})
        self.assertEqual(names(embed), ["**Players**", "**Time**", "**Host Clan**"])
        set_fields(embed, ANNOUNCEMENT_FIELDS, {"**Host**": "Host"})
        self.assertEqual(names(embed), ["**Players**", "**Host**", "**Time**", "**Host Clan**"])
        set_fields(embed, ANNOUNCEMENT_FIELDS, {"**Host**": "New Host"})
        self.assertEqual([field.value for field in embed.fields], ["A vs. B", "New Host", "<t:1:F>", "[Clan](link)"])

    def test_cleared_values_remove_their_field(self):
        embed = announcement_embed("**Match Started**", players="A vs. B", host="Host", time="<t:1:F>",
                                   host_clan="[Clan](link)", color=0)
        set_fields(embed, ANNOUNCEMENT_FIELDS, {"**Host**": None})
        self.assertEqual(names(embed), ["**Players**", "**Time**", "**Host Clan**"])

    def test_legacy_announcement_gets_the_current_layout_without_losing_time(self):
        legacy = ipy.Embed(title="**Match Scheduled**", description="Spectate in the host clan. Host: Old.",
                           fields=[ipy.EmbedField("**Players**", "A vs. B"), ipy.EmbedField("**Time**", "<t:1:F>"),
                                   ipy.EmbedField("**Host Clan**", "Not assigned"),
                                   ipy.EmbedField("**Notes**", "Stake offered")])
        update_announcement(legacy, host="Host", host_clan=None)
        self.assertIsNone(legacy.description)
        self.assertEqual([(field.name, field.value) for field in legacy.fields], [
            ("**Players**", "A vs. B"), ("**Host**", "Host"), ("**Time**", "<t:1:F>"), ("**Notes**", "Stake offered"),
        ])

    def test_legacy_thread_placeholders_are_dropped_when_another_field_changes(self):
        thread = ipy.Embed(title="**Match Scheduled**", fields=[
            ipy.EmbedField("**Time**", "<t:1:F>"), ipy.EmbedField("**Host**", "Not assigned"),
            ipy.EmbedField("**Host Clan**", "Not assigned")])
        set_fields(thread, THREAD_FIELDS, {"**Host Clan**": "[Clan](link)"})
        self.assertEqual([(field.name, field.value) for field in thread.fields],
                         [("**Time**", "<t:1:F>"), ("**Host Clan**", "[Clan](link)")])

    def test_values_link_the_host_and_clan(self):
        self.assertEqual(host_value(None, "9"), "**[❌Invalid Helper](<https://discordapp.com/users/9?tab=wishlist>)**")
        self.assertEqual(clan_value(SimpleNamespace(name="Clan", share_link="https://clan")), "[Clan](https://clan)")
