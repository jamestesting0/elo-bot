"""`/player settings` and `/player districts`: each control's durable write and the redraw that shows it."""
import unittest
from contextlib import contextmanager
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from beanie.odm.settings.document import DocumentSettings
from pymongo.errors import OperationFailure

from elo_bot.config.emojis import ERROR_EMOJI, IMPORTANT_EMOJI
from elo_bot.config.ids import LVL3_ROLES
from elo_bot.db import Player
from elo_bot.discord.embeds import v2_footer_text
from elo_bot.extensions.player import NOT_REGISTERED, PlayerCommands
from elo_bot.features.players.preferences import BLOCKED_PER_PAGE, blocked_version
from elo_bot.features.queue.state import autoqueue_expiry, is_autoqueue_active
from tests._contexts import private_reply, private_reply_context

OWNER = "111"
NOW = 2_000_000_000


def _set_path(document: dict, path: str, value) -> None:
    *parents, leaf = path.split(".")
    for key in parents:
        document = document[int(key)] if isinstance(document, list) else document[key]
    if isinstance(document, list):
        document[int(leaf)] = value
    else:
        document[leaf] = value


def _apply(row: dict, operation: dict) -> None:
    """Apply the update operators the panels use, as Mongo would."""
    for path, value in operation.get("$set", {}).items():
        _set_path(row, path, value)
    for field, value in operation.get("$addToSet", {}).items():
        row[field] += [user for user in value["$each"] if user not in row[field]]
    for field, value in operation.get("$pull", {}).items():
        row[field] = [user for user in row[field] if user not in value["$in"]]


def _rows(components):
    return [row.components[0] for row in components]


def _lines(embed) -> dict[str, str]:
    return dict(line.removeprefix("**").split(":** ", 1) for line in embed.description.splitlines())


class Card:
    """The `/player settings` container, read the way a player sees it."""

    def __init__(self, payload: dict) -> None:
        container, *controls = payload["components"]
        self.parts = container.components
        texts = [part.content for part in self.parts if isinstance(part, ipy.TextDisplayComponent)]
        header, blocked, self.footer = texts
        title, *labels = header.splitlines()
        assert title == "**Player Settings**"
        self.lines = dict(line.removeprefix("**").split(":** ", 1) for line in labels)
        heading, *self.blocked = blocked.splitlines()
        assert heading == "**Blocked Challengers**"
        rows = [part for part in self.parts if isinstance(part, ipy.ActionRow)]
        self.pager = rows.pop() if rows else None
        assert not rows
        autoqueue, blocked_select, self.toggles = controls
        self.autoqueue, self.blocked_select = autoqueue.components[0], blocked_select.components[0]

    @property
    def preselected(self) -> list[int]:
        return [value.id for value in self.blocked_select.default_values or []]

    @property
    def page_label(self) -> str | None:
        return self.pager.components[1].label if self.pager else None


class PanelCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(Player, "_document_settings", DocumentSettings(
            name="players", use_state_management=True,
        )))
        self.row = Player.model_construct(id=OWNER, user_id=OWNER, tag="#A", elo=1000, highest_elo=1000).model_dump(by_alias=True)
        self.updates = []
        self.failure = None
        # Runs between the districts panel's read and its conditional write, as a concurrent change would.
        self.before_write = None
        self.registered = True
        self.cog = PlayerCommands(MagicMock())
        # Blocked user -> display name; users not listed are members nobody can resolve.
        self.names = {}
        self.main_member = MagicMock()
        self.main_member.has_role.side_effect = lambda role: role in LVL3_ROLES
        guild = MagicMock(fetch_member=AsyncMock(side_effect=lambda _user: self.main_member))
        self.enterContext(patch("elo_bot.extensions.player.member_guild", new=AsyncMock(return_value=guild)))
        self.enterContext(patch("elo_bot.extensions.player.fetch_members", new=AsyncMock(
            side_effect=lambda _guild, users: {user: self.member(user) for user in users})))
        self.enterContext(patch("elo_bot.extensions.player.mention_user",
                                new=lambda member, user: f"**{member.display_name}**" if member else f"<@{user}>"))
        self.cog.bot.fetch_user = AsyncMock(return_value=None)
        self.enterContext(self._database())

    def member(self, user: str) -> MagicMock | None:
        if user not in self.names:
            return None
        member = MagicMock(id=int(user))
        member.display_name = self.names[user]
        return member

    @contextmanager
    def _database(self):
        async def update(document: Player, *operations, **_kwargs) -> Player:
            operation = {}
            for part in operations:
                operation.update(deepcopy(dict(part)))
            self.updates.append(operation)
            if self.failure is not None:
                raise self.failure
            _apply(self.row, operation)
            for name, value in Player.model_validate(self.row).__dict__.items():
                setattr(document, name, value)
            return document

        def load(*_args):
            return Player.model_validate(deepcopy(self.row)) if self.registered else None

        async def find_raw(query: dict, projection: dict) -> dict | None:
            assert query == {"_id": OWNER}, query
            return {field: deepcopy(self.row[field]) for field in projection if field in self.row}

        def holds(value, condition) -> bool:
            # Mongo's top-level comparisons as the panels use them; null matches a missing field.
            if isinstance(condition, dict) and "$ne" in condition:
                return value != condition["$ne"]
            if isinstance(condition, dict) and "$in" in condition:
                return value in condition["$in"]
            return value == condition

        async def update_one(query: dict, operation: dict) -> MagicMock:
            self.updates.append(deepcopy(operation))
            if self.failure is not None:
                raise self.failure
            if self.before_write is not None:
                self.before_write()
            matched = all(holds(self.row.get(field), value) for field, value in query.items() if field != "_id")
            if matched:
                _apply(self.row, operation)
            return MagicMock(matched_count=int(matched))

        with patch("elo_bot.extensions.player.Player") as model, patch.object(Player, "update", new=update):
            model.find_one = AsyncMock(side_effect=load)
            model.get_pymongo_collection.return_value = MagicMock(find_one=AsyncMock(side_effect=find_raw),
                                                                  update_one=AsyncMock(side_effect=update_one))
            yield

    def click(self, custom_id: str, values=(), author: str = OWNER, *, roles=tuple(LVL3_ROLES), in_server=True):
        ctx = MagicMock(spec=ipy.ComponentContext, custom_id=custom_id, values=list(values), message=None,
                        send=AsyncMock(), edit_origin=AsyncMock())
        ctx.author.id = int(author)
        ctx.author.has_role.side_effect = lambda role: role in roles
        ctx.guild = MagicMock() if in_server else None
        return private_reply_context(ctx)

    def command(self):
        ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
        ctx.author.id = int(OWNER)
        return ctx

    def redrawn(self, ctx):
        kwargs = ctx.edit_origin.await_args.kwargs
        return kwargs["embed"], kwargs["components"]


