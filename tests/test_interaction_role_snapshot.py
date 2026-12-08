"""A component click keeps the roles its own payload carried, whatever later interactions do to the cached member."""
import unittest

import interactions as ipy

from elo_bot.discord.interactions import RoleSnapshotComponentContext, payload_roles


def click(*roles: int) -> dict:
    return {
        "id": "1", "application_id": "2", "type": 3, "token": "t", "version": 1, "guild_id": "50",
        "channel_id": "60", "locale": "en-US", "entitlements": [], "authorizing_integration_owners": {},
        "member": {"user": {"id": "5", "username": "m", "discriminator": "0", "avatar": None},
                   "roles": [str(role) for role in roles], "joined_at": "2024-01-01T00:00:00+00:00",
                   "permissions": "0"},
        "data": {"custom_id": "x", "component_type": 2},
        "message": {"id": "9", "channel_id": "60", "content": "", "timestamp": "2026-01-01T00:00:00+00:00",
                    "type": 0, "embeds": [], "components": [],
                    "author": {"id": "2", "username": "b", "discriminator": "0", "avatar": None}},
    }


class TestInteractionRoleSnapshot(unittest.TestCase):
    def test_a_click_keeps_its_payload_roles_after_a_later_click_refreshes_the_member(self) -> None:
        client = ipy.Client()
        first = RoleSnapshotComponentContext.from_dict(client, click(7, 8))
        later = RoleSnapshotComponentContext.from_dict(client, click(8))

        self.assertIs(first.author, later.author)
        self.assertFalse(first.author.has_role(7))
        self.assertEqual(payload_roles(first), frozenset({7, 8}))
        self.assertEqual(payload_roles(later), frozenset({8}))

    def test_a_plain_context_has_no_recorded_roles(self) -> None:
        self.assertIsNone(payload_roles(ipy.ComponentContext.from_dict(ipy.Client(), click(7))))


if __name__ == "__main__":
    unittest.main()
