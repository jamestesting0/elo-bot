import unittest
import asyncio
import json
from datetime import datetime
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import interactions as ipy
from beanie import PydanticObjectId
from beanie.odm.fields import ExpressionField, LinkInfo, LinkTypes
from beanie.odm.settings.document import DocumentSettings
from pymongo.errors import OperationFailure
from interactions.api.http.http_client import HTTPClient

from elo_bot.discord.interactions import RoleSnapshotComponentContext
from elo_bot.extensions import match as commands
from elo_bot.db import Match, Participant, Player, Queue, ServerState
from elo_bot.db.player_models import QueueDistrictSelection
from elo_bot.features.queue.policy import QUEUE_TIER_AGED, QUEUE_TIERS
from tests._contexts import PROMPT_CANCEL, PROMPT_CONFIRM, prompt_context
from tests._patch_sites import patch_sites
import elo_bot.features.matches.lifecycle as lifecycle_module
import elo_bot.extensions.match as match_module
import elo_bot.features.queue.matching as matching_module
import elo_bot.features.queue.state as state_module
import elo_bot.extensions.match.lifecycle as match_lifecycle_module
import elo_bot.extensions.match.queue as match_queue_module
import elo_bot.extensions.match.results as match_results_module
from elo_bot.features.hosting.self_hosted.invitations import PAIRING_GRANTS
from elo_bot.extensions.self_service import is_automatic_match_thread_member


DISTRICTS = ["Barbarian Camp", "Balloon Lagoon", "Dragon Cliffs"]