class TestPlayerSettings(PanelCase):
    async def open(self) -> Card:
        ctx = self.command()
        await self.cog.player_settings.callback.func(self.cog, ctx)
        return Card(ctx.send.await_args.kwargs)

    async def test_panel_shows_every_stored_preference(self) -> None:
        self.row.update(auto_queue=str(NOW + 86400), challenge=False, capital_peak_enabled=False,
                        blocked_users=["222", "333"], district_presets=["Wizard Valley", None, "Goblin Mines"])
        self.names = {"222": "Rook", "333": "Kite"}

        card = await self.open()

        self.assertEqual(card.lines, {
            "Autoqueue": f"On, ends <t:{NOW + 86400}:R>", "Challenges": "Off", "Capital Peak": "Off",
            "District Presets": "Wizard Valley · Goblin Mines",
        })
        self.assertEqual(card.blocked, ["**Rook**", "**Kite**"])
        self.assertIsNone(card.pager)
        # A timed autoqueue matches none of the options; the card shows its end instead.
        self.assertEqual([option.default for option in card.autoqueue.options], [False] * 5)
        self.assertEqual(card.preselected, [222, 333])
        self.assertEqual([(button.label, button.custom_id) for button in card.toggles.components], [
            ("Enable Challenges", f"settings|challenges|{OWNER}|on|0"),
            ("Enable Capital Peak", f"settings|capital_peak|{OWNER}|on|0"),
        ])

    async def test_new_player_panel_shows_defaults(self) -> None:
        card = await self.open()

        self.assertEqual(card.lines, {"Autoqueue": "Off", "Challenges": "On", "Capital Peak": "On",
                                      "District Presets": "Not set. Use `/player districts`."})
        self.assertEqual(card.blocked, ["None"])
        self.assertEqual([option.value for option in card.autoqueue.options if option.default], ["Off"])
        self.assertEqual(card.preselected, [])

    async def test_unregistered_user_gets_the_register_reply(self) -> None:
        self.registered = False
        ctx = self.command()
        await self.cog.player_settings.callback.func(self.cog, ctx)
        ctx.send.assert_awaited_once_with(NOT_REGISTERED, ephemeral=True)

    async def test_autoqueue_choice_stores_its_expiry_and_redraws(self) -> None:
        cases = (("Forever", "9223372036854775807", "On", "Forever"),
                 ("7 Days", str(NOW + 7 * 86400), f"On, ends <t:{NOW + 7 * 86400}:R>", None),
                 ("1 Day", str(NOW + 86400), f"On, ends <t:{NOW + 86400}:R>", None),
                 ("Off", "0", "Off", "Off"))
        for choice, stored, shown, marked in cases:
            with self.subTest(choice=choice), patch("elo_bot.features.queue.state.datetime") as clock:
                clock.now.return_value.timestamp.return_value = NOW
                ctx = self.click(f"settings|autoqueue|{OWNER}|0", [choice])
                await self.cog.settings_autoqueue.callback.func(self.cog, ctx)

                self.assertEqual(self.row["auto_queue"], stored)
                card = Card(ctx.edit_origin.await_args.kwargs)
                self.assertEqual(card.lines["Autoqueue"], shown)
                defaults = [option.value for option in card.autoqueue.options if option.default]
                self.assertEqual(defaults, [marked] if marked else [])

    async def test_toggles_store_the_state_the_button_names(self) -> None:
        for callback, prefix, field, label in (
                (self.cog.settings_capital_peak, "capital_peak", "capital_peak_enabled", "Capital Peak"),
                (self.cog.settings_challenges, "challenges", "challenge", "Challenges")):
            with self.subTest(field=field):
                ctx = self.click(f"settings|{prefix}|{OWNER}|off|0")
                await callback.callback.func(self.cog, ctx)
                self.assertFalse(self.row[field])
                card = Card(ctx.edit_origin.await_args.kwargs)
                self.assertEqual(card.lines[label], "Off")
                self.assertIn(f"Enable {label}", [button.label for button in card.toggles.components])

                # A second click on the old "Disable" button writes nothing and says the setting changed.
                stale = self.click(f"settings|{prefix}|{OWNER}|off|0")
                await callback.callback.func(self.cog, stale)
                self.assertFalse(self.row[field])
                self.assertEqual(Card(stale.edit_origin.await_args.kwargs).lines[label], "Off")
                self.assertEqual(private_reply(stale), f"{IMPORTANT_EMOJI} This changed since the panel opened.")

    async def test_challenge_controls_check_the_challenge_role_in_the_server_and_in_dms(self) -> None:
        # In DMs there is no server role to read, so the role is checked on the main server's member.
        cases = (("server, role", {"roles": LVL3_ROLES}, True),
                 ("server, no role", {"roles": ()}, False),
                 ("DM, main server member has the role", {"roles": (), "in_server": False}, True))
        for name, context, allowed in cases:
            for callback, custom_id in ((self.cog.settings_challenges, f"settings|challenges|{OWNER}|off|0"),
                                        (self.cog.settings_blocked, f"settings|blocked|{OWNER}|0|"
                                                                    f"{blocked_version(0, [])}")):
                with self.subTest(name, control=custom_id.split("|")[1]):
                    self.updates.clear()
                    self.row.update(challenge=True, blocked_users=[])
                    ctx = self.click(custom_id, [MagicMock(id=222)], **context)
                    await callback.callback.func(self.cog, ctx)
                    self.assertEqual(bool(self.updates), allowed)
                    if not allowed:
                        self.assertEqual(private_reply(ctx),
                                         f"{ERROR_EMOJI} You do not have permission to run this command!")
                        ctx.edit_origin.assert_not_awaited()
        self.main_member.has_role.side_effect = lambda _role: False
        ctx = self.click(f"settings|challenges|{OWNER}|off|0", in_server=False)
        await self.cog.settings_challenges.callback.func(self.cog, ctx)
        self.assertTrue(self.row["challenge"])
        self.assertEqual(private_reply(ctx), f"{ERROR_EMOJI} You do not have permission to run this command!")

    async def test_another_users_click_changes_nothing(self) -> None:
        for callback, custom_id in ((self.cog.settings_capital_peak, f"settings|capital_peak|{OWNER}|off|0"),
                                    (self.cog.settings_blocked_page, f"settings|blockedpage|{OWNER}|1")):
            with self.subTest(custom_id):
                ctx = self.click(custom_id, author="999")
                await callback.callback.func(self.cog, ctx)

                self.assertEqual(self.updates, [])
                self.assertTrue(self.row["capital_peak_enabled"])
                ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} You cannot interact with another user's components.",
                                                  ephemeral=True)
                ctx.edit_origin.assert_not_awaited()

    async def test_unregistered_click_changes_nothing_and_says_why(self) -> None:
        self.registered = False
        ctx = self.click(f"settings|autoqueue|{OWNER}|0", ["Forever"])
        await self.cog.settings_autoqueue.callback.func(self.cog, ctx)

        self.assertEqual(self.updates, [])
        self.assertEqual(private_reply(ctx), NOT_REGISTERED)
        ctx.edit_origin.assert_not_awaited()

    async def test_a_saved_change_whose_panel_cannot_refresh_says_it_was_saved(self) -> None:
        ctx = self.click(f"settings|capital_peak|{OWNER}|off|0")
        ctx.edit_origin.side_effect = ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable"))

        await self.cog.settings_capital_peak.callback.func(self.cog, ctx)

        self.assertFalse(self.row["capital_peak_enabled"])
        self.assertEqual(private_reply(ctx), f"{IMPORTANT_EMOJI} Your change was saved, but this panel could not "
                                             "refresh. Run `/player settings` to see it.")


