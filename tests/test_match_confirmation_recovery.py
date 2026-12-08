import copy
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import interactions as ipy
from beanie import PydanticObjectId
from beanie.odm.settings.document import DocumentSettings
from pymongo.errors import PyMongoError

from elo_bot.config.ids import MATCH_CHANNEL, STAFF_ROLE
from elo_bot.db import BaseLink, BaseStore, EloFinal, Match, Participant
from tests._patch_sites import patch_sites
import elo_bot.features.matches.lifecycle as lifecycle_module
import elo_bot.extensions.match as match_module
import elo_bot.extensions.match.lifecycle as match_lifecycle_module


class TestMatchConfirmationRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        settings = patch.object(
            Match, "_document_settings", DocumentSettings(name="matches", use_state_management=True),
        )
        settings.start()
        self.addCleanup(settings.stop)
        districts = ["Barbarian Camp", "Balloon Lagoon", "Dragon Cliffs"]
        self.persisted = Match.model_construct(
            id=PydanticObjectId(), token="TOKEN", matched_time=1,
            participants=[Participant(user_id=str(i), confirmed=True, districts=districts) for i in (111, 222)],
        )
        self.persisted._save_state()
        self.writes = []

        async def persist(document, updates, **_kwargs):
            self.writes.append(copy.deepcopy(updates))
            self.persisted = document.model_copy(deep=True)
            self.persisted._save_state()
            return document

        setter = patch.object(Match, "set", new=persist)
        setter.start()
        self.addCleanup(setter.stop)
        self.binding_queries = []

        async def bind(query, update):
            self.binding_queries.append(copy.deepcopy(query))
            expected = {"_id": self.persisted.id, "thread": self.persisted.thread,
                        "thread_message_id": self.persisted.thread_message_id}
            if query != expected:
                return SimpleNamespace(matched_count=0)
            self.persisted.thread_message_id = update["$set"]["thread_message_id"]
            self.persisted._save_state()
            return SimpleNamespace(matched_count=1)

        collection = SimpleNamespace(update_one=AsyncMock(side_effect=bind))
        self.collection = collection
        self.bind = bind
        mongo = patch.object(Match, "get_pymongo_collection", return_value=collection)
        mongo.start()
        self.addCleanup(mongo.stop)
        model = patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match'))
        self.model = model.start()
        self.addCleanup(model.stop)
        self.model.find_one = AsyncMock(side_effect=lambda *_args: self.persisted.model_copy(deep=True))
        players = patch_sites(('elo_bot.features.hosting.war.war_start.Player', 'elo_bot.extensions.match.queue.Player', 'elo_bot.extensions.match.lifecycle.Player', 'elo_bot.extensions.match.results.Player', 'elo_bot.extensions.match.hosting.Player', 'elo_bot.features.queue.state.Player', 'elo_bot.features.queue.matching.Player', 'elo_bot.features.matches.lifecycle.Player', 'elo_bot.features.matches.attack_bases.Player', 'elo_bot.features.results.recording.Player'))
        self.players = players.start()
        self.addCleanup(players.stop)
        self.players.find_one = AsyncMock(return_value=SimpleNamespace(base_presets={}))
        self.messages = []
        self.thread = MagicMock(id=123)
        self.thread.fetch_message = AsyncMock(side_effect=lambda message_id: next(
            (m for m in self.messages if getattr(m, "id", None) == message_id), None,
        ))
        self.thread.fetch_pinned_messages = AsyncMock(side_effect=lambda: [m for m in self.messages if m.pinned])

        async def history(*, limit):
            self.assertEqual(limit, 0)
            for message in reversed(self.messages):
                yield message

        self.thread.history = history
        self.thread.send = AsyncMock(side_effect=self.send_message)
        self.active_threads: list = []
        self.channel = MagicMock(id=MATCH_CHANNEL, create_private_thread=AsyncMock(return_value=self.thread))
        self.channel.fetch_active_threads = AsyncMock(side_effect=lambda: SimpleNamespace(threads=list(self.active_threads)))
        self.bot = MagicMock()
        self.bot.user.id = 999
        self.bot.fetch_channel = AsyncMock(side_effect=lambda channel_id: (
            self.channel if int(channel_id) == MATCH_CHANNEL else self.thread
        ))
        self.bot.fetch_user = AsyncMock(side_effect=lambda user_id: SimpleNamespace(
            id=user_id, mention=f"<@{user_id}>", display_name=f"Player {user_id}",
        ))

    async def send_message(self, content, *, embed, components, **_kwargs):
        message = SimpleNamespace(
            id=456, author=SimpleNamespace(id=999), content=content, embeds=[embed], components=components,
            pinned=False, edit=AsyncMock(), pin=AsyncMock(),
        )

        async def edit(**payload):
            message.content = payload.get("content", message.content)

        async def pin():
            message.pinned = True

        message.edit.side_effect = edit
        message.pin.side_effect = pin
        self.messages.append(message)
        return message

    @staticmethod
    def unavailable() -> ipy.errors.DiscordError:
        return ipy.errors.DiscordError(response=SimpleNamespace(status=503, reason="Service Unavailable"))

    async def test_confirmation_only_offers_base_submission_when_enabled(self) -> None:
        for enabled in (False, True):
            with self.subTest(base_submission=enabled):
                self.persisted.base_submission = enabled
                self.persisted.thread = None
                self.persisted.thread_message_id = None
                self.persisted._save_state()
                self.messages.clear()

                await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

                description = self.messages[0].embeds[0].description
                self.assertEqual("</match base submit:1288780187042971700>" in description, enabled)

    async def test_final_thread_opens_without_a_matchup_poster(self) -> None:
        edition = EloFinal.model_construct(id=PydanticObjectId(), season_number=15,
            entrant_ids=["222", "111"], seed_elo={"111": 1600, "222": 1400},
            player_nicknames={"111": "Sen", "222": "Kaito"})
        self.persisted.format = "elo_final_seven"
        self.persisted.final_id = str(edition.id)
        self.persisted.final_node_id = "QF1"
        self.persisted.thread = "123"
        self.persisted._save_state()
        self.bot.fetch_user.side_effect = lambda user_id: ipy.User(
            client=self.bot, id=user_id, username=f"Player {user_id}",
            avatar=MagicMock(spec=ipy.Asset, fetch=AsyncMock(return_value=b"")),
        )
        with patch.object(EloFinal, "get", new=AsyncMock(return_value=edition)):
            await lifecycle_module.confirm_match(self.bot, "TOKEN")
            await lifecycle_module.confirm_match(self.bot, "TOKEN")

        self.thread.send.assert_awaited_once()
        payload = self.thread.send.await_args.kwargs
        self.assertEqual(payload["embed"].images, [])
        self.assertIsNone(payload.get("file"))
        self.assertEqual(self.persisted.thread_message_id, 456)

    async def test_confirmation_resumes_existing_thread_after_failed_send(self) -> None:
        # Given: Discord fails the announcement after the thread identity is saved.
        self.thread.send.side_effect = self.unavailable()
        with self.assertRaises(ipy.errors.DiscordError):
            await match_lifecycle_module.confirm_match(self.bot, "TOKEN")
        self.assertEqual(self.persisted.thread, "123")
        districts = list(self.persisted.final_districts)
        base = BaseLink(link="submitted-after-failure", image="image")
        store = BaseStore(clan_tag="#CLAN", slot="Slot 1", reservation_id="keep")
        self.persisted.participants[0].bases[0] = base
        self.persisted.participants[1].base_store = store
        self.persisted._save_state()
        self.thread.send.side_effect = self.send_message

        # When: confirmation is retried from the persisted match.
        thread_id = await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        # Then: recovery publishes in the same thread without rerolling or overwriting bases/storage.
        self.assertEqual(thread_id, "123")
        self.channel.create_private_thread.assert_awaited_once()
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(self.persisted.thread_message_id, 456)
        self.assertTrue(self.messages[0].pinned)
        self.assertEqual(self.persisted.final_districts, districts)
        self.assertEqual(self.persisted.participants[0].bases[0], base)
        self.assertEqual(self.persisted.participants[1].base_store, store)
        self.assertEqual(self.players.find_one.await_count, 2)
        self.assertEqual(self.thread.send.await_args.kwargs["nonce"], "match|TOKEN")
        self.assertTrue(self.thread.send.await_args.kwargs["enforce_nonce"])

    async def test_confirmation_repins_after_send_committed_but_response_was_lost(self) -> None:
        # Given: Discord creates the announcement but returns a 503 to the client.
        async def lost_response(*args, **kwargs):
            await self.send_message(*args, **kwargs)
            raise self.unavailable()

        self.thread.send.side_effect = lost_response
        with self.assertRaises(ipy.errors.DiscordError):
            await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        # When: confirmation is retried.
        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        # Then: the existing message is finalized and pinned instead of duplicated.
        self.thread.send.assert_awaited_once()
        self.channel.create_private_thread.assert_awaited_once()
        self.assertTrue(self.messages[0].pinned)
        self.assertIn(f"<@&{STAFF_ROLE}>", self.messages[0].content)

    async def test_confirmation_recovers_failed_pin_without_resending(self) -> None:
        # Given: the announcement sends and edits successfully, but pinning fails.
        async def failed_pin(*args, **kwargs):
            message = await self.send_message(*args, **kwargs)
            message.pin.side_effect = [self.unavailable(), None]
            return message

        self.thread.send.side_effect = failed_pin
        with self.assertRaises(ipy.errors.DiscordError):
            await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        # When: confirmation is retried.
        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        # Then: only the failed pin is repeated.
        self.thread.send.assert_awaited_once()
        self.assertEqual(self.messages[0].pin.await_count, 2)
        self.messages[0].edit.assert_awaited_once()

    async def test_confirmation_does_not_duplicate_a_ready_announcement(self) -> None:
        # Given: the first confirmation completed normally.
        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        # When: the periodic recovery revisits the match.
        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        # Then: no additional thread, message, edit, or pin is produced.
        self.channel.create_private_thread.assert_awaited_once()
        self.thread.send.assert_awaited_once()
        self.messages[0].edit.assert_awaited_once()
        self.messages[0].pin.assert_awaited_once()

    async def test_recovery_ignores_an_unrelated_pinned_message(self) -> None:
        # Given: the thread exists but its only pin belongs to someone else.
        self.persisted.thread = "123"
        self.persisted.final_districts = ["Barbarian Camp", "Balloon Lagoon", "Dragon Cliffs"]
        self.persisted._save_state()
        other = SimpleNamespace(author=SimpleNamespace(id=111), pinned=True, components=[], edit=AsyncMock())
        self.messages.append(other)

        # When: incomplete setup is recovered.
        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        # Then: a match-owned announcement is created and the unrelated pin is preserved.
        self.assertEqual(len(self.messages), 2)
        other.edit.assert_not_awaited()
        self.assertTrue(self.messages[1].pinned)
        self.channel.create_private_thread.assert_not_awaited()

    async def test_automatic_recovery_includes_existing_threads_and_continues_after_failure(self) -> None:
        # Given: two confirmed matches have existing threads, and one remains unavailable.
        first, second = [self.persisted.model_copy(update={"token": token, "thread": "123"})
                         for token in ("FIRST", "SECOND")]
        self.model.find.return_value.to_list = AsyncMock(return_value=[first, second])
        cog = match_module.MatchCommands(self.bot)
        with patch_sites(('elo_bot.extensions.match.lifecycle.confirm_match', 'elo_bot.features.matches.lifecycle.confirm_match'), new_callable=AsyncMock) as confirm:
            confirm.side_effect = [self.unavailable(), "123"]
            # When: the scheduled recovery runs.
            with self.assertLogs(level="ERROR"):
                await cog.auto_match_confirm.callback.func(cog)

        # Then: both matches are attempted, and the database query includes incomplete existing threads.
        self.assertEqual([call.args[1] for call in confirm.await_args_list], ["FIRST", "SECOND"])
        query = self.model.find.call_args.args[0]
        self.assertEqual(query["$or"][0], {"thread": None, "is_challenge": False})
        self.assertEqual(query["$or"][1]["times"], [None, None])
        self.assertNotIn("is_challenge", query["$or"][1])

    async def test_missing_cached_thread_preserves_reservation_and_recovers_next_match(self) -> None:
        first = self.persisted.model_copy(deep=True)
        first.token, first.thread = "FIRST", "123"
        first.participants[0].base_store = BaseStore(clan_tag="#CLAN", slot="Slot 1", reservation_id="keep")
        second = self.persisted.model_copy(deep=True)
        second.token, second.thread = "SECOND", "456"
        second._save_state()
        self.persisted = second
        self.model.find.return_value.to_list = AsyncMock(return_value=[first, second])
        self.model.find_one.side_effect = [first.model_copy(deep=True), second.model_copy(deep=True)]
        self.bot.fetch_channel.side_effect = [None, self.thread]
        cog = match_module.MatchCommands(self.bot)

        with self.assertLogs(level="ERROR"):
            await cog.auto_match_confirm.callback.func(cog)

        self.assertEqual(first.participants[0].base_store.reservation_id, "keep")
        self.assertEqual(first.thread, "123")
        self.assertEqual(self.persisted.thread_message_id, 456)
        self.assertEqual(len(self.messages), 1)
        self.assertTrue(self.messages[0].pinned)
        self.channel.create_private_thread.assert_not_awaited()

    def setup_copy(self, marker: str, thread_id: int = 456) -> MagicMock:
        """Another active thread under this match's setup name; deleting it removes it from the active list."""
        copy = MagicMock(id=thread_id, type=ipy.ChannelType.GUILD_PRIVATE_THREAD, parent_id=MATCH_CHANNEL,
                         owner_id=999, edit=AsyncMock(), send=AsyncMock(side_effect=self.send_message))
        copy.name = marker
        copy.delete = AsyncMock(side_effect=lambda: self.active_threads.remove(copy))
        return copy

    def new_thread_setup(self) -> tuple[str, list[str]]:
        """A threadless match whose thread Discord creates under the match's setup name."""
        self.persisted.thread = None
        self.persisted.thread_message_id = None
        self.persisted._save_state()
        marker = f"🟡 Match setup · {self.persisted.id}"
        self.thread.type = ipy.ChannelType.GUILD_PRIVATE_THREAD
        self.thread.parent_id, self.thread.owner_id, self.thread.name = MATCH_CHANNEL, 999, marker
        renames: list[str] = []

        async def rename(*, name):
            renames.append(name)
            self.thread.name = name

        self.thread.edit = AsyncMock(side_effect=rename)
        return marker, renames

    async def test_lost_create_reply_is_recovered_without_a_second_thread(self) -> None:
        self.new_thread_setup()

        async def create_then_lose_reply(**_kwargs):
            self.active_threads.append(self.thread)
            raise self.unavailable()

        self.channel.create_private_thread.side_effect = create_then_lose_reply
        with self.assertRaises(ipy.errors.DiscordError):
            await match_lifecycle_module.confirm_match(self.bot, "TOKEN")
        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        self.channel.create_private_thread.assert_awaited_once()
        self.assertEqual(self.persisted.thread, "123")
        self.assertEqual(len(self.messages), 1)

    async def test_failed_thread_id_save_is_recovered_without_a_second_thread(self) -> None:
        self.new_thread_setup()

        async def create(**_kwargs):
            self.active_threads.append(self.thread)
            return self.thread

        self.channel.create_private_thread.side_effect = create
        with patch.object(Match, "set", new=AsyncMock(side_effect=PyMongoError("write failed"))), \
                self.assertRaises(PyMongoError):
            await match_lifecycle_module.confirm_match(self.bot, "TOKEN")
        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        self.channel.create_private_thread.assert_awaited_once()
        self.assertEqual(self.persisted.thread, "123")

    async def test_new_thread_takes_its_setup_name_and_is_renamed_before_the_announcement(self) -> None:
        marker, renames = self.new_thread_setup()
        order: list[str] = []
        self.thread.edit.side_effect = lambda *, name: (order.append("rename"), renames.append(name))
        announce = self.thread.send.side_effect

        async def send(*args, **kwargs):
            order.append("announce")
            return await announce(*args, **kwargs)

        self.thread.send.side_effect = send
        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        self.assertEqual(self.channel.create_private_thread.await_args.kwargs["name"], marker)
        self.assertEqual(order, ["rename", "announce"])
        self.assertTrue(renames[0].startswith("🟡 ") and "Match setup" not in renames[0])

    async def test_failed_rename_is_retried_without_a_second_thread(self) -> None:
        _, renames = self.new_thread_setup()
        rename = self.thread.edit.side_effect
        self.thread.edit.side_effect = [self.unavailable(), None]

        with self.assertRaises(ipy.errors.DiscordError):
            await match_lifecycle_module.confirm_match(self.bot, "TOKEN")
        self.thread.edit.side_effect = rename
        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        self.channel.create_private_thread.assert_awaited_once()
        self.assertEqual(len(renames), 1)
        self.assertEqual(len(self.messages), 1)

    async def test_the_oldest_leftover_setup_thread_is_adopted(self) -> None:
        marker, _ = self.new_thread_setup()
        newer = self.setup_copy(marker)
        self.active_threads.extend([newer, self.thread])

        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        self.channel.create_private_thread.assert_not_awaited()
        self.assertEqual(self.persisted.thread, "123")
        newer.delete.assert_awaited_once()

    async def test_a_create_call_that_made_two_threads_binds_the_first_and_deletes_the_copy(self) -> None:
        # The SDK retries 500/502/504 inside one create call, so a call can create a thread and then another.
        marker, _ = self.new_thread_setup()
        copy = self.setup_copy(marker)

        async def create_twice(**_kwargs):
            self.active_threads.extend([self.thread, copy])
            return copy

        self.channel.create_private_thread.side_effect = create_twice
        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        self.channel.create_private_thread.assert_awaited_once()
        self.assertEqual(self.persisted.thread, "123")
        copy.delete.assert_awaited_once()
        self.assertEqual(len(self.messages), 1)

    async def test_a_failed_copy_deletion_leaves_the_match_unpublished_until_it_succeeds(self) -> None:
        marker, _ = self.new_thread_setup()
        copy = self.setup_copy(marker)
        remove = copy.delete.side_effect
        self.active_threads.extend([self.thread, copy])
        # A timeout, and interactions.py returning normally after exhausting its retries, both leave the copy.
        for failure in (TimeoutError(), None):
            with self.subTest(failure=type(failure).__name__):
                copy.delete.side_effect = failure
                with self.assertRaises(TimeoutError if failure else lifecycle_module.DuplicateSetupThreads):
                    await match_lifecycle_module.confirm_match(self.bot, "TOKEN")
                self.assertIsNone(self.persisted.thread)

        def already_gone():
            remove()
            raise ipy.errors.NotFound(MagicMock(status=404, reason="Unknown Channel"))

        copy.delete.side_effect = already_gone
        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        self.assertEqual(self.persisted.thread, "123")
        self.assertEqual(copy.delete.await_count, 3)
        self.assertEqual(len(self.messages), 1)

    async def test_a_chosen_thread_that_vanished_during_cleanup_is_not_bound(self) -> None:
        marker, _ = self.new_thread_setup()
        copy = self.setup_copy(marker)
        remove_copy = copy.delete.side_effect
        self.active_threads.extend([self.thread, copy])

        def remove_both():
            remove_copy()
            self.active_threads.remove(self.thread)

        copy.delete.side_effect = remove_both
        with self.assertRaises(lifecycle_module.DuplicateSetupThreads):
            await match_lifecycle_module.confirm_match(self.bot, "TOKEN")
        self.assertIsNone(self.persisted.thread)

        # The next attempt finds no setup thread and creates one.
        self.channel.create_private_thread.side_effect = lambda **_kwargs: self.active_threads.append(self.thread) or self.thread
        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")
        self.channel.create_private_thread.assert_awaited_once()
        self.assertEqual(self.persisted.thread, "123")

    async def test_a_base_request_saved_while_the_thread_was_created_reaches_the_announcement(self) -> None:
        self.new_thread_setup()
        self.persisted.base_submission = True
        self.persisted._save_state()

        async def create_while_a_request_is_saved(**_kwargs):
            # The player's Submit Bases click lands while Discord creates the thread, before it is bound.
            self.persisted.participants[1].submit_bases = True
            self.active_threads.append(self.thread)
            return self.thread

        async def set_fields(document, updates, **_kwargs):
            # MongoDB applies only these paths; Beanie then merges the stored document into the local one.
            stored = self.persisted.model_dump(by_alias=True)
            for path, value in updates.items():
                *parents, last = path.split(".")
                target = stored
                for key in parents:
                    target = target[int(key)] if isinstance(target, list) else target[key]
                target[int(last) if isinstance(target, list) else last] = copy.deepcopy(value)
            self.persisted = Match.model_validate(stored)
            self.persisted._save_state()
            for field in ("thread", "final_districts", "participants"):
                setattr(document, field, copy.deepcopy(getattr(self.persisted, field)))
            return document

        # Presets change the participants' bases, so binding must not write the whole participants list back.
        preset = SimpleNamespace(id=PydanticObjectId(), link="https://link.test/base", image_url="https://image.test/base",
                                 expiration_date=4_000_000_000)
        self.players.find_one = AsyncMock(return_value=SimpleNamespace(
            base_presets={district: preset for participant in self.persisted.participants
                          for district in participant.districts}))
        self.channel.create_private_thread.side_effect = create_while_a_request_is_saved
        layouts = MagicMock(find=MagicMock(return_value=MagicMock(to_list=AsyncMock(return_value=[preset]))))
        with patch.object(Match, "set", new=set_fields), patch.object(lifecycle_module, "BaseLayout", layouts):
            await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        self.assertTrue(self.persisted.participants[1].submit_bases)
        notes = [field.value for field in self.messages[0].embeds[0].fields if field.name == "**Notes**"]
        self.assertIn("wish to submit bases", "".join(notes))

    async def test_missing_player_creates_no_thread(self) -> None:
        self.persisted.base_submission = True
        self.persisted.thread = None
        self.persisted._save_state()
        self.players.find_one = AsyncMock(return_value=None)

        with self.assertRaises(lifecycle_module.MatchPlayerUnavailable):
            await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        self.channel.create_private_thread.assert_not_awaited()
        self.assertIsNone(self.persisted.thread)

    async def test_sweep_continues_after_a_match_with_a_missing_player(self) -> None:
        first, second = [self.persisted.model_copy(update={"token": token, "thread": None})
                         for token in ("FIRST", "SECOND")]
        self.model.find.return_value.to_list = AsyncMock(return_value=[first, second])
        cog = match_module.MatchCommands(self.bot)
        with patch_sites(('elo_bot.extensions.match.lifecycle.confirm_match', 'elo_bot.features.matches.lifecycle.confirm_match'), new_callable=AsyncMock) as confirm:
            # TypeError: interactions.py after exhausting its retries; ValueError: the match was removed meanwhile.
            for failure in (lifecycle_module.MatchPlayerUnavailable("FIRST has no player"), TimeoutError(),
                            TypeError("'NoneType' object is not subscriptable"),
                            ValueError("No match found with token=FIRST")):
                with self.subTest(failure=type(failure).__name__):
                    confirm.reset_mock()
                    confirm.side_effect = [failure, "123"]
                    with self.assertLogs(level="ERROR"):
                        await cog.auto_match_confirm.callback.func(cog)
                    self.assertEqual([call.args[1] for call in confirm.await_args_list], ["FIRST", "SECOND"])

    async def test_failed_confirmation_save_does_not_stop_next_match(self) -> None:
        first = self.persisted.model_copy(deep=True)
        first.token, first.thread, first.matched_time = "FIRST", None, 1
        first.participants[1].confirmed = False
        second = self.persisted.model_copy(deep=True)
        second.token, second.thread = "SECOND", "456"
        self.model.find.return_value.to_list = AsyncMock(return_value=[first, second])
        self.model.find_one.side_effect = lambda *_args, **_kwargs: first.model_copy(deep=True)
        cog = match_module.MatchCommands(self.bot)
        # AttributeError: Beanie saving a match that `/data reset` removed after the sweep read it.
        for failure in (PyMongoError("write failed"), AttributeError("removed mid-sweep")):
            with self.subTest(failure=type(failure).__name__), \
                    patch.object(Match, "save_changes", new_callable=AsyncMock, side_effect=failure), \
                    patch_sites(('elo_bot.extensions.match.lifecycle.confirm_match', 'elo_bot.features.matches.lifecycle.confirm_match'), new_callable=AsyncMock) as confirm:
                with self.assertLogs(level="ERROR"):
                    await cog.auto_match_confirm.callback.func(cog)
                self.assertEqual([call.args[1] for call in confirm.await_args_list], ["SECOND"])

    async def test_manual_confirmation_persists_first_timestamp(self) -> None:
        self.persisted.confirmation_tracking = True
        self.persisted.participants[0].confirmed = False
        self.persisted.participants[1].confirmed = False
        self.persisted._save_state()
        cog = match_module.MatchCommands(self.bot)
        ctx = SimpleNamespace(send=AsyncMock(), responded=False, deferred=False)
        match = self.persisted.model_copy(deep=True)
        with patch_sites(('elo_bot.extensions.match.queue.datetime', 'elo_bot.extensions.match.lifecycle.datetime', 'elo_bot.extensions.match.bases.datetime', 'elo_bot.extensions.match.hosting.datetime', 'elo_bot.features.queue.state.datetime', 'elo_bot.features.queue.matching.datetime', 'elo_bot.features.matches.resources.datetime', 'elo_bot.features.matches.lifecycle.datetime', 'elo_bot.features.matches.attack_bases.datetime', 'elo_bot.features.results.recording.datetime')) as clock:
            clock.now.return_value.timestamp.return_value = 1500.0
            await cog._confirm_match_participant(ctx, match, match.participants[0], match.participants[1], "TOKEN")
            clock.now.return_value.timestamp.return_value = 1600.0
            await cog._confirm_match_participant(ctx, match, match.participants[0], match.participants[1], "TOKEN")

        participant = self.persisted.participants[0]
        self.assertEqual((participant.confirmed, participant.confirmed_at, participant.confirmation_method),
                         (True, 1500.0, "manual"))

    async def test_preexisting_match_does_not_gain_confirmation_tracking(self) -> None:
        self.persisted.participants[0].confirmed = False
        self.persisted.participants[1].confirmed = False
        self.persisted._save_state()
        match = self.persisted.model_copy(deep=True)
        cog = match_module.MatchCommands(self.bot)
        await cog._confirm_match_participant(
            SimpleNamespace(send=AsyncMock()), match, match.participants[0], match.participants[1], "TOKEN",
        )
        participant = self.persisted.participants[0]
        self.assertTrue(participant.confirmed)
        self.assertEqual((participant.confirmed_at, participant.confirmation_method), (None, None))

    async def test_auto_confirmation_waits_twelve_hours_and_records_elapsed_time(self) -> None:
        self.persisted.matched_time = 1000.0
        self.persisted.confirmation_tracking = True
        self.persisted.participants[1].confirmed = False
        self.persisted.participants[1].districts = [None, None, None]
        self.persisted._save_state()
        self.model.find.return_value.to_list = AsyncMock(
            side_effect=lambda: [self.persisted.model_copy(deep=True)],
        )
        cog = match_module.MatchCommands(self.bot)
        with patch_sites(('elo_bot.extensions.match.queue.datetime', 'elo_bot.extensions.match.lifecycle.datetime', 'elo_bot.extensions.match.bases.datetime', 'elo_bot.extensions.match.hosting.datetime', 'elo_bot.features.queue.state.datetime', 'elo_bot.features.queue.matching.datetime', 'elo_bot.features.matches.resources.datetime', 'elo_bot.features.matches.lifecycle.datetime', 'elo_bot.features.matches.attack_bases.datetime', 'elo_bot.features.results.recording.datetime')) as clock, \
                patch_sites(('elo_bot.extensions.match.lifecycle.confirm_match', 'elo_bot.features.matches.lifecycle.confirm_match'), new_callable=AsyncMock):
            clock.now.return_value.timestamp.return_value = 44199.0
            await cog.auto_match_confirm.callback.func(cog)
            self.assertFalse(self.persisted.participants[1].confirmed)
            clock.now.return_value.timestamp.return_value = 44200.0
            await cog.auto_match_confirm.callback.func(cog)

        participant = self.persisted.participants[1]
        self.assertEqual((participant.confirmed, participant.confirmed_at, participant.confirmation_method),
                         (True, 44200.0, "automatic"))
        self.assertEqual(participant.districts, self.persisted.participants[0].districts)

    async def test_auto_confirmation_does_not_replace_a_newer_manual_confirmation(self) -> None:
        self.persisted.matched_time = 1000.0
        self.persisted.participants[1].confirmed = False
        self.persisted._save_state()
        stale = self.persisted.model_copy(deep=True)
        self.model.find.return_value.to_list = AsyncMock(return_value=[stale])
        self.persisted.participants[1].confirmed = True
        self.persisted.participants[1].confirmed_at = 44000.0
        self.persisted.participants[1].confirmation_method = "manual"
        self.persisted._save_state()
        cog = match_module.MatchCommands(self.bot)
        with patch_sites(('elo_bot.extensions.match.queue.datetime', 'elo_bot.extensions.match.lifecycle.datetime', 'elo_bot.extensions.match.bases.datetime', 'elo_bot.extensions.match.hosting.datetime', 'elo_bot.features.queue.state.datetime', 'elo_bot.features.queue.matching.datetime', 'elo_bot.features.matches.resources.datetime', 'elo_bot.features.matches.lifecycle.datetime', 'elo_bot.features.matches.attack_bases.datetime', 'elo_bot.features.results.recording.datetime')) as clock:
            clock.now.return_value.timestamp.return_value = 44200.0
            await cog.auto_match_confirm.callback.func(cog)

        participant = self.persisted.participants[1]
        self.assertEqual((participant.confirmed_at, participant.confirmation_method), (44000.0, "manual"))

    async def test_automatic_cancellation_waits_twelve_hours(self) -> None:
        self.persisted.matched_time = 1000.0
        for participant in self.persisted.participants:
            participant.confirmed = False
        self.model.find.return_value.to_list = AsyncMock(return_value=[self.persisted])
        cog = match_module.MatchCommands(self.bot)
        with patch_sites(('elo_bot.extensions.match.queue.datetime', 'elo_bot.extensions.match.lifecycle.datetime', 'elo_bot.extensions.match.bases.datetime', 'elo_bot.extensions.match.hosting.datetime', 'elo_bot.features.queue.state.datetime', 'elo_bot.features.queue.matching.datetime', 'elo_bot.features.matches.resources.datetime', 'elo_bot.features.matches.lifecycle.datetime', 'elo_bot.features.matches.attack_bases.datetime', 'elo_bot.features.results.recording.datetime')) as clock, \
                patch('elo_bot.extensions.match.lifecycle.cancel_match', new_callable=AsyncMock) as cancel:
            clock.now.return_value.timestamp.return_value = 44199.0
            await cog.auto_match_cancel.callback.func(cog)
            cancel.assert_not_awaited()
            clock.now.return_value.timestamp.return_value = 44200.0
            await cog.auto_match_cancel.callback.func(cog)
            cancel.assert_awaited_once_with(self.bot, "TOKEN")

    async def test_failed_message_id_write_is_recovered_without_resending(self) -> None:
        self.collection.update_one.side_effect = PyMongoError("write failed")
        with self.assertRaises(PyMongoError):
            await match_lifecycle_module.confirm_match(self.bot, "TOKEN")
        self.assertIsNone(self.persisted.thread_message_id)
        self.messages[0].pin.assert_not_awaited()
        self.collection.update_one.side_effect = self.bind

        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        self.thread.send.assert_awaited_once()
        self.messages[0].pin.assert_awaited_once()
        self.assertEqual(self.persisted.thread_message_id, 456)

    async def test_recovery_skips_a_match_scheduled_while_waiting_for_the_shared_lock(self) -> None:
        from elo_bot.features.matches.message_lock import match_message_lock

        self.persisted.thread = "123"
        self.persisted._save_state()
        self.model.find.return_value.to_list = AsyncMock(return_value=[self.persisted.model_copy(deep=True)])
        cog = match_module.MatchCommands(self.bot)
        started = anyio.Event()

        async def recover():
            started.set()
            await cog.auto_match_confirm.callback.func(cog)

        with anyio.fail_after(5):
            async with anyio.create_task_group() as tasks, match_message_lock("123"):
                tasks.start_soon(recover)
                await started.wait()
                self.persisted.times = [3_000_000_000, 3_000_000_000]

        self.thread.send.assert_not_awaited()
        self.thread.fetch_pinned_messages.assert_not_awaited()

    async def test_concurrent_confirmation_does_not_duplicate_thread_or_message(self) -> None:
        entered, release, retrying = anyio.Event(), anyio.Event(), anyio.Event()

        async def send(*args, **kwargs):
            entered.set()
            await release.wait()
            return await self.send_message(*args, **kwargs)

        async def retry():
            retrying.set()
            await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        self.thread.send.side_effect = send
        with anyio.fail_after(2):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(match_lifecycle_module.confirm_match, self.bot, "TOKEN")
                await entered.wait()
                tasks.start_soon(retry)
                await retrying.wait()
                release.set()

        self.channel.create_private_thread.assert_awaited_once()
        self.thread.send.assert_awaited_once()

    async def test_stale_binding_does_not_replace_a_newer_announcement(self) -> None:
        stale = self.persisted.model_copy(deep=True)
        self.persisted.thread = "321"
        self.persisted.thread_message_id = 789

        bound = await lifecycle_module.attach_thread_message(stale, 456)

        self.assertFalse(bound)
        self.assertEqual(self.persisted.thread_message_id, 789)
        self.assertIsNone(stale.thread_message_id)

    async def test_legacy_pin_is_adopted_without_resending(self) -> None:
        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")
        self.persisted.thread_message_id = None
        self.persisted._save_state()
        self.thread.send.reset_mock()

        await match_lifecycle_module.confirm_match(self.bot, "TOKEN")

        self.assertEqual(self.persisted.thread_message_id, 456)
        self.thread.send.assert_not_awaited()
        self.thread.fetch_message.assert_not_awaited()