class TestQueuedDistrictSelection(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        for model in (Queue, Player, Match):
            self.enterContext(patch.object(model, "_document_settings", DocumentSettings(
                name=model.Settings.name, use_state_management=True,
                state_management_replace_objects=getattr(model.Settings, "state_management_replace_objects", False),
            )))
        for model, field in ((Queue, "tier"), (Player, "user_id"), (Match, "token")):
            self.enterContext(patch.object(model, field, ExpressionField(field), create=True))
        self.enterContext(patch.object(Player, "get_pymongo_collection", return_value=SimpleNamespace(name="players")))
        self.enterContext(patch.object(Queue, "_link_fields", {
            "players": LinkInfo(field_name="players", lookup_field_name="players", document_class=Player,
                                link_type=LinkTypes.LIST),
        }))
        self.enterContext(patch_sites(('elo_bot.extensions.match.queue.QUEUE_OPERATION_LOCK', 'elo_bot.extensions.match.lifecycle.QUEUE_OPERATION_LOCK', 'elo_bot.features.queue.policy.QUEUE_OPERATION_LOCK', 'elo_bot.features.queue.matching.QUEUE_OPERATION_LOCK', 'elo_bot.features.matches.lifecycle.QUEUE_OPERATION_LOCK'), anyio.Lock()))
        self.players = {
            user_id: Player.model_construct(id=user_id, user_id=user_id, tag="#TAG", elo=1000, highest_elo=1000)
            for user_id in ("111", "222", "333", "444")
        }
        self.queues = {tier: Queue.model_construct(id=PydanticObjectId(), tier=tier) for tier in match_queue_module.QUEUE_TIERS}
        self.matches = {}
        self.events = []
        self.fail_queue = False
        self.fail_queue_tier = None
        self.fail_match = False
        self.fail_insert = False
        self.pause_queue = False
        self.write_started = anyio.Event()
        self.release_write = anyio.Event()
        self.users = {user_id: MagicMock(id=int(user_id), mention=f"<@{user_id}>", send=AsyncMock())
                      for user_id in self.players}
        self.bot = MagicMock(user=MagicMock(id=commands.BOT_ID), owner=MagicMock(id=999),
                             fetch_user=AsyncMock(side_effect=lambda uid: self.users[str(uid)]))
        self.bot.http.request = AsyncMock(return_value={"user_id": "111"})
        self.main_guild = MagicMock(fetch_member=AsyncMock(
            side_effect=lambda uid: MagicMock(id=int(uid), display_name=f"Player {uid}"),
        ))
        self.bot.fetch_guild = AsyncMock(return_value=self.main_guild)
        self.cog = match_module.MatchCommands(self.bot)
        self.enterContext(patch.object(Queue, "find_one", new=AsyncMock(
            side_effect=lambda query, **kwargs: self.snapshot(self.queues[query["tier"]]),
        )))
        self.enterContext(patch.object(Player, "find_one", new=AsyncMock(
            side_effect=lambda query, **kwargs: self.snapshot(self.players[query["user_id"]]),
        )))
        self.enterContext(patch.object(ServerState, "current", new=AsyncMock(
            return_value=SimpleNamespace(queue_disabled=False),
        )))
        self.enterContext(patch('elo_bot.features.queue.matching.get_last_opponent', new=AsyncMock(return_value=None)))
        self.enterContext(patch_sites(('elo_bot.features.matches.lifecycle.get_base_quality', 'elo_bot.features.matches.attack_bases.get_base_quality'), return_value=("Good", "Good")))

        async def persist_queue(document, updates, **kwargs):
            if self.fail_queue or document.tier == self.fail_queue_tier:
                raise OperationFailure("queue write failed")
            if self.pause_queue:
                self.pause_queue = False
                self.write_started.set()
                await self.release_write.wait()
            for field, value in updates.items():
                if field == "players":
                    value = [self.snapshot(self.players[reference.id]) for reference in value]
                if field == "district_selections":
                    value = {uid: QueueDistrictSelection.model_validate(selection) for uid, selection in value.items()}
                setattr(self.queues[document.tier], field, deepcopy(value))
            self.events.append("queue-write")
            return document

        async def insert_match(document, **kwargs):
            if self.fail_insert:
                raise OperationFailure("match insert failed")
            document.id = PydanticObjectId()
            self.matches[document.token] = self.snapshot(document)
            self.events.append("match-insert")
            return document

        async def persist_match(document, updates, **kwargs):
            if self.fail_match:
                raise OperationFailure("match write failed")
            for field, value in updates.items():
                if "." in field:
                    parts = field.split(".")
                    target = self.matches[document.token]
                    for part in parts[:-1]:
                        target = target[int(part)] if part.isdigit() else getattr(target, part)
                    if parts[-1].isdigit():
                        target[int(parts[-1])] = deepcopy(value)
                    else:
                        setattr(target, parts[-1], deepcopy(value))
                    continue
                if field == "participants":
                    value = [Participant.model_validate(participant) for participant in value]
                setattr(self.matches[document.token], field, deepcopy(value))
            self.events.append("match-write")
            return document

        async def find_match(query, **kwargs):
            if "token" in query:
                match = self.matches.get(query["token"])
                return self.snapshot(match) if match else None
            identity = query["participants"]["$elemMatch"]
            return next((self.snapshot(match) for match in self.matches.values()
                         if any(p.user_id == identity["user_id"] and p.queue_attempt_id == identity["queue_attempt_id"]
                                for p in match.participants)), None)

        def find_matches(query):
            return MagicMock(to_list=AsyncMock(return_value=[self.snapshot(match) for match in self.matches.values()
                             if any(p.user_id == query["participants.user_id"] for p in match.participants)]))

        async def confirm_match(bot, token):
            self.assertTrue(all(participant.confirmed for participant in self.matches[token].participants))
            self.matches[token].thread = "9001"
            self.events.append("thread-created")
            return "9001"

        self.enterContext(patch.object(Queue, "set", new=persist_queue))
        self.enterContext(patch.object(Match, "insert", new=insert_match))
        self.enterContext(patch.object(Match, "set", new=persist_match))
        self.enterContext(patch.object(Match, "find_one", new=AsyncMock(side_effect=find_match)))
        self.enterContext(patch.object(Match, "find", side_effect=find_matches))
        self.confirm_thread = self.enterContext(patch_sites(('elo_bot.extensions.match.lifecycle.confirm_match', 'elo_bot.features.matches.lifecycle.confirm_match'), new=AsyncMock(
            side_effect=confirm_match,
        )))

    @staticmethod
    def snapshot(document):
        copy = document.model_copy(deep=True)
        copy._save_state()
        return copy

    def context(self, user_id="111", custom_id=None, values=None):
        ctx = MagicMock(spec=ipy.ComponentContext if custom_id else ipy.SlashContext)
        ctx.author = MagicMock(spec=ipy.Member, id=int(user_id))
        ctx.author.has_role.return_value = False
        ctx.channel = MagicMock(id=1234)
        ctx.guild = None  # match confirmation and reveal buttons are pressed in DMs
        ctx.bot = self.bot
        # District picks mark their choice in the message's first three rows, as every picker lays them out.
        components = match_queue_module.queue_district_components(
            user_id, QueueDistrictSelection(attempt_id="PICKER", districts=[None] * 3),
            match_queue_module.get_district_options(True, True))
        ctx.message = MagicMock(components=components, embeds=[ipy.Embed(title="**Queue**")], edit=AsyncMock(),
                                content="")
        ctx.custom_id = custom_id
        ctx.kwargs = {}
        ctx.args = []
        ctx.values = values or []
        ctx.defer = AsyncMock()
        ctx.delete = AsyncMock()
        ctx.edit = AsyncMock()
        ctx.edit_origin = AsyncMock()

        async def send(*args, **kwargs):
            self.events.append("send:" + (str(args[0]) if args else ""))
            return MagicMock(id=700)

        ctx.send = AsyncMock(side_effect=send)

        async def edit_origin(**kwargs):
            self.events.append("edit:" + str(kwargs.get("content")))

        ctx.edit_origin = AsyncMock(side_effect=edit_origin)

        async def follow_up(payload, *_args):
            self.events.append("send:" + str(payload.get("content")))
            return {"id": "700", "channel_id": "1234"}

        prompt_context(ctx, self.bot)
        ctx.token = "token"
        self.bot.http.post_followup = AsyncMock(side_effect=follow_up)
        self.bot.cache.place_message_data.return_value = MagicMock(id=700)
        return ctx

    def replied(self) -> str:
        """The latest private follow-up; it leaves the clicked message as it was."""
        return self.bot.http.post_followup.await_args.args[0]["content"]

    @staticmethod
    def shown(ctx) -> str:
        """The status line the click wrote into the clicked message."""
        return ctx.edit_origin.await_args.kwargs["content"]

    async def invoke(self, command, ctx, **kwargs):
        callback = getattr(self.cog, command).callback
        await getattr(callback, "func", callback)(self.cog, ctx, **kwargs)

    def seed(self, user_id="111", *, tier=3, districts=None, confirmed=False):
        queue = self.queues[tier]
        queue.players.append(self.snapshot(self.players[user_id]))
        queue.entered_at[user_id] = 3_000_000_000.0
        selection = QueueDistrictSelection(attempt_id=f"ATTEMPT{user_id}", districts=districts or [None] * 3,
                                           confirmed=confirmed)
        queue.district_selections[user_id] = selection
        return selection

    def action(self, selection, action="confirm", *, user_id="111", index=None, values=None):
        identity = f"queued_{action}|{user_id}|{selection.attempt_id}"
        return self.context(user_id, identity + (f"|{index}" if index is not None else ""), values)

    def http_context(self, selection, action="cancel", *, message_id=701):
        self.bot.cache.get_member.return_value = self.context().author
        self.bot.app.id = 999
        payloads = {
            message_id: {
                "id": str(message_id), "channel_id": "1234", "flags": 64,
                "content": "You are in the match-making queue and will be notified when an opponent is found.",
                "components": [row.to_dict() for row in match_queue_module.queue_district_components(
                    "111", selection, match_queue_module.get_district_options(True, True),
                )],
            },
        }

        # Like Discord: after a deferred update or an update, an interaction's original response is the clicked
        # message; after a deferred reply it is that reply. Follow-ups are always new messages.
        self.click_messages = {"offline-queue-click": message_id}
        updated, replies = set(), {}

        def store(target, payload):
            payloads.setdefault(target, {"id": str(target), "channel_id": "1234", "flags": 64})
            payloads[target].update(deepcopy(payload))
            self.events.append(f"display:{target}")
            return deepcopy(payloads[target])

        async def edit_interaction(*args, **kwargs):
            payload, _app_id, token, message_id = (*args, "@original")[:4] if len(args) >= 3 else (
                kwargs["payload"], kwargs["application_id"], kwargs["token"], kwargs.get("message_id", "@original"))
            message_id = kwargs.get("message_id", message_id)
            if message_id != "@original":
                return store(int(message_id), payload)
            if token in updated:
                return store(self.click_messages[token], payload)
            return store(replies.setdefault(token, max(payloads) + 1), payload)

        async def initial_response(payload, _interaction_id, token, **_kwargs):
            match payload["type"]:
                case ipy.CallbackType.DEFERRED_UPDATE_MESSAGE:
                    updated.add(token)
                case ipy.CallbackType.UPDATE_MESSAGE:
                    updated.add(token)
                    store(self.click_messages[token], payload["data"])
                case ipy.CallbackType.DEFERRED_CHANNEL_MESSAGE_WITH_SOURCE:
                    pass
                case _:
                    replies[token] = max(payloads) + 1
                    store(replies[token], payload["data"])

        async def follow_up(payload, _app_id, _token, **_kwargs):
            return store(max(payloads) + 1, payload)

        async def interaction_message(_app_id, token, **_kwargs):
            return deepcopy(payloads[self.click_messages[token] if token in updated else replies[token]])

        self.bot.http.post_initial_response = AsyncMock(side_effect=initial_response)
        self.bot.http.edit_interaction_message = AsyncMock(side_effect=edit_interaction)
        self.bot.http.post_followup = AsyncMock(side_effect=follow_up)
        self.bot.http.get_interaction_message = AsyncMock(side_effect=interaction_message)
        self.bot.http.edit_message = AsyncMock(side_effect=ipy.errors.NotFound(MagicMock(status=404)))
        cached = {}

        def place_message(data):
            message = ipy.Message.from_dict(deepcopy(data), self.bot)
            cached[int(message.id)] = message
            return message

        def get_message(channel, mid):
            return cached[int(mid)] if int(mid) in cached else place_message(payloads[int(mid)])

        self.bot.cache.get_message.side_effect = get_message
        self.bot.cache.place_message_data.side_effect = place_message
        ctx = RoleSnapshotComponentContext(self.bot)
        ctx.id, ctx.token, ctx.author_id = 800, "offline-queue-click", 111
        ctx.channel_id, ctx.guild_id, ctx.message_id = 1234, 50, message_id
        ctx.custom_id, ctx.values = f"queued_{action}|111|{selection.attempt_id}", []
        return ctx, payloads

    async def promote(self, now):
        await state_module.promote_due_players(
            {tier: await state_module.get_match_queue(tier) for tier in QUEUE_TIERS}, now)

    async def pair(self, tier=3):
        # Pair the first waiting player as a matching run would, at the Aged range so district tests can use any gap.
        async with match_queue_module.QUEUE_OPERATION_LOCK:
            queue = await matching_module.get_match_queue(tier)
            anchor = queue.players[0]
            await matching_module.match_with_best_queue(
                self.bot, anchor, QUEUE_TIER_AGED, None, [queue],
                token_attempt=queue.token_attempts.get(anchor.user_id), home_queue=queue,
            )
        return next(reversed(self.matches.values()))

    async def test_unmatched_response_has_three_single_selects_and_familiar_buttons(self):
        ctx = self.context()
        await self.invoke("match_queue", ctx)
        payload = ctx.send.await_args.kwargs
        rows = payload["components"]
        self.assertEqual(len(rows), 4)
        self.assertIn("Optionally", payload["embed"].description)
        self.assertEqual([row.components[0].max_values for row in rows[:3]], [1, 1, 1])
        self.assertEqual([[option.value for option in row.components[0].options] for row in rows[:3]],
                         match_queue_module.get_district_options(True, True))
        self.assertEqual([button.label for button in rows[3].components], ["Cancel", "Confirm"])
        self.assertEqual([button.style for button in rows[3].components],
                         [ipy.ButtonStyle.DANGER, ipy.ButtonStyle.SUCCESS])
        self.assertTrue(self.queues[3].district_selections["111"].attempt_id)
        self.assertLess(self.events.index("queue-write"), next(i for i, event in enumerate(self.events)
                                                             if event.startswith("send:")))

    async def test_existing_queue_button_uses_optional_picker(self):
        ctx = self.context(custom_id="match_queue")
        await self.invoke("match_queue_button", ctx)
        self.assertEqual(len(ctx.send.await_args.kwargs["components"]), 4)

    async def test_registered_queue_callback_serializes_ephemeral_picker_through_mocked_http(self):
        self.bot.cache.get_member.return_value = self.context().author
        self.bot.app.id = 999
        self.bot.http.post_initial_response = AsyncMock()
        self.bot.http.edit_interaction_message = AsyncMock(return_value={"id": "701", "channel_id": "1234"})
        ctx = ipy.SlashContext(self.bot)
        ctx.id = 700
        ctx.token = "local-probe"
        ctx.author_id = 111
        await self.invoke("match_queue", ctx)
        defer_payload = self.bot.http.post_initial_response.await_args.args[0]
        self.assertEqual(defer_payload["type"], 5)
        self.assertEqual(defer_payload["data"]["flags"], 64)
        payload = self.bot.http.edit_interaction_message.await_args.args[0]
        self.assertEqual(payload["flags"], 64)
        self.assertEqual(payload["embeds"][0]["title"], "**Match-making Queue**")
        rows = payload["components"]
        self.assertEqual(len(rows), 4)
        self.assertEqual([row["components"][0]["max_values"] for row in rows[:3]], [1, 1, 1])
        selection = self.queues[3].district_selections["111"]
        self.assertEqual(rows[3]["components"][1]["custom_id"], f"queued_confirm|111|{selection.attempt_id}")

        click, messages = self.http_context(selection)
        self.events.clear()
        await self.invoke("queued_district_action", click)
        self.bot.http.edit_message.assert_not_awaited()
        self.assertEqual(messages[701]["components"], [])
        self.assertFalse(self.queues[3].players)
        self.assertFalse(self.queues[3].district_selections)
        self.assertIn("removed from the match-making queue", messages[701]["content"])
        self.assertNotIn(702, messages)
        self.assertLess(self.events.index("queue-write"), self.events.index("display:701"))
        dequeue = self.context()
        await self.invoke("match_dequeue", dequeue)
        self.assertIn("not currently in", dequeue.send.await_args.args[0])

    async def test_ephemeral_confirm_saves_choices_and_keeps_the_picker_editable(self):
        selection = self.seed(districts=DISTRICTS)
        ctx, messages = self.http_context(selection, "confirm")
        await self.invoke("queued_district_action", ctx)
        self.bot.http.edit_message.assert_not_awaited()
        self.assertTrue(self.queues[3].district_selections["111"].confirmed)
        self.assertFalse(any(component.get("disabled", False) for row in messages[701]["components"]
                             for component in row["components"]))
        self.assertIn("Districts saved", messages[701]["content"])
        self.assertIn("change them until an opponent is found", messages[701]["content"])
        self.assertNotIn(702, messages)

    async def test_dequeue_removes_registered_discord_user_from_every_queue_tier(self):
        self.players["111"].id = "registration-id"
        for tier in match_queue_module.QUEUE_TIERS:
            self.seed(tier=tier)
        ctx = self.context()
        await self.invoke("match_dequeue", ctx)
        self.assertIn("removed from the match-making queue", ctx.send.await_args.args[0])
        for queue in self.queues.values():
            self.assertFalse(queue.players)
            self.assertFalse(queue.entered_at)
            self.assertFalse(queue.district_selections)

    async def test_matched_ephemeral_cancel_retires_the_exact_picker_and_confirmation_prompt(self):
        for choice in ("confirm", "cancel"):
            with self.subTest(choice=choice):
                selection = self.seed()
                self.seed("222")
                match = await self.pair()
                ctx, messages = self.http_context(selection)

                async def reply(**kwargs):
                    response = RoleSnapshotComponentContext(self.bot)
                    response.id, response.token, response.author_id = 801, "offline-cancel-reply", 111
                    response.channel_id, response.guild_id, response.message_id = 1234, 50, int(kwargs["messages"])
                    response.custom_id = f"prompt_{choice}|{ctx.id}"
                    self.click_messages[response.token] = response.message_id
                    return SimpleNamespace(ctx=response)

                async def delete(captured, **kwargs):
                    self.matches.pop(captured.token)
                    return True

                self.bot.wait_for_component = AsyncMock(side_effect=reply)
                with patch_sites(('elo_bot.extensions.match.lifecycle.delete_unreserved_match', 'elo_bot.features.matches.lifecycle.delete_unreserved_match'), new=AsyncMock(side_effect=delete)), \
                        patch.object(Player, "set", new=AsyncMock()):
                    await self.invoke("queued_district_action", ctx)
                self.bot.http.edit_message.assert_not_awaited()
                # The prompt (702) states the outcome and loses its buttons; no third message is sent.
                self.assertEqual(messages[702]["components"], [])
                self.assertNotIn(703, messages)
                if choice == "confirm":
                    self.assertNotIn(match.token, self.matches)
                    self.assertTrue(all(component["disabled"] for row in messages[701]["components"]
                                        for component in row["components"]))
                    self.assertIn("successfully cancelled", messages[702]["content"])
                else:
                    self.assertIn(match.token, self.matches)
                    self.assertFalse(messages[701]["components"][3]["components"][0]["disabled"])
                    self.assertIn("Cancelled. Nothing changed.", messages[702]["content"])

    async def test_presets_preselect_only_eligible_primary_and_remain_editable(self):
        player = self.players["111"]
        player.district_presets = ["Wizard Valley", "Golem Quarry", "Capital Peak"]
        player.secondary_district_presets = list(DISTRICTS)
        player.elo = 1200
        player.capital_peak_enabled = False
        ctx = self.context()
        await self.invoke("match_queue", ctx)
        payload = ctx.send.await_args.kwargs
        self.assertIn("preset is loaded", payload["embed"].description)
        rows = payload["components"]
        self.assertEqual([[option.value for option in row.components[0].options if option.default]
                          for row in rows[:3]], [[], ["Golem Quarry"], []])
        selection = self.queues[3].district_selections["111"]
        select_ctx = self.action(selection, "district", index=1, values=["Balloon Lagoon"])
        await self.invoke("queued_district_action", select_ctx)
        self.assertEqual(self.queues[3].district_selections["111"].districts[1], "Balloon Lagoon")
        self.assertEqual(player.district_presets, ["Wizard Valley", "Golem Quarry", "Capital Peak"])
        self.assertEqual(player.secondary_district_presets, DISTRICTS)
        self.assertFalse(self.queues[3].district_selections["111"].confirmed)
        self.assertIn("Unsaved changes", self.shown(select_ctx))

    async def test_selection_then_confirm_keeps_this_attempt_editable_for_reconfirmation(self):
        selection = self.seed()
        for index, district in enumerate(DISTRICTS):
            await self.invoke("queued_district_action", self.action(selection, "district", index=index, values=[district]))
        confirm = self.action(selection)
        await self.invoke("queued_district_action", confirm)
        saved = self.queues[3].district_selections["111"]
        self.assertTrue(saved.confirmed)
        self.assertEqual(saved.districts, DISTRICTS)
        rows = confirm.edit_origin.await_args.kwargs["components"]
        self.assertFalse(any(component.disabled for row in rows for component in row.components))
        self.assertIn("change them until an opponent is found", self.shown(confirm))
        await self.invoke("queued_district_action", self.action(selection))
        self.assertTrue(self.queues[3].district_selections["111"].confirmed)
        edit = self.action(selection, "district", index=0, values=["Skeleton Park"])
        await self.invoke("queued_district_action", edit)
        updated = ["Skeleton Park", *DISTRICTS[1:]]
        self.assertEqual(self.queues[3].district_selections["111"].districts, updated)
        self.assertFalse(self.queues[3].district_selections["111"].confirmed)
        self.assertIn("Unsaved changes", self.shown(edit))
        await self.invoke("queued_district_action", self.action(selection))
        self.assertTrue(self.queues[3].district_selections["111"].confirmed)
        self.assertEqual(self.queues[3].district_selections["111"].districts, updated)
        self.assertEqual(len(self.queues[3].players), 1)

    async def test_reselected_draft_is_not_auto_confirmed_if_pairing_precedes_reconfirmation(self):
        selection = self.seed(districts=DISTRICTS, confirmed=True)
        self.seed("222")
        await self.invoke("queued_district_action", self.action(selection, "district", index=0,
                                                               values=["Skeleton Park"]))
        match = await self.pair()
        self.assertEqual(match.participants[0].districts, ["Skeleton Park", *DISTRICTS[1:]])
        self.assertFalse(match.participants[0].confirmed)
        self.assertFalse(match.participants[0].queue_districts_locked)
        ctx = self.action(selection, "district", index=1, values=["Golem Quarry"])
        await self.invoke("queued_district_action", ctx)
        self.assertEqual(self.matches[match.token].participants[0].districts[1], "Golem Quarry")

    async def test_reconfirmed_choices_lock_only_when_an_opponent_is_found(self):
        selection = self.seed(districts=DISTRICTS, confirmed=True)
        self.seed("222")
        await self.invoke("queued_district_action", self.action(selection, "district", index=0,
                                                               values=["Skeleton Park"]))
        await self.invoke("queued_district_action", self.action(selection))
        match = await self.pair()
        expected = ["Skeleton Park", *DISTRICTS[1:]]
        self.assertEqual(match.participants[0].districts, expected)
        self.assertTrue(match.participants[0].confirmed)
        self.assertTrue(match.participants[0].queue_districts_locked)
        ctx = self.action(selection, "district", index=0, values=[DISTRICTS[0]])
        await self.invoke("queued_district_action", ctx)
        self.assertIn("already confirmed", self.shown(ctx))
        self.assertEqual(ctx.edit_origin.await_args.kwargs["components"], [])
        self.assertEqual(self.matches[match.token].participants[0].districts, expected)

    async def test_failed_reselection_preserves_the_saved_confirmation_and_choices(self):
        selection = self.seed(districts=DISTRICTS, confirmed=True)
        self.fail_queue = True
        ctx = self.action(selection, "district", index=0, values=["Skeleton Park"])
        with self.assertLogs(level="ERROR"):
            await self.invoke("queued_district_action", ctx)
        self.assertEqual(self.queues[3].district_selections["111"].districts, DISTRICTS)
        self.assertTrue(self.queues[3].district_selections["111"].confirmed)
        self.assertIn("could not be saved", self.replied())
        ctx.edit_origin.assert_not_awaited()

    async def test_reselection_serializes_before_pairing_without_confirming_the_changed_draft(self):
        selection = self.seed(districts=DISTRICTS, confirmed=True)
        self.seed("222")
        self.pause_queue = True

        async def reselect():
            await self.invoke("queued_district_action", self.action(selection, "district", index=0,
                                                                   values=["Skeleton Park"]))

        with anyio.fail_after(3):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(reselect)
                await self.write_started.wait()
                tasks.start_soon(self.pair)
                await anyio.wait_all_tasks_blocked()
                self.release_write.set()
        participant = next(iter(self.matches.values())).participants[0]
        self.assertEqual(participant.districts, ["Skeleton Park", *DISTRICTS[1:]])
        self.assertFalse(participant.confirmed)
        self.assertFalse(participant.queue_districts_locked)

    async def test_invalid_values_and_incomplete_confirm_never_write_success(self):
        selection = self.seed()
        for values in ([], ["Barbarian Camp", "Skeleton Park"], ["Barbarian Camp"] * 2, ["Dragon Cliffs"]):
            ctx = self.action(selection, "district", index=0, values=values)
            await self.invoke("queued_district_action", ctx)
            self.assertIn("not available", self.replied())
        for index in range(3):
            self.queues[3].district_selections["111"].districts = list(DISTRICTS)
            self.queues[3].district_selections["111"].districts[index] = None
            ctx = self.action(selection)
            await self.invoke("queued_district_action", ctx)
            self.assertIn("all three", self.replied())
            self.assertFalse(self.queues[3].district_selections["111"].confirmed)
        self.assertNotIn("queue-write", self.events)

    async def test_wrong_owner_cannot_modify_or_retire_picker(self):
        selection = self.seed()
        for action in ("confirm", "cancel", "district"):
            ctx = self.action(selection, action, index=0 if action == "district" else None, values=["Skeleton Park"])
            ctx.author.id = 222
            await self.invoke("queued_district_action", ctx)
            self.assertIn("other user's", self.replied())
            ctx.edit_origin.assert_not_awaited()
        self.assertEqual(self.queues[3].district_selections["111"].districts, [None] * 3)
        self.assertNotIn("queue-write", self.events)

    async def test_locked_cancel_removes_exact_entry_and_stale_controls_cannot_touch_requeue(self):
        old = self.seed(districts=DISTRICTS, confirmed=True)
        await self.invoke("queued_district_action", self.action(old, "cancel"))
        self.assertFalse(self.queues[3].players)
        self.assertFalse(self.queues[3].district_selections)
        await self.invoke("match_queue", self.context())
        new = self.queues[3].district_selections["111"].model_copy(deep=True)
        self.assertNotEqual(new.attempt_id, old.attempt_id)
        for action in ("confirm", "cancel", "district"):
            ctx = self.action(old, action, index=0 if action == "district" else None, values=["Skeleton Park"])
            await self.invoke("queued_district_action", ctx)
            self.assertIn("no longer active", self.shown(ctx))
            self.assertEqual(ctx.edit_origin.await_args.kwargs["components"], [])
        self.assertEqual(self.queues[3].district_selections["111"], new)
        self.assertEqual(len(self.queues[3].players), 1)

    async def test_slash_dequeue_invalidates_the_optional_controls(self):
        selection = self.seed()
        await self.invoke("match_dequeue", self.context())
        ctx = self.action(selection)
        await self.invoke("queued_district_action", ctx)
        self.assertIn("no longer active", self.shown(ctx))
        self.assertEqual(self.queues[3].district_selections, {})

    async def test_choices_survive_reload_promotion_and_interrupted_transfer(self):
        selection = self.seed(districts=DISTRICTS, confirmed=True)
        async with match_queue_module.QUEUE_OPERATION_LOCK:
            # Seeded at 3_000_000_000: three hours in Normal, three in Priority, then a day in Mixed.
            for now in (3_000_010_800.0, 3_000_021_600.0, 3_000_108_000.0):
                await self.promote(now)
        restored = QueueDistrictSelection.model_validate(self.queues[0].district_selections["111"].model_dump())
        self.assertEqual(restored, selection)
        self.assertTrue(all(not self.queues[tier].district_selections for tier in (1, 2, 3)))
        ctx = self.action(selection, "cancel")
        await self.invoke("queued_district_action", ctx)
        self.assertIn("removed", self.shown(ctx))

    async def test_both_locked_choices_transfer_before_dequeue_and_create_thread(self):
        selections = [self.seed(uid, districts=DISTRICTS, confirmed=True) for uid in ("111", "222")]
        match = await self.pair()
        self.assertEqual([p.queue_attempt_id for p in match.participants], [s.attempt_id for s in selections])
        self.assertTrue(all(p.confirmed and p.queue_districts_locked for p in match.participants))
        self.assertEqual(match.thread, "9001")
        self.assertFalse(self.queues[3].players)
        self.assertEqual(self.queues[3].district_selections, {})
        self.assertLess(self.events.index("match-insert"), self.events.index("queue-write"))
        self.confirm_thread.assert_awaited_once()

    async def test_a_failed_thread_for_a_pre_confirmed_pair_leaves_the_match_for_the_sweep(self):
        for uid in ("111", "222"):
            self.seed(uid, districts=DISTRICTS, confirmed=True)
        self.confirm_thread.side_effect = TypeError("'NoneType' object is not subscriptable")
        with self.assertLogs(level="ERROR"):
            match = await self.pair()
        self.assertTrue(all(p.confirmed for p in match.participants))
        self.assertIsNone(match.thread)
        self.assertFalse(self.queues[3].players)

    async def test_one_confirmed_and_skip_selection_players_still_match(self):
        self.seed(districts=DISTRICTS, confirmed=True)
        self.seed("222")
        match = await self.pair()
        self.assertEqual([p.confirmed for p in match.participants], [True, False])
        self.assertIsNone(match.thread)
        self.assertFalse(self.queues[3].players)
        rows = self.users["222"].send.await_args.kwargs["components"]
        self.assertTrue(all(row.components[0].max_values == 1 for row in rows[:3]))
        self.assertEqual([button.label for button in rows[3].components], ["Cancel", "Confirm"])
        self.confirm_thread.assert_not_awaited()

    async def test_match_found_is_sent_while_the_self_host_lookup_is_waiting(self):
        self.seed()
        self.seed("222")
        entered = anyio.Event()
        release = anyio.Event()

        async def wait_for_membership(_route):
            entered.set()
            await release.wait()
            return {"user_id": "111"}

        self.bot.http.request.side_effect = wait_for_membership
        with anyio.fail_after(2):
            match = await self.pair()
            await entered.wait()
            try:
                self.assertIn(match.token, self.matches)
                self.assertFalse(self.queues[3].players)
                self.users["111"].send.assert_awaited_once()
                self.users["222"].send.assert_awaited_once()
                self.assertFalse(PAIRING_GRANTS["111"].done())
            finally:
                release.set()
            for task in list(PAIRING_GRANTS.values()):
                await task

    async def test_failed_self_host_join_recovers_on_the_next_pairing_through_discord_sdk(self):
        events = []
        members = {"222"}
        attempts = 0

        async def request(route):
            nonlocal attempts
            user = route.url.rsplit("/", 1)[-1]
            events.append((route.method, route.url.removeprefix("https://discord.com/api/v10")))
            if route.method == "GET":
                if user in members:
                    return {"user_id": user}
                raise ipy.errors.NotFound(SimpleNamespace(status=404, reason="Unknown Member"), discord_code=10007)
            self.assertEqual(route.method, "PUT")
            attempts += 1
            if attempts == 1:
                raise ipy.errors.Forbidden(SimpleNamespace(status=403, reason="Missing Permissions"))
            members.add(user)
            return None

        http = HTTPClient()
        http.request = AsyncMock(side_effect=request)
        self.bot.http = http
        self.bot.fetch_member = AsyncMock(return_value=MagicMock(has_role=MagicMock(return_value=False)))
        with patch("elo_bot.features.hosting.self_hosted.invitations.has_two_completed_matches",
                   new=AsyncMock(return_value=True)):
            self.seed()
            self.seed("222")
            with self.assertLogs(level="ERROR"):
                first = await self.pair()
                await asyncio.gather(*PAIRING_GRANTS.values(), return_exceptions=True)
            self.assertIn(first.token, self.matches)
            self.users["111"].send.assert_awaited_once()
            self.assertNotIn("111", members)
            self.matches.clear()
            self.seed()
            self.seed("222")
            second = await self.pair()
            await asyncio.gather(*PAIRING_GRANTS.values())
        self.assertIn(second.token, self.matches)
        self.assertEqual(self.users["111"].send.await_count, 2)
        self.assertEqual(attempts, 2)
        ctx = SimpleNamespace(bot=self.bot, author=SimpleNamespace(id=111))
        self.assertTrue(await is_automatic_match_thread_member(ctx))
        print("SELF_HOST_HTTP", json.dumps(events))

    async def test_unavailable_locked_districts_use_random_same_group_without_secondary_presets(self):
        self.players["111"].secondary_district_presets = list(DISTRICTS)
        self.players["222"].elo = 1200
        self.players["222"].capital_peak_enabled = False
        self.seed(districts=["Wizard Valley", "Golem Quarry", "Capital Peak"], confirmed=True)
        self.seed("222")
        with patch.object(lifecycle_module.random, "choice", side_effect=["Skeleton Park", "Goblin Mines"]) as random_choice:
            match = await self.pair()
        self.assertEqual(match.participants[0].districts, ["Skeleton Park", "Golem Quarry", "Goblin Mines"])
        self.assertEqual([call.args[0] for call in random_choice.call_args_list],
                         [["Barbarian Camp", "Skeleton Park"], ["Dragon Cliffs", "Goblin Mines"]])
        self.assertTrue(match.participants[0].confirmed)

    async def test_eligible_locked_districts_are_preserved(self):
        self.seed(districts=["Wizard Valley", "Golem Quarry", "Capital Peak"], confirmed=True)
        self.seed("222")
        with patch.object(lifecycle_module.random, "choice") as random_choice:
            match = await self.pair()
        self.assertEqual(match.participants[0].districts, ["Wizard Valley", "Golem Quarry", "Capital Peak"])
        random_choice.assert_not_called()

    async def test_pairing_before_queue_confirm_preserves_complete_preset_auto_confirmation(self):
        self.players["111"].district_presets = list(DISTRICTS)
        self.seed(districts=["Skeleton Park", "Golem Quarry", "Goblin Mines"])
        self.seed("222")
        match = await self.pair()
        self.assertTrue(match.participants[0].confirmed)
        self.assertEqual(match.participants[0].districts, DISTRICTS)
        ctx = self.action(QueueDistrictSelection(attempt_id="ATTEMPT111", districts=DISTRICTS))
        await self.invoke("queued_district_action", ctx)
        ctx.edit_origin.assert_awaited_once_with(
            content=f"{match_queue_module.ERROR_EMOJI} You have already confirmed this match.", components=[])

    async def test_draft_choices_transfer_without_unrequested_confirmation(self):
        selection = self.seed(districts=DISTRICTS)
        self.seed("222", districts=DISTRICTS, confirmed=True)
        match = await self.pair()
        self.assertFalse(match.participants[0].confirmed)
        self.assertEqual(match.participants[0].districts, DISTRICTS)
        ctx = self.action(selection)
        await self.invoke("queued_district_action", ctx)
        self.assertTrue(self.matches[match.token].participants[0].confirmed)
        self.assertEqual(self.matches[match.token].thread, "9001")
        self.assertIn("9001", self.shown(ctx))
        self.assertEqual(ctx.edit_origin.await_args.kwargs["components"], [])

    async def test_transitioned_selector_uses_current_match_availability_and_old_picker(self):
        selection = self.seed()
        self.players["222"].elo = 1200
        self.seed("222")
        match = await self.pair()
        invalid = self.action(selection, "district", index=0, values=["Wizard Valley"])
        await self.invoke("queued_district_action", invalid)
        self.assertIn("not available for this match", self.replied())
        valid = self.action(selection, "district", index=0, values=["Skeleton Park"])
        await self.invoke("queued_district_action", valid)
        self.assertEqual(self.matches[match.token].participants[0].districts[0], "Skeleton Park")
        old = self.context(custom_id=f"district_select|{match.token}|1", values=["Golem Quarry"])
        await self.invoke("district_select", old)
        self.assertEqual(self.matches[match.token].participants[0].districts[1], "Golem Quarry")
        # The pick shows as the select's choice instead of a separate receipt.
        rows = old.edit_origin.await_args.kwargs["components"]
        self.assertEqual([option.value for option in rows[1].components[0].options if option.default],
                         ["Golem Quarry"])
        old.send.assert_not_awaited()

    async def test_instant_match_has_no_optional_picker(self):
        self.seed("222")
        ctx = self.context()
        await self.invoke("match_queue", ctx)
        self.assertIn("match has been found", ctx.send.await_args.args[0])
        self.assertNotIn("components", ctx.send.await_args.kwargs)
        self.assertNotIn("embed", ctx.send.await_args.kwargs)
        self.assertIsNone(next(iter(self.matches.values())).participants[0].queue_attempt_id)
        self.assertFalse(self.queues[3].players)

    async def test_queue_response_rechecks_pairing_before_publication(self):
        selection = self.seed(districts=DISTRICTS)
        self.seed("222")
        await self.pair()
        ctx = self.context()
        await self.cog._send_queue_district_picker(ctx, selection, "queued")
        self.assertIn("match has been found", ctx.send.await_args.args[0])
        self.assertNotIn("components", ctx.send.await_args.kwargs)

    async def test_queue_response_rechecks_dequeue_before_publication(self):
        selection = self.seed()
        await self.invoke("match_dequeue", self.context())
        ctx = self.context()
        await self.cog._send_queue_district_picker(ctx, selection, "queued")
        self.assertIn("no longer active", ctx.send.await_args.args[0])
        self.assertNotIn("components", ctx.send.await_args.kwargs)

    async def test_beta_and_automatic_queue_preserve_their_entry_paths(self):
        self.bot.user.id = commands.BOT_ID + 1
        ctx = self.context()
        await self.invoke("match_queue", ctx)
        self.assertEqual(len(ctx.send.await_args.kwargs["components"]), 4)
        self.assertIn("111", self.queues[1].district_selections)
        self.players["222"].elo = 2000
        outcome = await match_queue_module.queue_player(self.bot, self.context("222").author)
        self.assertEqual(outcome.status, match_queue_module.QueueOutcomeStatus.BETA_QUEUED)
        self.assertIsNone(outcome.selection)
        self.assertNotIn("222", self.queues[1].district_selections)

    async def test_failed_queue_writes_never_announce_selection_confirmation_or_dequeue(self):
        selection = self.seed(districts=DISTRICTS)
        self.fail_queue = True
        for action in ("district", "confirm", "cancel"):
            ctx = self.action(selection, action, index=0 if action == "district" else None, values=["Skeleton Park"])
            with self.assertLogs(level="ERROR"):
                await self.invoke("queued_district_action", ctx)
            self.assertIn("could not be saved", self.replied())
            ctx.edit_origin.assert_not_awaited()
            self.assertFalse(self.queues[3].district_selections["111"].confirmed)
            self.assertEqual(self.queues[3].district_selections["111"].districts, DISTRICTS)
            self.assertTrue(self.queues[3].players)

    async def test_failed_confirmation_display_retains_committed_confirmation(self):
        selection = self.seed(districts=DISTRICTS)
        ctx = self.action(selection)
        ctx.edit_origin.side_effect = ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable"))
        with self.assertLogs(level="ERROR"):
            await self.invoke("queued_district_action", ctx)
        self.assertTrue(self.queues[3].district_selections["111"].confirmed)
        self.assertTrue(self.queues[3].players)
        self.assertIn("districts are saved", self.replied())
        self.assertIn("display could not be updated", self.replied())

    async def test_failed_queue_publication_retains_durable_entry(self):
        ctx = self.context()
        ctx.send.side_effect = ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable"))
        with self.assertRaises(ipy.errors.HTTPException):
            await self.invoke("match_queue", ctx)
        self.assertTrue(self.queues[3].players)
        self.assertIn("111", self.queues[3].district_selections)

    async def test_failed_match_insert_preserves_confirmed_choices_and_queue(self):
        self.seed(districts=DISTRICTS, confirmed=True)
        self.seed("222")
        self.fail_insert = True
        with self.assertRaises(OperationFailure):
            await self.pair()
        self.assertFalse(self.matches)
        self.assertTrue(self.queues[3].district_selections["111"].confirmed)
        self.assertEqual(len(self.queues[3].players), 2)
        self.users["111"].send.assert_not_awaited()

    async def test_match_publication_failure_retains_transferred_choices(self):
        self.seed(districts=DISTRICTS, confirmed=True)
        self.seed("222")
        self.users["111"].send.side_effect = ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable"))
        with self.assertRaises(ipy.errors.HTTPException):
            await self.pair()
        match = next(iter(self.matches.values()))
        self.assertTrue(match.participants[0].confirmed)
        self.assertEqual(match.participants[0].districts, DISTRICTS)
        self.assertFalse(self.queues[3].players)

    async def test_confirm_serializes_before_pairing_and_cannot_lose_choices(self):
        selection = self.seed(districts=DISTRICTS)
        self.seed("222", districts=DISTRICTS, confirmed=True)
        self.pause_queue = True

        async def confirm():
            await self.invoke("queued_district_action", self.action(selection))

        with anyio.fail_after(3):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(confirm)
                await self.write_started.wait()
                tasks.start_soon(self.pair)
                await anyio.wait_all_tasks_blocked()
                self.assertFalse(self.matches)
                self.release_write.set()
        match = next(iter(self.matches.values()))
        self.assertTrue(all(p.confirmed for p in match.participants))
        self.assertEqual(match.thread, "9001")

    async def test_cancel_serializes_before_pairing_and_preserves_other_player(self):
        selection = self.seed()
        self.seed("222")
        self.pause_queue = True

        async def cancel():
            await self.invoke("queued_district_action", self.action(selection, "cancel"))

        async def scheduled_matching():
            callback = self.cog.create_matches.callback
            await getattr(callback, "func", callback)(self.cog)

        self.enterContext(patch.object(ServerState, "update_fields", new=AsyncMock()))

        with anyio.fail_after(3):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(cancel)
                await self.write_started.wait()
                tasks.start_soon(scheduled_matching)
                await anyio.wait_all_tasks_blocked()
                self.release_write.set()
        self.assertFalse(self.matches)
        self.assertEqual([player.user_id for player in self.queues[3].players], ["222"])
        self.assertNotIn("111", self.queues[3].district_selections)

    async def test_started_or_newer_matches_cannot_be_affected_by_old_queue_controls(self):
        selection = self.seed(districts=DISTRICTS, confirmed=True)
        self.seed("222", districts=DISTRICTS, confirmed=True)
        match = await self.pair()
        before = match.model_dump()
        for action in ("confirm", "cancel", "district"):
            ctx = self.action(selection, action, index=0 if action == "district" else None, values=["Skeleton Park"])
            await self.invoke("queued_district_action", ctx)
            self.assertIn("already started", self.shown(ctx))
            self.assertEqual(ctx.edit_origin.await_args.kwargs["components"], [])
        self.assertEqual(match.model_dump(), before)
        match.participants[0].queue_attempt_id = "NEWATTEMPT"
        ctx = self.action(selection, "cancel")
        await self.invoke("queued_district_action", ctx)
        self.assertIn("no longer active", self.shown(ctx))
        self.assertIn(match.token, self.matches)

    async def test_transitioned_cancel_uses_existing_prompt_cooldown_and_bookkeeping(self):
        selection = self.seed()
        self.seed("222")
        match = await self.pair()
        ctx = self.action(selection, "cancel")
        response = self.context(custom_id=PROMPT_CONFIRM)
        self.bot.wait_for_component = AsyncMock(return_value=SimpleNamespace(ctx=response))
        self.players["111"].last_cancel = 0

        async def delete(captured, **kwargs):
            self.assertTrue(kwargs["pre_thread"])
            self.matches.pop(captured.token)
            self.events.append("match-delete")
            return True

        async def save_player(document, updates, **kwargs):
            for field, value in updates.items():
                setattr(self.players[document.user_id], field, value)
            self.events.append("player-write")
            return document

        with patch_sites(('elo_bot.extensions.match.lifecycle.delete_unreserved_match', 'elo_bot.features.matches.lifecycle.delete_unreserved_match'), new=AsyncMock(side_effect=delete)), \
                patch.object(Player, "set", new=save_player):
            await self.invoke("queued_district_action", ctx)
        self.assertIn("Are you sure", self.replied())
        self.assertIn("once in a week", self.replied())
        self.assertNotIn(match.token, self.matches)
        self.assertTrue(self.players["222"].priority)
        self.assertTrue(self.players["111"].last_cancel)
        self.assertIn("successfully cancelled", self.shown(response))
        self.users["222"].send.assert_awaited()
        self.assertLess(self.events.index("match-delete"), self.events.index("player-write"))

    async def test_complete_presets_are_loaded_editable_and_overridden_only_on_queue_confirm(self):
        self.players["111"].district_presets = list(DISTRICTS)
        ctx = self.context()
        await self.invoke("match_queue", ctx)
        rows = ctx.send.await_args.kwargs["components"]
        self.assertEqual([[option.value for option in row.components[0].options if option.default]
                          for row in rows[:3]], [[district] for district in DISTRICTS])
        self.assertFalse(any(row.components[0].disabled for row in rows))
        selection = self.queues[3].district_selections["111"]
        await self.invoke("queued_district_action", self.action(selection, "district", index=0,
                                                                 values=["Skeleton Park"]))
        await self.invoke("queued_district_action", self.action(selection))
        self.seed("222")
        match = await self.pair()
        self.assertEqual(match.participants[0].districts, ["Skeleton Park", "Balloon Lagoon", "Dragon Cliffs"])
        self.assertTrue(match.participants[0].confirmed)
        self.assertEqual(self.players["111"].district_presets, DISTRICTS)

    async def test_locked_choices_do_not_randomize_unused_permanent_presets(self):
        self.players["111"].district_presets = ["Wizard Valley", "Balloon Lagoon", "Capital Peak"]
        self.players["222"].elo = 1200
        self.players["222"].capital_peak_enabled = False
        self.seed(districts=DISTRICTS, confirmed=True)
        self.seed("222")
        with patch.object(lifecycle_module.random, "choice") as random_choice:
            match = await self.pair()
        self.assertEqual(match.participants[0].districts, DISTRICTS)
        random_choice.assert_not_called()

    async def test_immediate_pairing_transfers_queued_opponents_locked_choices(self):
        selection = self.seed("222", districts=DISTRICTS, confirmed=True)
        self.players["111"].district_presets = list(DISTRICTS)
        ctx = self.context()
        await self.invoke("match_queue", ctx)
        match = next(iter(self.matches.values()))
        self.assertEqual(match.participants[1].queue_attempt_id, selection.attempt_id)
        self.assertTrue(match.participants[1].queue_districts_locked)
        self.assertEqual(match.thread, "9001")
        self.assertNotIn("components", ctx.send.await_args.kwargs)

    async def test_repeat_join_resends_the_card_for_the_same_attempt(self):
        selection = self.seed()
        ctx = self.context()
        await self.invoke("match_queue", ctx)
        self.assertEqual(ctx.send.await_args.args[0], f"{match_queue_module.ERROR_EMOJI} You are already in the match-making queue.")
        rows = ctx.send.await_args.kwargs["components"]
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(selection.attempt_id in component.custom_id for row in rows for component in row.components))
        self.assertEqual([player.user_id for player in self.queues[3].players], ["111"])
        self.assertEqual(self.queues[3].district_selections["111"], selection)

    async def test_join_with_four_waiting_keeps_everyone_in_place_and_keeps_picker(self):
        for uid, elo in (("222", 1210), ("333", 1420), ("444", 1630)):
            self.players[uid].elo = elo
            self.seed(uid)
        ctx = self.context()
        await self.invoke("match_queue", ctx)
        self.assertFalse(self.matches)
        self.assertIn("You are in the match-making queue", ctx.send.await_args.args[0])
        self.assertEqual(len(ctx.send.await_args.kwargs["components"]), 4)
        self.assertEqual([player.user_id for player in self.queues[3].players], ["222", "333", "444", "111"])
        self.assertIn("111", self.queues[3].district_selections)

    async def test_failed_join_does_not_publish_picker_or_success(self):
        self.fail_queue = True
        ctx = self.context()
        with self.assertRaises(OperationFailure):
            await self.invoke("match_queue", ctx)
        ctx.send.assert_not_awaited()
        self.assertFalse(self.queues[3].players)
        self.assertFalse(self.queues[3].district_selections)

    async def test_cancel_display_failure_does_not_restore_committed_dequeue(self):
        selection = self.seed()
        ctx, messages = self.http_context(selection)

        async def fail_picker_edit(*args, **kwargs):
            # The click's own deferred update is the picker edit.
            raise ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable"))

        self.bot.http.edit_interaction_message.side_effect = fail_picker_edit
        with self.assertLogs(level="ERROR"):
            await self.invoke("queued_district_action", ctx)
        self.assertFalse(self.queues[3].players)
        self.assertFalse(self.queues[3].district_selections)
        self.bot.http.edit_message.assert_not_awaited()
        self.assertTrue(messages[701]["components"])
        self.assertIn("removed from the match-making queue", messages[702]["content"])
        self.assertIn("display could not be updated", messages[702]["content"])

    async def test_failed_match_confirmation_never_claims_confirmation(self):
        selection = self.seed(districts=DISTRICTS)
        self.seed("222")
        match = await self.pair()
        self.fail_match = True
        ctx = self.action(selection)
        with self.assertLogs(level="ERROR"):
            await self.invoke("queued_district_action", ctx)
        self.assertFalse(self.matches[match.token].participants[0].confirmed)
        self.assertIn("could not be saved", self.replied())
        self.confirm_thread.assert_not_awaited()

    async def test_thread_publication_failure_keeps_confirmation_and_reports_retry(self):
        selection = self.seed(districts=DISTRICTS)
        self.seed("222", districts=DISTRICTS, confirmed=True)
        match = await self.pair()
        self.confirm_thread.side_effect = ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable"))
        ctx = self.action(selection)
        with self.assertLogs(level="ERROR"):
            await self.invoke("queued_district_action", ctx)
        self.assertTrue(self.matches[match.token].participants[0].confirmed)
        self.assertTrue(self.matches[match.token].participants[0].queue_districts_locked)
        self.assertIn("thread publication is incomplete and will be retried", self.shown(ctx))

    async def test_missing_channel_reports_incomplete_publication_after_confirmation(self):
        selection = self.seed(districts=DISTRICTS)
        self.seed("222", districts=DISTRICTS, confirmed=True)
        match = await self.pair()
        self.confirm_thread.side_effect = lifecycle_module.MatchChannelUnavailable("unavailable")
        ctx = self.action(selection)
        with self.assertLogs(level="ERROR"):
            await self.invoke("queued_district_action", ctx)
        self.assertTrue(self.matches[match.token].participants[0].confirmed)
        self.assertIn("thread publication is incomplete and will be retried", self.shown(ctx))

    async def test_lingering_queue_after_match_insert_routes_controls_to_match(self):
        selection = self.seed(districts=DISTRICTS)
        self.seed("222")
        self.fail_queue = True
        with self.assertRaises(OperationFailure):
            await self.pair()
        self.fail_queue = False
        match = next(iter(self.matches.values()))
        ctx = self.action(selection)
        await self.invoke("queued_district_action", ctx)
        self.assertTrue(self.matches[match.token].participants[0].confirmed)
        self.assertFalse(self.queues[3].district_selections["111"].confirmed)
        self.assertIn("waiting for your opponent", self.shown(ctx))

    async def test_queued_cancel_clears_duplicate_copies_of_the_exact_attempt(self):
        selection = self.seed()
        self.queues[2] = self.snapshot(self.queues[3])
        self.queues[2].tier = 2
        ctx = self.action(selection, "cancel")
        await self.invoke("queued_district_action", ctx)
        self.assertTrue(all(not queue.players and not queue.district_selections for queue in self.queues.values()))
        self.assertIn("removed", self.shown(ctx))

    async def test_match_cancellation_preserves_weekly_cooldown(self):
        selection = self.seed()
        self.seed("222")
        match = await self.pair()
        self.players["111"].last_cancel = datetime.now().timestamp()
        ctx = self.action(selection, "cancel")
        await self.invoke("queued_district_action", ctx)
        self.assertIn("once every week", self.replied())
        self.assertIn(match.token, self.matches)
        self.bot.wait_for_component.assert_not_called()

    async def test_declining_match_cancellation_keeps_match_and_has_no_penalty(self):
        selection = self.seed()
        self.seed("222")
        match = await self.pair()
        ctx = self.action(selection, "cancel")
        response = self.context(custom_id=PROMPT_CANCEL)
        self.bot.wait_for_component = AsyncMock(return_value=SimpleNamespace(ctx=response))
        await self.invoke("queued_district_action", ctx)
        self.assertIn(match.token, self.matches)
        self.assertIsNone(self.players["111"].last_cancel)
        self.assertFalse(self.players["222"].priority)
        self.assertIn("Cancelled. Nothing changed.", self.shown(response))

    async def test_cancel_prompt_cannot_delete_match_confirmed_while_waiting(self):
        selection = self.seed(districts=DISTRICTS)
        self.seed("222", districts=DISTRICTS, confirmed=True)
        match = await self.pair()
        cancel_ctx = self.action(selection, "cancel")
        response = self.context(custom_id=PROMPT_CONFIRM)

        async def confirm_during_prompt(**kwargs):
            await self.invoke("queued_district_action", self.action(selection))
            return SimpleNamespace(ctx=response)

        self.bot.wait_for_component = AsyncMock(side_effect=confirm_during_prompt)
        with patch_sites(('elo_bot.extensions.match.lifecycle.delete_unreserved_match', 'elo_bot.features.matches.lifecycle.delete_unreserved_match'), new=AsyncMock(return_value=False)) as delete:
            await self.invoke("queued_district_action", cancel_ctx)
        self.assertEqual(self.matches[match.token].thread, "9001")
        self.assertIn("changed", self.shown(response))
        self.assertIsNone(self.players["111"].last_cancel)
        self.assertFalse(self.players["222"].priority)
        delete.assert_awaited_once()

    async def test_old_match_picker_cannot_change_locked_queue_districts(self):
        self.seed(districts=DISTRICTS, confirmed=True)
        self.seed("222")
        match = await self.pair()
        ctx = self.context(custom_id=f"district_select|{match.token}|0", values=["Skeleton Park"])
        await self.invoke("district_select", ctx)
        self.assertIn("already locked", self.replied())
        ctx.edit_origin.assert_not_awaited()
        self.assertEqual(match.participants[0].districts, DISTRICTS)

    async def test_existing_post_match_confirm_remains_usable_after_optional_picker_is_ignored(self):
        self.seed(districts=DISTRICTS)
        self.seed("222")
        match = await self.pair()
        ctx = self.context(custom_id=f"match_confirm|{match.token}")
        await self.invoke("match_confirm_button", ctx)
        self.assertTrue(match.participants[0].confirmed)
        self.assertIn("waiting for your opponent", self.shown(ctx))
        ctx.send.assert_not_awaited()
        self.bot.fetch_guild.assert_awaited_once_with(match_results_module.MAIN_GUILD)
        opponent = next(field for field in ctx.message.embeds[0].fields if field.name == "**Opponent**")
        self.assertEqual(opponent.value, "**[Player 222](<https://discordapp.com/users/222>)**")

    async def test_reveal_opponent_in_dm_names_the_opponent_from_the_main_server(self):
        self.seed()
        self.seed("222")
        match = await self.pair()
        ctx = self.context(custom_id=f"reveal_opponent|{match.token}")
        await self.invoke("reveal_opponent_button", ctx)
        self.bot.fetch_guild.assert_awaited_once_with(match_results_module.MAIN_GUILD)
        opponent = next(field for field in ctx.message.embeds[0].fields if field.name == "**Opponent**")
        self.assertEqual(opponent.value, "**[Player 222](<https://discordapp.com/users/222>)**")
        self.assertIn("opponent is now revealed", self.shown(ctx))
        ctx.send.assert_not_awaited()

    async def test_unconfirmed_match_with_incomplete_choices_rejects_queue_confirm(self):
        selection = self.seed(districts=[DISTRICTS[0], None, None])
        self.seed("222")
        match = await self.pair()
        ctx = self.action(selection)
        await self.invoke("queued_district_action", ctx)
        self.assertIn("all three", self.replied())
        self.assertFalse(match.participants[0].confirmed)

    async def test_normal_automatic_queueing_does_not_create_optional_selection(self):
        outcome = await match_queue_module.queue_player(self.bot, self.context().author)
        self.assertEqual(outcome.status, match_queue_module.QueueOutcomeStatus.QUEUED)
        self.assertIsNone(outcome.selection)
        self.assertEqual(self.queues[3].district_selections, {})

    async def test_stale_cancel_prompt_does_not_cancel_a_newer_match(self):
        selection = self.seed()
        self.seed("222")
        original = await self.pair()
        ctx = self.action(selection, "cancel")
        response = self.context(custom_id=PROMPT_CONFIRM)

        async def remove_before_prompt_returns(**kwargs):
            self.matches.pop(original.token)
            newer = original.model_copy(deep=True)
            newer.token = "NEWER"
            newer.id = PydanticObjectId()
            self.matches[newer.token] = newer
            return SimpleNamespace(ctx=response)

        self.bot.wait_for_component = AsyncMock(side_effect=remove_before_prompt_returns)
        with patch_sites(('elo_bot.extensions.match.lifecycle.delete_unreserved_match', 'elo_bot.features.matches.lifecycle.delete_unreserved_match'), new=AsyncMock()) as delete:
            await self.invoke("queued_district_action", ctx)
        delete.assert_not_awaited()
        self.assertIn("NEWER", self.matches)
        self.assertIn("changed", self.shown(response))
        self.assertIsNone(self.players["111"].last_cancel)
        self.assertFalse(self.players["222"].priority)

    async def test_interrupted_tier_move_retry_preserves_later_confirmed_destination(self):
        selection = self.seed(districts=DISTRICTS)
        self.fail_queue_tier = 3
        with self.assertRaises(OperationFailure):
            await self.promote(3_000_010_800.0)
        self.fail_queue_tier = None
        await self.invoke("queued_district_action", self.action(selection))
        self.assertTrue(self.queues[2].district_selections["111"].confirmed)
        await self.promote(3_000_010_801.0)
        self.assertTrue(self.queues[2].district_selections["111"].confirmed)
        self.assertEqual(self.queues[2].district_selections["111"].attempt_id, selection.attempt_id)
        self.assertFalse(self.queues[3].district_selections)

    async def test_cancellation_after_queue_removal_failure_clears_both_exact_memberships(self):
        selection = self.seed()
        self.seed("222")
        self.fail_queue = True
        with self.assertRaises(OperationFailure):
            await self.pair()
        self.fail_queue = False
        match = next(iter(self.matches.values()))
        ctx = self.action(selection, "cancel")
        response = self.context(custom_id=PROMPT_CONFIRM)
        self.bot.wait_for_component = AsyncMock(return_value=SimpleNamespace(ctx=response))

        async def delete(captured, **kwargs):
            self.matches.pop(captured.token)
            return True

        with patch_sites(('elo_bot.extensions.match.lifecycle.delete_unreserved_match', 'elo_bot.features.matches.lifecycle.delete_unreserved_match'), new=AsyncMock(side_effect=delete)), \
                patch.object(Player, "set", new=AsyncMock()):
            await self.invoke("queued_district_action", ctx)
        self.assertNotIn(match.token, self.matches)
        self.assertFalse(self.queues[3].players)
        self.assertFalse(self.queues[3].district_selections)
        self.assertIn("successfully cancelled", self.shown(response))

    async def test_failed_cancellation_bookkeeping_has_no_success_notification(self):
        selection = self.seed()
        self.seed("222")
        match = await self.pair()
        for user in self.users.values():
            user.send.reset_mock()
        response = self.context(custom_id=PROMPT_CONFIRM)
        self.bot.wait_for_component = AsyncMock(return_value=SimpleNamespace(ctx=response))
        ctx = self.action(selection, "cancel")

        async def delete(captured, **kwargs):
            self.matches.pop(captured.token)
            return True

        with patch_sites(('elo_bot.extensions.match.lifecycle.delete_unreserved_match', 'elo_bot.features.matches.lifecycle.delete_unreserved_match'), new=AsyncMock(side_effect=delete)), \
                patch.object(Player, "set", new=AsyncMock(side_effect=OperationFailure("priority save failed"))):
            with self.assertLogs(level="ERROR"):
                await self.invoke("queued_district_action", ctx)
        self.assertNotIn(match.token, self.matches)
        self.users["111"].send.assert_not_awaited()
        self.users["222"].send.assert_not_awaited()
        self.assertIn("match was removed", self.shown(response))
        self.assertIn("opponent priority failed", self.shown(response))
        self.assertNotIn("successfully", self.shown(response))

    async def test_two_players_queue_edits_serialize_without_overwriting_choices(self):
        first = self.seed(districts=DISTRICTS)
        second = self.seed("222")
        self.pause_queue = True

        async def confirm_first():
            await self.invoke("queued_district_action", self.action(first))

        async def select_second():
            await self.invoke("queued_district_action", self.action(second, "district", user_id="222",
                                                                     index=0, values=["Skeleton Park"]))

        with anyio.fail_after(3):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(confirm_first)
                await self.write_started.wait()
                tasks.start_soon(select_second)
                await anyio.wait_all_tasks_blocked()
                self.release_write.set()
        self.assertTrue(self.queues[3].district_selections["111"].confirmed)
        self.assertEqual(self.queues[3].district_selections["222"].districts, ["Skeleton Park", None, None])

    async def test_automatic_expiry_retires_lingering_queue_attempt_before_deleting_match(self):
        selection = self.seed()
        self.seed("222")
        self.fail_queue = True
        with self.assertRaises(OperationFailure):
            await self.pair()
        self.fail_queue = False
        match = next(iter(self.matches.values()))

        async def delete(captured, **kwargs):
            self.assertFalse(self.queues[3].players)
            self.assertFalse(self.queues[3].district_selections)
            self.matches.pop(captured.token)
            return True

        with patch_sites(('elo_bot.extensions.match.lifecycle.delete_unreserved_match', 'elo_bot.features.matches.lifecycle.delete_unreserved_match'), new=AsyncMock(side_effect=delete)):
            await match_lifecycle_module.cancel_match(self.bot, match.token)
        ctx = self.action(selection)
        await self.invoke("queued_district_action", ctx)
        self.assertIn("no longer active", self.shown(ctx))
        self.assertFalse(self.matches)