class TestBlockedChallengers(PanelCase):
    def blocked_click(self, *users: str, page: int = 0):
        """A click on a panel drawn from the stored list as it is now."""
        on_page = self.row["blocked_users"][page * BLOCKED_PER_PAGE:(page + 1) * BLOCKED_PER_PAGE]
        version = blocked_version(page, [user for user in on_page if user in self.names])
        return self.click(f"settings|blocked|{OWNER}|{page}|{version}", [MagicMock(id=int(user)) for user in users])

    async def choose(self, *users: str, page: int = 0):
        ctx = self.blocked_click(*users, page=page)
        await self.cog.settings_blocked.callback.func(self.cog, ctx)
        return ctx

    async def turn_to(self, page: int) -> Card:
        ctx = self.click(f"settings|blockedpage|{OWNER}|{page}")
        await self.cog.settings_blocked_page.callback.func(self.cog, ctx)
        ctx.edit_origin.assert_awaited_once()
        return Card(ctx.edit_origin.await_args.kwargs)

    def block(self, count: int) -> list[str]:
        users = [str(1000 + index) for index in range(count)]
        self.row["blocked_users"] = list(users)
        self.names = {user: f"Player {user}" for user in users}
        return users

    def assert_controls_below_a_text_only_card(self, components: list) -> None:
        container, *controls = components
        self.assertIsInstance(container, ipy.ContainerComponent)
        self.assertEqual([type(part) for part in container.components], [
            ipy.TextDisplayComponent, ipy.TextDisplayComponent, ipy.ActionRow, ipy.TextDisplayComponent])
        self.assertTrue(all(button.custom_id.startswith("settings") and "blocked" in button.custom_id
                            for button in container.components[2].components))
        self.assertEqual(container.components[-1].content, v2_footer_text())
        self.assertTrue(all(isinstance(row, ipy.ActionRow) for row in controls))
        self.assertEqual([[component.custom_id.split("|")[1] for component in row.components] for row in controls],
                         [["autoqueue"], ["blocked"], ["challenges", "capital_peak"]])

    async def test_the_controls_sit_below_the_card_on_open_and_on_every_redraw(self) -> None:
        # The card holds only its text, the Blocked Challengers pager and the footer; the selects and toggles are
        # top-level message components below it, and each redraw sends them again.
        self.block(11)
        ctx = self.command()
        await self.cog.player_settings.callback.func(self.cog, ctx)
        self.assert_controls_below_a_text_only_card(ctx.send.await_args.kwargs["components"])

        page = self.click(f"settings|blockedpage|{OWNER}|1")
        await self.cog.settings_blocked_page.callback.func(self.cog, page)
        self.assert_controls_below_a_text_only_card(page.edit_origin.await_args.kwargs["components"])

        toggle = self.click(f"settings|capital_peak|{OWNER}|off|0")
        await self.cog.settings_capital_peak.callback.func(self.cog, toggle)
        self.assert_controls_below_a_text_only_card(toggle.edit_origin.await_args.kwargs["components"])

    async def test_select_writes_only_the_added_and_removed_users(self) -> None:
        self.row["blocked_users"] = ["222", "333"]
        self.names = {"222": "Rook", "333": "Kite", "444": "Ember"}

        ctx = await self.choose("333", "444")

        self.assertEqual(self.updates, [{"$set": {"blocked_users": ["333", "444"]}}])
        self.assertEqual(self.row["blocked_users"], ["333", "444"])
        card = Card(ctx.edit_origin.await_args.kwargs)
        self.assertEqual(card.blocked, ["**Kite**", "**Ember**"])
        self.assertEqual(card.preselected, [333, 444])

    async def test_emptied_select_unblocks_everyone_it_showed(self) -> None:
        self.row["blocked_users"] = ["222", "333"]
        self.names = {"222": "Rook", "333": "Kite"}

        ctx = await self.choose()

        self.assertEqual(self.row["blocked_users"], [])
        self.assertEqual(Card(ctx.edit_origin.await_args.kwargs).blocked, ["None"])

    async def test_long_lists_page_and_each_page_shows_only_its_users(self) -> None:
        users = self.block(25)

        first, second, last = await self.turn_to(0), await self.turn_to(1), await self.turn_to(2)

        self.assertEqual([card.page_label for card in (first, second, last)], ["1/3", "2/3", "3/3"])
        self.assertEqual(second.blocked, [f"**Player {user}**" for user in users[10:20]])
        self.assertEqual(second.preselected, [int(user) for user in users[10:20]])
        self.assertEqual(len(last.blocked), 5)
        self.assertEqual([button.disabled for button in first.pager.components], [True, True, False])
        self.assertEqual([button.disabled for button in last.pager.components], [False, True, True])
        # The pager sits directly under the list it pages.
        self.assertIs(second.parts[2], second.pager)

    async def test_deselecting_on_a_later_page_unblocks_only_that_user(self) -> None:
        users = self.block(25)

        ctx = await self.choose(*[user for user in users[10:20] if user != users[12]], page=1)

        self.assertEqual(self.updates, [{"$set": {"blocked_users": [user for user in users if user != users[12]]}}])
        self.assertEqual(self.row["blocked_users"], [user for user in users if user != users[12]])
        card = Card(ctx.edit_origin.await_args.kwargs)
        self.assertEqual(card.page_label, "2/3")
        self.assertEqual(card.preselected, [int(user) for user in [*users[10:12], *users[13:21]]])

    async def test_an_id_discord_cannot_show_is_listed_but_never_unblocked(self) -> None:
        self.row["blocked_users"] = ["222", "999"]
        self.names = {"222": "Rook"}

        card = await self.turn_to(0)
        self.assertEqual(card.blocked, ["**Rook**", "<@999>"])
        self.assertEqual(card.preselected, [222])

        await self.choose()

        self.assertEqual(self.row["blocked_users"], ["999"])

    async def test_a_panel_drawn_before_another_change_writes_nothing(self) -> None:
        # Discord does not send back the users a select showed. Without the check, the older panel's [444] would
        # read as "unblock 333", which it never showed.
        self.names = {"333": "Kite", "444": "Ember"}
        first, second = self.blocked_click("333"), self.blocked_click("444")
        await self.cog.settings_blocked.callback.func(self.cog, first)
        updates = list(self.updates)

        await self.cog.settings_blocked.callback.func(self.cog, second)

        self.assertEqual(self.updates, updates)
        self.assertEqual(self.row["blocked_users"], ["333"])
        self.assertEqual(Card(second.edit_origin.await_args.kwargs).blocked, ["**Kite**"])
        self.assertEqual(private_reply(second), f"{IMPORTANT_EMOJI} Your blocked challengers changed since this "
                                                "panel opened, so nothing changed. Choose again.")

    async def test_a_change_committed_between_the_read_and_the_write_is_not_overwritten(self) -> None:
        # The panel's version matches the list read for it, but another panel commits before this write.
        self.row["blocked_users"] = ["222"]
        self.names = {"222": "Rook", "333": "Kite", "444": "Ember"}

        def other_panel():
            self.row["blocked_users"] = ["222", "333"]

        self.before_write = other_panel
        ctx = await self.choose("222", "444")

        self.assertEqual(self.row["blocked_users"], ["222", "333"])
        self.assertEqual(Card(ctx.edit_origin.await_args.kwargs).blocked, ["**Rook**", "**Kite**"])
        self.assertEqual(private_reply(ctx), f"{IMPORTANT_EMOJI} Your blocked challengers changed since this "
                                             "panel opened, so nothing changed. Choose again.")

    async def test_a_page_that_no_longer_exists_is_redrawn_not_applied(self) -> None:
        users = self.block(25)
        stale = self.blocked_click(page=2)
        self.row["blocked_users"] = users[:15]

        await self.cog.settings_blocked.callback.func(self.cog, stale)

        self.assertEqual(self.updates, [])
        self.assertEqual(Card(stale.edit_origin.await_args.kwargs).page_label, "2/2")
        self.assertEqual((await self.turn_to(5)).page_label, "2/2")

    async def test_failed_write_leaves_the_panel_as_it_was(self) -> None:
        self.failure = OperationFailure("write failed")
        self.names = {"333": "Kite"}
        ctx = self.blocked_click("333")

        with self.assertRaises(OperationFailure):
            await self.cog.settings_blocked.callback.func(self.cog, ctx)

        self.assertEqual(self.row["blocked_users"], [])
        ctx.edit_origin.assert_not_awaited()


class TestDistrictPresets(PanelCase):
    async def pick(self, target: str, value: str):
        ctx = self.click(f"districts|{target}|{OWNER}", [value])
        await self.cog.districts_select.callback.func(self.cog, ctx)
        return self.redrawn(ctx)

    async def test_panel_lists_each_slot_and_offers_no_preset(self) -> None:
        ctx = self.command()
        await self.cog.player_districts.callback.func(self.cog, ctx)

        embed = ctx.send.await_args.kwargs["embed"]
        self.assertEqual(embed.title, "**District Presets**")
        self.assertEqual(embed.description, "1. Not set\n2. Not set\n3. Not set\n\n"
                                            "*Presets are picked for you in new matches.*")
        selects = _rows(ctx.send.await_args.kwargs["components"])
        self.assertEqual([select.placeholder for select in selects],
                         ["🗺️ Select your 1st district", "🗺️ Select your 2nd district", "🗺️ Select your 3rd district"])
        self.assertTrue(all(select.options[0].value == "none" and select.options[0].default for select in selects))

    async def test_a_partial_preset_is_saved(self) -> None:
        embed, _ = await self.pick("1", "Golem Quarry")

        self.assertEqual(self.row["district_presets"], [None, "Golem Quarry", None])
        self.assertTrue(embed.description.startswith("1. Not set\n2. "))
        self.assertIn("Golem Quarry\n3. Not set", embed.description)

    async def test_fallback_select_appears_and_clears_with_its_district(self) -> None:
        _, components = await self.pick("0", "Wizard Valley")
        self.assertEqual([select.placeholder for select in _rows(components)][1], "↪️ Select a fallback for Wizard Valley")
        self.assertEqual([option.value for option in _rows(components)[1].options],
                         ["Barbarian Camp", "Skeleton Park"])

        embed, _ = await self.pick("fallback0", "Skeleton Park")
        self.assertEqual(self.row["secondary_district_presets"], ["Skeleton Park", None, None])
        self.assertIn("Wizard Valley ↪️ Skeleton Park", embed.description)
        self.assertIn("*↪️ is used when the district before it is unavailable.*", embed.description)

        embed, components = await self.pick("0", "Barbarian Camp")
        self.assertEqual(self.row["district_presets"][0], "Barbarian Camp")
        self.assertEqual(self.row["secondary_district_presets"], [None, None, None])
        self.assertEqual(len(components), 3)
        self.assertNotIn("↪️", embed.description)

    async def test_choosing_no_preset_clears_the_slot(self) -> None:
        self.row["district_presets"] = ["Wizard Valley", "Golem Quarry", "Capital Peak"]
        self.row["secondary_district_presets"] = ["Skeleton Park", None, "Goblin Mines"]

        await self.pick("2", "none")

        self.assertEqual(self.row["district_presets"], ["Wizard Valley", "Golem Quarry", None])
        self.assertEqual(self.row["secondary_district_presets"], ["Skeleton Park", None, None])

    async def test_stale_or_foreign_choices_write_nothing(self) -> None:
        # A fallback select left over from before its district changed, and a district from another slot.
        self.row["district_presets"] = ["Barbarian Camp", None, None]
        for target, value in (("fallback0", "Skeleton Park"), ("1", "Capital Peak")):
            with self.subTest(target=target):
                embed, _ = await self.pick(target, value)
                self.assertEqual(self.updates, [])
                self.assertIn("1. ", embed.description)

    async def test_whole_lists_are_written(self) -> None:
        await self.pick("0", "Wizard Valley")

        self.assertEqual(self.updates, [{"$set": {"district_presets": ["Wizard Valley", None, None],
                                                  "secondary_district_presets": [None, None, None]}}])

    async def test_a_change_that_loses_a_race_is_not_written_over_the_newer_one(self) -> None:
        def concurrent_change():
            self.row["district_presets"] = [None, None, "Capital Peak"]

        self.before_write = concurrent_change
        ctx = self.click(f"districts|0|{OWNER}", ["Skeleton Park"])
        await self.cog.districts_select.callback.func(self.cog, ctx)

        self.assertEqual(self.row["district_presets"], [None, None, "Capital Peak"])
        first, second, third = self.redrawn(ctx)[0].description.splitlines()[:3]
        self.assertEqual((first, second), ("1. Not set", "2. Not set"))
        self.assertTrue(third.endswith(" Capital Peak"))
        ctx.send.assert_not_awaited()

    async def test_another_users_click_changes_nothing(self) -> None:
        ctx = self.click(f"districts|0|{OWNER}", ["Skeleton Park"], author="999")
        await self.cog.districts_select.callback.func(self.cog, ctx)

        self.assertEqual(self.updates, [])
        ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} You cannot interact with another user's components.",
                                          ephemeral=True)


class TestAutoqueueExpiry(unittest.TestCase):
    def test_expiry_helpers_are_integer_deterministic_and_strict_at_boundary(self) -> None:
        self.assertEqual(autoqueue_expiry("Forever", NOW), "9223372036854775807")
        self.assertEqual(autoqueue_expiry("7 Days", NOW), "2000604800")
        self.assertEqual(autoqueue_expiry("3 Days", NOW), "2000259200")
        self.assertEqual(autoqueue_expiry("1 Day", NOW), "2000086400")
        self.assertFalse(is_autoqueue_active("0", NOW))
        self.assertFalse(is_autoqueue_active(str(NOW - 1), NOW))
        self.assertFalse(is_autoqueue_active(str(NOW), NOW))
        self.assertFalse(is_autoqueue_active("not-a-timestamp", NOW))
        self.assertTrue(is_autoqueue_active(str(NOW + 1), NOW))
        self.assertTrue(is_autoqueue_active("9223372036854775807", NOW))


if __name__ == "__main__":
    unittest.main()
