"""End-to-end coverage for /base view district and sort selects.

Ways this flow can fail (written before the cog change):
1. The initial list has no district or sort select rows.
2. Select custom IDs reuse leaderboard IDs (`district_type_select` /
   `base_quality_select`), so the wrong handler runs.
3. Left/right navigation or a page jump drops the select rows.
4. A district change loses the quality or builder encoded in pagination IDs.
5. A district change does not reset to page 1.
6. Paging defenses changes the base or hides performance.
7. Choosing a district with no matches overwrites the current list.
8. Another user can operate the selects.
9. Any -> named district -> Any loses the all-district filter.
10. After a district change, later pagination still uses the old district.
11. Discord cannot JSON-serialize the send/edit payload (select labels must be
    plain strings, not SlashCommandChoice LocalisedField names).
12. District/sort selects defer an ephemeral reply then edit ctx.message, which
    does not update the ephemeral list the way pagination's edit_origin does.
13. A custom_id or select option exceeds Discord's 100-character limit.
"""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from interactions.models.discord.message import process_message_payload
from pymongo.errors import PyMongoError

from elo_bot.extensions.base import BaseCommands
from elo_bot.config.emojis import BASE_QUALITY_EMOJIS, STAR_EMOJI
from elo_bot.config.game import BASE_TIERS, DISTRICT_CHOICES
from elo_bot.features.bases.layouts import ratings
from elo_bot.features.bases.layouts.queries import _one_listed_base
from tests._contexts import track_acknowledgement
from tests._patch_sites import patch_sites

OWNER_ID = 111
OTHER_USER_ID = 999
BOT_ID = 42
LEADERBOARD_SELECT_IDS = {"district_type_select", "base_quality_select"}
SORT_LABELS = [
    "Best Performance First", "Worst Performance First", "Most Entries First", "Fewest Entries First",
    "Recently Attacked First", "Newest First", "Oldest First",
    "Highest Elo First", "Lowest Elo First",
]


class _Field:
    def __init__(self, name: str):
        self.name = name

    def __eq__(self, other):
        return (self.name, "==", other)

    def __ne__(self, other):
        return (self.name, "!=", other)


class _Ranking:
    """The fields MongoDB computes for a computed sort (tests/integration covers the real pipeline)."""

    def __init__(self, bases, events):
        self._bases = bases
        self._events = events

    async def to_list(self):
        self._events.append("rank")
        return [SimpleNamespace(
            id=base.id,
            entries=len(base.records),
            seed=base.elo_seed.rating if base.elo_seed else None,
            stars=sum(r[1] for r in base.records) / len(base.records) if base.records else None,
            destruction=sum(r[2] for r in base.records) / len(base.records) if base.records else None,
            latest_attack=max((r[3] for r in base.records if len(r) > 3), default=None),
        ) for base in self._bases]


class _ListQuery:
    events: list = []

    def __init__(self, bases, filters, skip=0, limit=None, newest_first=False):
        self._bases = bases
        self._filters = list(filters)
        self._skip = skip
        self._limit = limit
        self._newest_first = newest_first

    def find(self, *predicates):
        return _ListQuery(self._bases, self._filters + list(predicates), self._skip, self._limit, self._newest_first)

    def clone(self):
        return self.find()

    def sort(self, field):
        self.sorted_by = field
        return _ListQuery(self._bases, self._filters, self._skip, self._limit, field == "-_id")

    def aggregate(self, _pipeline, projection_model):
        return _Ranking(self._matching(), self.events)

    def skip(self, n):
        return _ListQuery(self._bases, self._filters, n, self._limit, self._newest_first)

    def limit(self, n):
        return _ListQuery(self._bases, self._filters, self._skip, n, self._newest_first)

    def _matching(self):
        results = list(self._bases)
        for predicate in self._filters:
            if isinstance(predicate, dict):
                if "_id" in predicate:
                    results = [base for base in results if str(base.id) == str(predicate["_id"])]
                if "link" in predicate:
                    link_cond = predicate["link"]
                    if isinstance(link_cond, dict) and "$nin" in link_cond:
                        excluded = set(link_cond["$nin"])
                        results = [base for base in results if base.link not in excluded]
                    else:
                        results = [base for base in results if base.link == link_cond]
                if "previous_links" in predicate:
                    prev_cond = predicate["previous_links"]
                    if isinstance(prev_cond, dict) and "$nin" in prev_cond:
                        excluded = set(prev_cond["$nin"])
                        results = [base for base in results
                                   if excluded.isdisjoint(getattr(base, "previous_links", ()))]
                continue
            field, op, value = predicate
            if op == "==":
                results = [base for base in results if getattr(base, field) == value]
            elif op == "!=":
                results = [base for base in results if getattr(base, field) != value]
        results.sort(key=lambda base: base.id, reverse=self._newest_first)
        return results

    async def first_or_none(self):
        return next(iter(self._matching()), None)

    async def count(self):
        return len(self._matching())

    async def to_list(self):
        matching = self._matching()
        end = None if self._limit is None else self._skip + self._limit
        return matching[self._skip:end]


def _base(base_id, district, quality, builder_id):
    base = SimpleNamespace(
        id=base_id,
        elo_seed=None,
        district=district,
        quality=quality,
        builder_id=builder_id,
        link=f"https://link.clashofclans.com/{base_id}",
        previous_links=[],
        image_url=f"https://example.com/{base_id}.png",
        records=[("999", 2, 80.0, 1700000000.0)],
        expiration_date=2000000000.0,
        tier_history=[],
        declined_target=None,
        declined_by=None,
        declined_at=None,
        update_calls=[],
    )

    async def update_one(query_filter, update):
        base.update_calls.append((query_filter, update))
        if query_filter.get("_id") != base.id or query_filter.get("link") != base.link:
            return SimpleNamespace(matched_count=0)
        if "quality" in query_filter and query_filter["quality"] != base.quality:
            return SimpleNamespace(matched_count=0)
        for key, cond in query_filter.items():
            if key.startswith("tier_history.") and cond == {"$exists": False}:
                rev = int(key.split(".", 1)[1])
                if len(base.tier_history) > rev:
                    return SimpleNamespace(matched_count=0)
        for field, value in update.get("$set", {}).items():
            setattr(base, field, value)
        if "$push" in update and "tier_history" in update["$push"]:
            base.tier_history.append(update["$push"]["tier_history"])
        for field in update.get("$unset", {}):
            setattr(base, field, None)
        return SimpleNamespace(matched_count=1)

    collection = SimpleNamespace(update_one=AsyncMock(side_effect=update_one))
    base.get_pymongo_collection = lambda: collection
    return base


def _sorting_bases():
    """Six Barbarian Camp bases, added in id order; records are (attacker, stars, destruction[, time])."""
    records = {
        1: [],
        2: [("u", 1, 50, 100)],
        3: [("u", 2, 80, 50), ("u", 1, 80, 300)],
        4: [("u", 1, 70)],
        5: [("u", 2, 60, 200), ("u", 1, 60, 250)],
        6: [("u", 3, 100, 150)] * 3,
    }
    bases = [_base(base_id, "Barbarian Camp", "Excellent", "111") for base_id in records]
    for base in bases:
        base.records = records[base.id]
    return bases


EXPECTED_ORDERS = {
    # 1.00⭐ 50%, 1.00⭐ 70%, 1.50⭐ 60%, 1.50⭐ 80%, 3.00⭐ 100%, then the base without entries.
    "best": [2, 4, 5, 3, 6, 1],
    "worst": [6, 3, 5, 4, 2, 1],
    # Equal entries keep the order the bases were added in.
    "most": [6, 3, 5, 2, 4, 1],
    "fewest": [1, 2, 4, 3, 5, 6],
    # Latest attack 300, 250, 150, 100; then an attack without a time; then a base never attacked.
    "recent": [3, 5, 6, 2, 4, 1],
    "newest": [6, 5, 4, 3, 2, 1],
    "oldest": [1, 2, 3, 4, 5, 6],
}


def _install_store(mock_base_layout, bases):
    mock_base_layout.id = _Field("id")
    mock_base_layout.quality = _Field("quality")
    mock_base_layout.district = _Field("district")
    mock_base_layout.builder_id = _Field("builder_id")
    mock_base_layout.find.side_effect = lambda *predicates: _ListQuery(bases, predicates)
    mock_base_layout.get = AsyncMock(side_effect=lambda base_id: next(base for base in bases if base.id == base_id))


def _component_rows(components):
    if isinstance(components, ipy.ActionRow):
        return [components]
    return list(components or [])


def _snapshot_message(message):
    rows = _component_rows(message.components)
    serialized_rows = []
    for row in rows:
        if isinstance(row, ipy.ContainerComponent):
            serialized_rows.append(row.to_dict())
            continue
        items = []
        for component in row.components:
            item = {
                "type": type(component).__name__,
                "custom_id": getattr(component, "custom_id", None),
            }
            if getattr(component, "options", None) is not None:
                item["options"] = [option.value for option in component.options]
                item["placeholder"] = getattr(component, "placeholder", None)
            else:
                item["label"] = getattr(component, "label", None)
                item["disabled"] = getattr(component, "disabled", None)
            items.append(item)
        serialized_rows.append(items)
    embed = message.embeds[0] if message.embeds else None
    return {
        "title": None if embed is None else embed.title,
        "fields": [] if embed is None else [field.name for field in embed.fields],
        "rows": serialized_rows,
    }


def _iter_payload_controls(components):
    for item in components or []:
        if "components" in item:
            yield from _iter_payload_controls(item["components"])
        else:
            yield item


def _discord_json_payload(kwargs):
    payload = json.loads(json.dumps(process_message_payload(
        embeds=kwargs.get("embeds", kwargs.get("embed")),
        components=kwargs.get("components"),
        allowed_mentions=kwargs.get("allowed_mentions"),
    )))
    for component in _iter_payload_controls(payload.get("components")):
        custom_id = component.get("custom_id")
        if custom_id is not None and len(custom_id) > 100:
            raise AssertionError(f"custom_id exceeds 100 chars: {custom_id!r}")
        for option in component.get("options") or []:
            if not isinstance(option.get("label"), str) or not isinstance(option.get("value"), str):
                raise AssertionError(f"select option is not a string: {option!r}")
            if len(option["label"]) > 100 or len(option["value"]) > 100:
                raise AssertionError(f"select option exceeds 100 chars: {option!r}")
    return payload


def _option_labels(payload):
    labels = []
    for row in payload.get("components") or []:
        for component in row.get("components") or []:
            for option in component.get("options") or []:
                labels.append(option["label"])
    return labels


class TestBaseListSelectFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = MagicMock(spec=ipy.Client)
        self.bot.ext = {}
        self.bot.user = MagicMock(id=BOT_ID)
        self.bot.owner = SimpleNamespace(id=9999)
        self.cog = BaseCommands(self.bot)
        self.cog._base_ratings.load = AsyncMock(return_value=SimpleNamespace(ratings={}))
        self.matches = self.enterContext(patch("elo_bot.features.bases.layouts.queries.Match"))
        self.matches.find.return_value.to_list = AsyncMock(return_value=[])
        self.bases = [
            _base(1, "Barbarian Camp", "Excellent", "111"),
            _base(2, "Barbarian Camp", "Excellent", "111"),
            _base(3, "Wizard Valley", "Excellent", "111"),
            _base(4, "Barbarian Camp", "Good", "111"),
            _base(5, "Wizard Valley", "Excellent", "222"),
            _base(6, "Skeleton Park", "Private", "111"),
        ]
        self.message = SimpleNamespace(
            embeds=[],
            components=None,
            interaction=SimpleNamespace(user=OWNER_ID),
        )
        self.publications = []
        self.followups = []
        self.builder = MagicMock(spec=ipy.User, id=OWNER_ID, mention=f"<@{OWNER_ID}>")

    @patch_sites(('elo_bot.features.bases.layouts.queries.BaseLayout',))
    async def test_view_reads_catalog_once_until_rating_inputs_change(self, layouts):
        _install_store(layouts, self.bases)
        self.cog._base_ratings = ratings.BaseRatings()
        token = {"_data": "first"}
        changes = AsyncMock(side_effect=[(token, True), (token, False), (token, False),
                                         ({"_data": "next"}, True)])
        with patch.object(ratings, "_rating_changes", changes, create=True), \
                patch.object(ratings, "_inputs", return_value=([], [])) as reads:
            await self.cog.base_view.callback.func(self.cog, self._slash_ctx())
            self.assertEqual(self._shown_base_id(), 1)
            right = self._component_ctx(custom_id=self._row(3).components[2].custom_id)
            await self.cog.base_right_button.callback.func(self.cog, right)
            self.assertEqual(self._shown_base_id(), 2)
            select = self._component_ctx(custom_id="base_list_quality_select", values=["Good"])
            await self.cog.base_list_quality_select.callback.func(self.cog, select)
            self.assertEqual(self._shown_base_id(), 4)
            self.assertEqual(reads.await_count, 1)

            await self.cog.base_view.callback.func(self.cog, self._slash_ctx())
            self.assertEqual(reads.await_count, 2)

    @patch_sites(('elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout'))
    async def test_old_arrow_clamps_after_filtered_bases_are_removed(self, layouts):
        bases = self.bases[:2]
        _install_store(layouts, bases)
        await self.cog.base_view.callback.func(
            self.cog, self._slash_ctx(), district="Barbarian Camp", builder=self.builder, sort="best",
        )
        right_id = self._row(3).components[2].custom_id

        bases.pop()
        await self.cog.base_right_button.callback.func(self.cog, self._component_ctx(custom_id=right_id))

        self._assert_selects(district="Barbarian Camp", quality="Any",
                             builder_id="111", page=1, total=1, sort="best")
        self.assertEqual(self._card().components[-2].items[0].media.url, bases[0].image_url)

        bases.clear()
        await self.cog.base_right_button.callback.func(self.cog, self._component_ctx(custom_id=right_id))
        self.assertEqual(self._card().components[0].content, "No matching bases remain.")
        self.assertEqual(len(self.message.components), 1)

    def _publish(self, kwargs):
        payload = _discord_json_payload(kwargs)
        embed = kwargs.get("embed")
        embeds = kwargs.get("embeds")
        if embed is not None:
            self.message.embeds = [embed]
        elif embeds is not None:
            self.message.embeds = list(embeds)
        if "components" in kwargs:
            self.message.components = [ipy.BaseComponent.from_dict_factory(item) for item in payload["components"]]
        snapshot = _snapshot_message(self.message)
        snapshot["option_labels"] = _option_labels(payload)
        self.publications.append(snapshot)

    async def _send(self, content=None, **kwargs):
        if "embed" in kwargs or "components" in kwargs:
            self._publish(kwargs)
            return
        self.followups.append(content)

    async def _edit(self, _target, **kwargs):
        self._publish(kwargs)

    async def _edit_origin(self, **kwargs):
        self._publish(kwargs)

    def _slash_ctx(self):
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.guild.fetch_member = AsyncMock(
            side_effect=lambda user_id: SimpleNamespace(id=user_id, display_name=f"Member {user_id}"),
        )
        ctx.author.id = OWNER_ID
        ctx.author.has_any_role.return_value = True
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock(side_effect=self._send)
        return ctx

    def _component_ctx(self, *, custom_id, values=None, author_id=OWNER_ID):
        ctx = MagicMock(spec=ipy.ComponentContext)
        ctx.guild.fetch_member = AsyncMock(
            side_effect=lambda user_id: SimpleNamespace(id=user_id, display_name=f"Member {user_id}"),
        )
        ctx.author.id = author_id
        ctx.author.has_any_role = MagicMock(return_value=True)
        ctx.message = self.message
        ctx.custom_id = custom_id
        ctx.values = values or []
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock(side_effect=self._send)
        ctx.edit = AsyncMock(side_effect=self._edit)
        ctx.edit_origin = AsyncMock(side_effect=self._edit_origin)
        ctx.send_modal = AsyncMock()
        ctx.client, ctx.token = MagicMock(), "token"
        ctx.client.http.post_followup = AsyncMock(
            side_effect=lambda payload, *_args: self.followups.append(payload["content"]))
        return track_acknowledgement(ctx)

    def _modal_ctx(self, custom_id):
        ctx = MagicMock(spec=ipy.ModalContext)
        ctx.guild.fetch_member = AsyncMock(
            side_effect=lambda user_id: SimpleNamespace(id=user_id, display_name=f"Member {user_id}"),
        )
        ctx.author.id = OWNER_ID
        ctx.author.has_any_role = MagicMock(return_value=True)
        ctx.message = self.message
        ctx.custom_id = custom_id
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock(side_effect=self._send)
        ctx.edit = AsyncMock(side_effect=self._edit)
        return track_acknowledgement(ctx)

    @patch_sites(('elo_bot.features.bases.layouts.queries.BaseLayout',))
    async def test_four_digit_provisional_elo_before_and_after_first_defense(self, mock_base_layout):
        empty, defended = _sorting_bases()[:2]
        empty.elo_seed = SimpleNamespace(rating=961)
        self.cog._base_ratings.load.return_value = SimpleNamespace(
            ratings={defended.id: SimpleNamespace(elo=1204, provisional=True)}, stale=False,
        )
        for base, expected in [(empty, "1044"), (defended, "1204")]:
            with self.subTest(base=base.id):
                _install_store(mock_base_layout, [base])
                await self.cog.base_view.callback.func(self.cog, self._slash_ctx())
                self.assertIn(f"Elo: `{expected}` (provisional)", self._card_section("**Performance**"))

    async def test_review_defenses_opens_combined_card_at_catalog_position(self):
        base = self.bases[1]
        ctx = self._component_ctx(custom_id="review")
        with patch("elo_bot.extensions.base.review.visible_bases"), \
                patch("elo_bot.extensions.base.review.locate_base", return_value=(base, 1, 2)):
            await self.cog._review_defenses(ctx, SimpleNamespace(layout=base))

        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])
        self.assertEqual(self._shown_base_id(), base.id)
        self._assert_selects(district=base.district, quality=base.quality, builder_id="Any", page=2, total=2)

    def _row(self, index):
        rows = [row for row in _component_rows(self.message.components) if isinstance(row, ipy.ActionRow)
                and not row.components[0].custom_id.startswith("base_defense|")]
        self.assertIsInstance(self.message.components, list)
        self.assertEqual(len(rows), 4)
        return rows[index]

    def _shown_base_id(self):
        return int(self._card().components[0].content.split("clashofclans.com/")[1].split(")")[0])

    def _card(self):
        card = self.message.components[0]
        self.assertIsInstance(card, ipy.ContainerComponent)
        return card

    def _card_section(self, prefix: str) -> str:
        for item in self._card().components:
            if isinstance(item, ipy.TextDisplayComponent) and item.content.startswith(prefix):
                return item.content
        raise AssertionError(f"missing card section starting with {prefix!r}")

    def _card_row(self, prefix: str) -> ipy.ActionRow | None:
        for item in self._card().components:
            if isinstance(item, ipy.ActionRow) and item.components:
                cid = getattr(item.components[0], "custom_id", "") or ""
                if cid.startswith(prefix):
                    return item
        return None

    def _assert_selects(self, *, district, quality, builder_id, page, total, sort="oldest"):
        district_select = self._row(0).components[0]
        quality_select = self._row(1).components[0]
        sort_select = self._row(2).components[0]
        left, page_button, right = self._row(3).components
        self.assertEqual(district_select.custom_id, "base_list_district_select")
        self.assertEqual(quality_select.custom_id, "base_list_quality_select")
        self.assertEqual(sort_select.custom_id, "base_list_sort_select")
        self.assertNotIn(district_select.custom_id, LEADERBOARD_SELECT_IDS)
        self.assertNotIn(quality_select.custom_id, LEADERBOARD_SELECT_IDS)
        self.assertNotIn(sort_select.custom_id, LEADERBOARD_SELECT_IDS)
        self.assertEqual(
            [option.value for option in district_select.options],
            ["Any", *(choice.value for choice in DISTRICT_CHOICES)],
        )
        self.assertEqual(
            [option.value for option in quality_select.options],
            ["Any", *BASE_TIERS],
        )
        self.assertEqual(
            self.publications[-1]["option_labels"],
            ["All Districts", *(choice.value for choice in DISTRICT_CHOICES),
             "All Qualities", *BASE_TIERS, *SORT_LABELS],
        )
        # Each select shows the current choice, and only the default sort has a description.
        for select, current in ((district_select, district), (quality_select, quality), (sort_select, sort)):
            self.assertEqual([option.value for option in select.options if option.default], [current])
        self.assertEqual(
            [(option.value, option.description) for option in sort_select.options if option.description],
            [("oldest", "Default")],
        )
        self.assertEqual(
            left.custom_id,
            f"base_left|{district}|{page - 1}|Performance|{quality}|{builder_id}|{sort}",
        )
        self.assertEqual(
            page_button.custom_id,
            f"base_page|{district}|Performance|{quality}|{builder_id}|{sort}",
        )
        self.assertEqual(
            right.custom_id,
            f"base_right|{district}|{page - 1}|Performance|{quality}|{builder_id}|{sort}",
        )
        self.assertEqual(page_button.label, f"{page}/{total}")
        self.assertEqual(left.disabled, page == 1)
        self.assertEqual(right.disabled, page == total)
        self.assertTrue(self._card_section("**Performance**\n").startswith("**Performance**\n"))
        self.assertTrue(self._card_section("**Defenses**\n").startswith("**Defenses**\n"))
        published_ids = {
            item["custom_id"]
            for row in self.publications[-1]["rows"]
            if isinstance(row, list)
            for item in row
        }
        self.assertTrue(published_ids.isdisjoint(LEADERBOARD_SELECT_IDS))

    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_list_district_select_keeps_filters_and_pagination(self, mock_base_layout):
        # Given: public Excellent bases for builder 111 across two districts, plus
        # quality, builder, and private rows that must never appear.
        _install_store(mock_base_layout, self.bases)
        ctx = self._slash_ctx()

        # When: the owner lists Excellent bases and then switches district, page,
        # and back to Any before a stranger and an empty district act.
        await self.cog.base_view.callback.func(self.cog,
            ctx,
            district="Any",
            quality="Excellent",
            builder=self.builder,
            hidden=True,
        )
        self._assert_selects(
            district="Any", quality="Excellent", builder_id="111", page=1, total=3,
        )
        self.assertEqual(self._card().components[0].content.splitlines()[0], "## Barbarian Camp Base")

        district_ctx = self._component_ctx(
            custom_id=self._row(0).components[0].custom_id,
            values=["Barbarian Camp"],
        )
        await self.cog.base_list_district_select.callback.func(self.cog, district_ctx)
        self._assert_selects(
            district="Barbarian Camp", quality="Excellent", builder_id="111", page=1, total=2,
        )
        district_ctx.defer.assert_awaited_once_with(edit_origin=True)
        district_ctx.edit.assert_not_awaited()
        district_ctx.edit_origin.assert_awaited()

        right_ctx = self._component_ctx(custom_id=self._row(3).components[2].custom_id)
        await self.cog.base_right_button.callback.func(self.cog, right_ctx)
        self._assert_selects(
            district="Barbarian Camp", quality="Excellent", builder_id="111", page=2, total=2,
        )

        converted = _discord_json_payload(right_ctx.edit_origin.await_args.kwargs)
        self.assertFalse(converted.get("embeds"))
        self.assertTrue(converted["flags"] & ipy.MessageFlags.IS_COMPONENTS_V2)

        any_ctx = self._component_ctx(
            custom_id=self._row(0).components[0].custom_id,
            values=["Any"],
        )
        await self.cog.base_list_district_select.callback.func(self.cog, any_ctx)
        any_ctx.defer.assert_awaited_once_with(edit_origin=True)
        any_ctx.edit.assert_not_awaited()
        any_ctx.edit_origin.assert_awaited()
        self._assert_selects(
            district="Any", quality="Excellent", builder_id="111", page=1, total=3,
        )
        self.assertEqual(self._card().components[0].content.splitlines()[0], "## Barbarian Camp Base")

        page_id = self._row(3).components[1].custom_id
        modal_ctx = self._modal_ctx(page_id.replace("base_page|", "base_page_modal|", 1))
        await self.cog.base_page_modal.callback.func(self.cog, modal_ctx, page="3")
        self._assert_selects(
            district="Any", quality="Excellent", builder_id="111", page=3, total=3,
        )
        self.assertEqual(self._card().components[0].content.splitlines()[0], "## Wizard Valley Base")

        before_reject = _snapshot_message(self.message)
        stranger_ctx = self._component_ctx(
            custom_id=self._row(0).components[0].custom_id,
            values=["Capital Peak"],
            author_id=OTHER_USER_ID,
        )
        await self.cog.base_list_district_select.callback.func(self.cog, stranger_ctx)
        stranger_ctx.edit_origin.assert_not_awaited()
        self.assertEqual(_snapshot_message(self.message), before_reject)

        empty_ctx = self._component_ctx(
            custom_id=self._row(0).components[0].custom_id,
            values=["Goblin Mines"],
        )
        await self.cog.base_list_district_select.callback.func(self.cog, empty_ctx)
        empty_ctx.edit_origin.assert_not_awaited()
        self.assertEqual(_snapshot_message(self.message), before_reject)
        self._assert_selects(
            district="Any", quality="Excellent", builder_id="111", page=3, total=3,
        )

        # The selects show what changed, so only refusals reply.
        self.assertEqual(len(self.followups), 2)
        self.assertEqual(len(self.publications), 5)
        for response_ctx in (district_ctx, right_ctx, any_ctx):
            response_ctx.send.assert_not_awaited()
        stranger_ctx.send.assert_awaited_once()
        # After the silent defer, ctx.send would write the error into the list; it must be a private follow-up.
        empty_ctx.send.assert_not_awaited()
        empty_ctx.client.http.post_followup.assert_awaited_once()
        self.assertTrue(stranger_ctx.send.await_args.kwargs["ephemeral"])

        self.assertFalse(self.message.embeds)
        self.assertIsNone(self._card_row("base_defense|"))
        self.assertIsNotNone(self._card_row("base_quality_edit|"))
        self.assertEqual(len(self.message.components), 5)

    @patch_sites(('elo_bot.features.bases.layouts.queries.BaseLayout',))
    async def test_quality_select_filters_preserves_other_state_and_enforces_boundaries(self, mock_base_layout):
        _install_store(mock_base_layout, self.bases)
        await self.cog.base_view.callback.func(
            self.cog, self._slash_ctx(), district="Barbarian Camp", builder=self.builder, sort="newest", hidden=True,
        )
        self._assert_selects(
            district="Barbarian Camp", quality="Any", builder_id="111", page=1, total=3, sort="newest",
        )
        self.assertEqual(self._shown_base_id(), 4)

        # Narrow to Excellent: resets to page 1, keeps district/builder/sort, and pagination stays filtered.
        excellent_ctx = self._component_ctx(custom_id="base_list_quality_select", values=["Excellent"])
        await self.cog.base_list_quality_select.callback.func(self.cog, excellent_ctx)
        self._assert_selects(
            district="Barbarian Camp", quality="Excellent", builder_id="111", page=1, total=2, sort="newest",
        )
        self.assertEqual(self._shown_base_id(), 2)
        excellent_ctx.defer.assert_awaited_once_with(edit_origin=True)
        excellent_ctx.send.assert_not_awaited()

        right_ctx = self._component_ctx(custom_id=self._row(3).components[2].custom_id)
        await self.cog.base_right_button.callback.func(self.cog, right_ctx)
        self._assert_selects(
            district="Barbarian Camp", quality="Excellent", builder_id="111", page=2, total=2, sort="newest",
        )
        self.assertEqual(self._shown_base_id(), 1)

        # Switch to Good: resets from page 2 to page 1.
        good_ctx = self._component_ctx(custom_id="base_list_quality_select", values=["Good"])
        await self.cog.base_list_quality_select.callback.func(self.cog, good_ctx)
        self._assert_selects(
            district="Barbarian Camp", quality="Good", builder_id="111", page=1, total=1, sort="newest",
        )
        self.assertEqual(self._shown_base_id(), 4)

        # Empty quality and unauthorized clicks leave the current message untouched.
        before = _snapshot_message(self.message)
        empty_ctx = self._component_ctx(custom_id="base_list_quality_select", values=["Average"])
        await self.cog.base_list_quality_select.callback.func(self.cog, empty_ctx)
        empty_ctx.edit_origin.assert_not_awaited()
        empty_ctx.client.http.post_followup.assert_awaited_once()
        self.assertEqual(_snapshot_message(self.message), before)

        stranger_ctx = self._component_ctx(
            custom_id="base_list_quality_select", values=["Any"], author_id=OTHER_USER_ID,
        )
        await self.cog.base_list_quality_select.callback.func(self.cog, stranger_ctx)
        stranger_ctx.edit_origin.assert_not_awaited()
        self.assertTrue(stranger_ctx.send.await_args.kwargs["ephemeral"])
        self.assertEqual(_snapshot_message(self.message), before)

        # Back to Any restores all public bases for the active filters (never Private).
        any_ctx = self._component_ctx(custom_id="base_list_quality_select", values=["Any"])
        await self.cog.base_list_quality_select.callback.func(self.cog, any_ctx)
        self._assert_selects(
            district="Barbarian Camp", quality="Any", builder_id="111", page=1, total=3, sort="newest",
        )

        # Non-LVL1 builder filtering quality stays scoped to their own public bases and sees read-only quality.
        self.bot.owner = SimpleNamespace(id=9999)
        builder_ctx = self._component_ctx(custom_id="base_list_quality_select", values=["Excellent"])
        builder_ctx.author.has_any_role = MagicMock(return_value=False)
        await self.cog.base_list_quality_select.callback.func(self.cog, builder_ctx)
        self._assert_selects(
            district="Barbarian Camp", quality="Excellent", builder_id="111", page=1, total=2, sort="newest",
        )
        self.assertIsNone(self._card_row("base_quality_edit|"))
        self.assertIn(f"{BASE_QUALITY_EMOJIS['Excellent']} Excellent", self._card().components[0].content)

    @patch_sites(('elo_bot.features.bases.layouts.queries.BaseLayout',))
    async def test_inline_quality_editor_updates_in_place_and_interacts_with_quality_filter(self, mock_base_layout):
        _install_store(mock_base_layout, self.bases)
        target = self.bases[3]  # Barbarian Camp, Good, id=4
        target.declined_target = "Average"
        target.declined_by = "777"
        target.declined_at = 1700000000.0
        target.records = [("999", 2, 80.0, 1700000000 + i) for i in range(7)]

        await self.cog.base_view.callback.func(
            self.cog, self._slash_ctx(), district="Barbarian Camp", builder=self.builder, sort="newest", hidden=True,
        )
        header = self._card().components[0].content
        self.assertIn("By: **[Member 111](<https://discordapp.com/users/111>)**", header.splitlines())
        self.assertNotIn(BASE_QUALITY_EMOJIS["Good"], header)
        editor_row = self._card_row("base_quality_edit|")
        self.assertIsNotNone(editor_row)
        editor = editor_row.components[0]
        self.assertEqual(editor.custom_id, "base_quality_edit|4|Good|0")
        self.assertEqual([o.value for o in editor.options], list(BASE_TIERS))
        self.assertEqual([o.emoji.name for o in editor.options], [BASE_QUALITY_EMOJIS[t] for t in BASE_TIERS])
        self.assertEqual([o.value for o in editor.options if o.default], ["Good"])

        # Page defenses to page 2, then pick the same quality: zero DB write, defense page kept.
        older_def = self._card_row("base_defense|").components[2].custom_id
        await self.cog.base_defense_page.callback.func(self.cog, self._component_ctx(custom_id=older_def))
        self.assertEqual(self._card_row("base_defense|").components[1].label, "2/2")

        noop_ctx = self._component_ctx(custom_id="base_quality_edit|4|Good|0", values=["Good"])
        await self.cog.base_quality_edit.callback.func(self.cog, noop_ctx)
        self.assertEqual(target.update_calls, [])
        self.assertEqual(self._card_row("base_defense|").components[1].label, "2/2")

        # Change Good -> Great under All Qualities: stays on the same base & defense page, appends tier_history, clears decline.
        edit_ctx = self._component_ctx(custom_id="base_quality_edit|4|Good|0", values=["Great"])
        await self.cog.base_quality_edit.callback.func(self.cog, edit_ctx)
        self.assertEqual(target.quality, "Great")
        self.assertEqual(len(target.tier_history), 1)
        self.assertEqual((target.tier_history[0]["previous"], target.tier_history[0]["quality"]), ("Good", "Great"))
        self.assertIsNone(target.declined_target)
        self.assertEqual(self._shown_base_id(), 4)
        self.assertEqual(self._card_row("base_defense|").components[1].label, "2/2")
        self.assertEqual(self._card_row("base_quality_edit|").components[0].custom_id, "base_quality_edit|4|Great|1")
        edit_ctx.client.http.post_followup.assert_not_awaited()

        # Stale click with the previous revision is rejected with no DB write.
        stale_ctx = self._component_ctx(custom_id="base_quality_edit|4|Good|0", values=["Average"])
        await self.cog.base_quality_edit.callback.func(self.cog, stale_ctx)
        self.assertEqual(target.quality, "Great")
        self.assertEqual(len(target.tier_history), 1)
        self.assertIn("Nothing was changed", stale_ctx.client.http.post_followup.await_args.args[0]["content"])

        # Filter to Excellent (bases 2, 1): demoting base 2 -> Great advances to base 1 with a private receipt.
        filter_ctx = self._component_ctx(custom_id="base_list_quality_select", values=["Excellent"])
        await self.cog.base_list_quality_select.callback.func(self.cog, filter_ctx)
        self._assert_selects(
            district="Barbarian Camp", quality="Excellent", builder_id="111", page=1, total=2, sort="newest",
        )
        self.assertEqual(self._shown_base_id(), 2)

        demote_first = self._component_ctx(custom_id="base_quality_edit|2|Excellent|0", values=["Great"])
        await self.cog.base_quality_edit.callback.func(self.cog, demote_first)
        self.assertEqual(self.bases[1].quality, "Great")
        self._assert_selects(
            district="Barbarian Camp", quality="Excellent", builder_id="111", page=1, total=1, sort="newest",
        )
        self.assertEqual(self._shown_base_id(), 1)
        self.assertIn("Excellent →", demote_first.client.http.post_followup.await_args.args[0]["content"])

        # Demoting the last Excellent base shows an empty card with disabled 0/0 pager and keeps filter selects usable.
        demote_last = self._component_ctx(custom_id="base_quality_edit|1|Excellent|0", values=["Great"])
        await self.cog.base_quality_edit.callback.func(self.cog, demote_last)
        self.assertEqual(self._card().components[0].content, "No matching bases remain.")
        self.assertEqual(len(self.message.components), 5)
        left, page_btn, right = self._row(3).components
        self.assertTrue(left.disabled and page_btn.disabled and right.disabled)
        self.assertEqual(page_btn.label, "0/0")
        self.assertIn("Excellent →", demote_last.client.http.post_followup.await_args.args[0]["content"])

        # Switching the quality filter right below to Great recovers and shows all 3 Great bases.
        switch_great = self._component_ctx(custom_id="base_list_quality_select", values=["Great"])
        await self.cog.base_list_quality_select.callback.func(self.cog, switch_great)
        self._assert_selects(
            district="Barbarian Camp", quality="Great", builder_id="111", page=1, total=3, sort="newest",
        )
        self.assertEqual(self._shown_base_id(), 4)

    @patch_sites(('elo_bot.features.bases.layouts.queries.BaseLayout',))
    async def test_inline_quality_editor_enforces_permissions_visibility_and_edit_failure_reporting(
            self, mock_base_layout,
    ):
        _install_store(mock_base_layout, self.bases)
        target = self.bases[0]  # Barbarian Camp, Excellent, id=1
        await self.cog.base_view.callback.func(
            self.cog, self._slash_ctx(), district="Barbarian Camp", quality="Excellent", hidden=True,
        )

        # Another user cannot edit.
        stranger = self._component_ctx(
            custom_id="base_quality_edit|1|Excellent|0", values=["Good"], author_id=OTHER_USER_ID,
        )
        await self.cog.base_quality_edit.callback.func(self.cog, stranger)
        self.assertEqual(target.quality, "Excellent")
        self.assertTrue(stranger.send.await_args.kwargs["ephemeral"])

        # Owner whose edit role was revoked cannot edit.
        revoked = self._component_ctx(custom_id="base_quality_edit|1|Excellent|0", values=["Good"])
        revoked.author.has_any_role = MagicMock(return_value=False)
        await self.cog.base_quality_edit.callback.func(self.cog, revoked)
        self.assertEqual(target.quality, "Excellent")
        self.assertTrue(revoked.send.await_args.kwargs["ephemeral"])

        # Invalid/tampered quality (e.g. Private) is refused.
        tampered = self._component_ctx(custom_id="base_quality_edit|1|Excellent|0", values=["Private"])
        await self.cog.base_quality_edit.callback.func(self.cog, tampered)
        self.assertEqual(target.quality, "Excellent")
        self.assertTrue(tampered.send.await_args.kwargs["ephemeral"])

        # A base now hidden in the viewer's active match cannot be edited.
        active_match = SimpleNamespace(
            result_submitted=False,
            result_operation=None,
            participants=[
                SimpleNamespace(bases=[SimpleNamespace(link=target.link)]),
                SimpleNamespace(bases=[]),
            ],
        )
        self.matches.find.return_value.to_list = AsyncMock(return_value=[active_match])
        hidden_ctx = self._component_ctx(custom_id="base_quality_edit|1|Excellent|0", values=["Good"])
        await self.cog.base_quality_edit.callback.func(self.cog, hidden_ctx)
        self.assertEqual(target.quality, "Excellent")
        self.assertIn("Nothing was changed", hidden_ctx.client.http.post_followup.await_args.args[0]["content"])
        self.matches.find.return_value.to_list = AsyncMock(return_value=[])

        # If Discord edit_origin fails after DB commit, the saved change stays committed and is reported privately.
        fail_ctx = self._component_ctx(custom_id="base_quality_edit|1|Excellent|0", values=["Good"])
        fail_ctx.edit_origin.side_effect = ipy.errors.HTTPException(MagicMock(status=503), {"message": "Unavailable"})
        await self.cog.base_quality_edit.callback.func(self.cog, fail_ctx)
        self.assertEqual(target.quality, "Good")
        reply = fail_ctx.client.http.post_followup.await_args.args[0]["content"]
        self.assertIn("Quality updated", reply)
        self.assertIn("Could not refresh", reply)

    @patch_sites(('elo_bot.features.bases.layouts.queries.BaseLayout',))
    async def test_unavailable_elo_keeps_performance_and_offers_hitrate(self, mock_base_layout):
        base = _sorting_bases()[2]
        _install_store(mock_base_layout, [base])
        self.cog._base_ratings.load.side_effect = PyMongoError()
        await self.cog.base_view.callback.func(self.cog, self._slash_ctx())
        self.assertEqual(self._card_section("**Performance**").splitlines(), [
            "**Performance**", "2 entries", "Hitrate: `1.50⭐ 80.00%`",
            f"1{STAR_EMOJI} `50.00%` · 2{STAR_EMOJI} `50.00%` · 3{STAR_EMOJI} `0.00%`",
            "Elo is temporarily unavailable.",
        ])
        board, _ = await self.cog._leaderboard_page(base.district, base.quality, "Elo")
        self.assertEqual(board.description, "Elo is temporarily unavailable. Try again or select Hitrate.")

    @patch_sites(('elo_bot.features.bases.layouts.queries.BaseLayout',))
    async def test_elo_sort_uses_displayed_values_for_lookup_and_paging(self, mock_base_layout):
        bases = _sorting_bases()
        bases[0].elo_seed = SimpleNamespace(rating=866)
        _install_store(mock_base_layout, [*bases, _base(7, "Wizard Valley", "Excellent", "111")])
        ratings = {i: SimpleNamespace(elo=elo, provisional=False)
                   for i, elo in [(2, 1100), (3, 900), (4, 1100), (7, 1500)]}
        self.cog._base_ratings.load.return_value = SimpleNamespace(ratings=ratings, stale=False)
        await self.cog.base_view.callback.func(
            self.cog, self._slash_ctx(), district="Barbarian Camp", base=bases[3].link, sort="elo_hi",
        )
        self.assertEqual(self._shown_base_id(), 4)
        self.assertEqual(self._row(3).components[1].label, "2/6")
        header = self._card().components[0].content
        self.assertIn(f"[Base Link]({bases[3].link}) · *Expires <t:2000000000:R>*", header.splitlines())
        self.assertIn("By: **[Member 111](<https://discordapp.com/users/111>)**", header.splitlines())
        self.assertEqual(self._card_section("**Performance**").splitlines(), [
            "**Performance**",
            "Elo: `1100` · 1 entry",
            "Hitrate: `1.00⭐ 70.00%`",
            f"1{STAR_EMOJI} `100.00%` · 2{STAR_EMOJI} `0.00%` · 3{STAR_EMOJI} `0.00%`",
        ])
        self.cog._base_ratings.load.assert_awaited_once()
        # Unrated bases 5 and 6 follow performance order after the four rated bases.
        for sort, expected in [("elo_lo", [3, 1, 2, 4, 6, 5]), ("elo_hi", [2, 4, 1, 3, 5, 6])]:
            select = self._component_ctx(custom_id="base_list_sort_select", values=[sort])
            await self.cog.base_list_sort_select.callback.func(self.cog, select)
            for index, base_id in enumerate(expected):
                if index:
                    right = self._component_ctx(custom_id=self._row(3).components[2].custom_id)
                    await self.cog.base_right_button.callback.func(self.cog, right)
                self.assertEqual(self._shown_base_id(), base_id)

    @patch_sites(('elo_bot.features.bases.layouts.queries.BaseLayout',))
    async def test_each_sort_orders_every_page(self, mock_base_layout):
        bases = _sorting_bases()
        _install_store(mock_base_layout, bases)
        for sort, expected in EXPECTED_ORDERS.items():
            with self.subTest(sort=sort):
                pages = [await _one_listed_base(_ListQuery(bases, []), index, sort) for index in range(len(bases))]

                self.assertEqual([base.id for base, _ in pages], expected)
                self.assertEqual({total for _, total in pages}, {6})
                self.assertEqual(await _one_listed_base(_ListQuery(bases, []), 6, sort), (None, 6))

    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_sort_select_reorders_from_page_one_and_pagination_keeps_the_sort(self, mock_base_layout):
        # Given: six Barbarian Camp bases with different results, and a Wizard Valley base the filter excludes.
        _install_store(mock_base_layout, [*_sorting_bases(), _base(7, "Wizard Valley", "Excellent", "111")])
        page = {"district": "Barbarian Camp", "quality": "Any", "builder_id": "Any", "total": 6}

        # When: the owner lists Barbarian Camp bases best first and turns the page.
        await self.cog.base_view.callback.func(self.cog, self._slash_ctx(), district="Barbarian Camp", sort="best")
        self._assert_selects(**page, page=1, sort="best")
        self.assertEqual(self._shown_base_id(), 2)
        performance = self._card_section("**Performance**")
        self.assertIn(f"3{STAR_EMOJI} `0.00%`", performance)
        self.assertIn("Hitrate: `1.00⭐ 50.00%`", performance)
        right = self._component_ctx(custom_id=self._row(3).components[2].custom_id)
        await self.cog.base_right_button.callback.func(self.cog, right)

        # Then: the second-best base is shown and the buttons keep the sort.
        self._assert_selects(**page, page=2, sort="best")
        self.assertEqual(self._shown_base_id(), 4)

        # When: the owner picks Worst Performance First and then Newest First.
        events = []
        self.enterContext(patch.object(_ListQuery, "events", events))
        worst = self._component_ctx(custom_id="base_list_sort_select", values=["worst"])
        worst.defer.side_effect = lambda **_: events.append("defer")
        await self.cog.base_list_sort_select.callback.func(self.cog, worst)

        # Then: the reply is deferred before the bases are ranked, so Discord does not time out.
        self.assertEqual(events, ["defer", "rank"])
        worst.defer.assert_awaited_once_with(edit_origin=True)
        self.assertEqual(self._shown_base_id(), 6)

        sort_ctx = self._component_ctx(custom_id="base_list_sort_select", values=["newest"])
        await self.cog.base_list_sort_select.callback.func(self.cog, sort_ctx)

        # Then: the list restarts at page 1 in the new order, keeps its filters, and sends no extra reply.
        self._assert_selects(**page, page=1, sort="newest")
        self.assertEqual(self._shown_base_id(), 6)
        sort_ctx.edit_origin.assert_awaited_once()
        sort_ctx.send.assert_not_awaited()

        # When: the owner jumps to page 3.
        page_id = self._row(3).components[1].custom_id
        modal_ctx = self._modal_ctx(page_id.replace("base_page|", "base_page_modal|", 1))
        await self.cog.base_page_modal.callback.func(self.cog, modal_ctx, page="3")

        # Then: page 3 of the newest-first order is shown.
        self._assert_selects(**page, page=3, sort="newest")
        self.assertEqual(self._shown_base_id(), 4)

        # When: another user picks a sort.
        before = _snapshot_message(self.message)
        stranger = self._component_ctx(custom_id="base_list_sort_select", values=["best"], author_id=OTHER_USER_ID)
        await self.cog.base_list_sort_select.callback.func(self.cog, stranger)

        # Then: it is refused privately and the list is unchanged.
        stranger.edit_origin.assert_not_awaited()
        self.assertTrue(stranger.send.await_args.kwargs["ephemeral"])
        self.assertEqual(_snapshot_message(self.message), before)

    @patch_sites(('elo_bot.features.bases.layouts.queries.BaseLayout',))
    async def test_defense_pager_stays_on_the_same_base_and_keeps_all_entries(self, mock_base_layout):
        first, second = self.bases[:2]
        attacker_ids = [str(10**18 + i) for i in range(10)]
        attacker_names = {user_id: f"Attacker {i}".ljust(32, "x") for i, user_id in enumerate(attacker_ids)}
        second.records = [(user_id, 2, 89.0, 1700000000 + i) for i, user_id in enumerate(attacker_ids[:-1])]
        second.records.append((attacker_ids[-1], 2, 89.0))
        listed_bases = [first, second]
        _install_store(mock_base_layout, listed_bases)
        slash_ctx = self._slash_ctx()
        await self.cog.base_view.callback.func(self.cog, slash_ctx)
        self.assertIn("**Performance**", self._card_section("**Performance**"))
        self.assertTrue(slash_ctx.send.await_args.kwargs["ephemeral"])
        self.assertIsNone(self._card_row("base_defense|"))
        ctx = self._component_ctx(custom_id=self._row(3).components[2].custom_id)
        self.message.interaction = None
        self.message.interaction_metadata = SimpleNamespace(user=OWNER_ID)
        ctx.guild.fetch_member = AsyncMock(side_effect=lambda user_id: SimpleNamespace(
            id=user_id, display_name=attacker_names.get(user_id, "Builder"),
        ))

        await self.cog.base_right_button.callback.func(self.cog, ctx)

        self._assert_selects(
            district="Any", quality="Any", builder_id="Any", page=2, total=2,
        )
        expected = [
            f"**[{attacker_names[attacker_ids[i]]}](<https://discordapp.com/users/{attacker_ids[i]}>)**"
            f" → 2{STAR_EMOJI} 89.0%" + (f" <t:{1700000000 + i}:R>" if i != 9 else "")
            for i in range(9, -1, -1)
        ]
        card = self._card()
        header = card.components[0].content
        defense_pager = self._card_row("base_defense|")
        self.assertIsNotNone(defense_pager)
        self.assertIsInstance(card.components[-2], ipy.MediaGalleryComponent)
        self.assertEqual(len(self.message.components), 5)
        performance = self._card_section("**Performance**")
        self.assertIn("10 entries", performance)
        self.assertEqual(performance.splitlines()[-1],
                         f"1{STAR_EMOJI} `0.00%` · 2{STAR_EMOJI} `100.00%` · 3{STAR_EMOJI} `0.00%`")
        self.assertLessEqual(sum(1 + len(row.components) for row in self.message.components)
                             + sum(len(getattr(item, "components", ())) for item in card.components), 40)
        self.assertLessEqual(sum(len(item.content) for item in card.components
                                 if isinstance(item, ipy.TextDisplayComponent)), 4000)
        log = self._card_section("**Defenses**")
        self.assertEqual(log.splitlines(), ["**Defenses**", *expected[:5]])
        newer, page, older = defense_pager.components
        self.assertEqual(page.label, "1/2")
        self.assertTrue(newer.disabled)
        self.assertFalse(older.disabled)
        self.assertFalse(page.disabled)
        jump = self._component_ctx(custom_id=page.custom_id)
        await self.cog.base_defense_page.callback.func(self.cog, jump)
        modal = self._modal_ctx(jump.send_modal.await_args.args[0].custom_id)
        modal.guild.fetch_member = ctx.guild.fetch_member
        await self.cog.base_defense_modal.callback.func(self.cog, modal, page="2")
        self.assertEqual(modal.edit.await_args.args, ("@original",))
        self.assertEqual(self._card_section("**Performance**"), performance)
        self.assertEqual(self._card_section("**Defenses**").splitlines(), ["**Defenses**", *expected[5:]])
        self.assertEqual(self._row(3).components[1].label, "2/2")
        self.assertEqual(self._card().components[0].content, header)

        stranger = self._component_ctx(custom_id=older.custom_id, author_id=OTHER_USER_ID)
        await self.cog.base_defense_page.callback.func(self.cog, stranger)
        self.assertTrue(stranger.send.await_args.kwargs["ephemeral"])
        stranger.edit_origin.assert_not_awaited()

        older_ctx = self._component_ctx(custom_id=older.custom_id)
        older_ctx.guild.fetch_member = ctx.guild.fetch_member
        await self.cog.base_defense_page.callback.func(self.cog, older_ctx)

        card = self._card()
        self.assertEqual(card.components[0].content, header)
        self.assertEqual(self._row(3).components[1].label, "2/2")
        log = self._card_section("**Defenses**")
        defense_pager = self._card_row("base_defense|")
        self.assertEqual(log.splitlines(), ["**Defenses**", *expected[5:]])
        newer, page, older = defense_pager.components
        self.assertEqual(page.label, "2/2")
        self.assertFalse(newer.disabled)
        self.assertTrue(older.disabled)

        newer_ctx = self._component_ctx(custom_id=newer.custom_id)
        newer_ctx.guild.fetch_member = ctx.guild.fetch_member
        await self.cog.base_defense_page.callback.func(self.cog, newer_ctx)
        self.assertEqual(self._card_section("**Defenses**").splitlines(), ["**Defenses**", *expected[:5]])

        await self.cog.base_defense_page.callback.func(self.cog, older_ctx)
        self.assertEqual(self._card_row("base_defense|").components[1].label, "2/2")
        first.records = []
        left = self._component_ctx(custom_id=self._row(3).components[0].custom_id)
        await self.cog.base_left_button.callback.func(self.cog, left)
        self.assertIn("No defenses so far", self._card_section("**Performance**"))
        self.assertEqual(len(self.message.components), 5)
        right = self._component_ctx(custom_id=self._row(3).components[2].custom_id)
        right.guild.fetch_member = ctx.guild.fetch_member
        await self.cog.base_right_button.callback.func(self.cog, right)
        self.assertEqual(self._card_section("**Defenses**").splitlines(), ["**Defenses**", *expected[:5]])

        listed_bases[1] = self.bases[2]
        stale_modal = self._modal_ctx(modal.custom_id)
        stale_modal.client = MagicMock()
        stale_modal.client.http.post_followup = AsyncMock()
        stale_modal.token = "offline"
        await self.cog.base_defense_modal.callback.func(self.cog, stale_modal, page="2")
        stale_modal.edit.assert_not_awaited()
        self.assertIn("no longer on this page", stale_modal.client.http.post_followup.await_args.args[0]["content"])
        stale = self._component_ctx(custom_id=older_ctx.custom_id)
        stale.client = MagicMock()
        stale.client.http.post_followup = AsyncMock()
        stale.token = "offline"
        await self.cog.base_defense_page.callback.func(self.cog, stale)
        reply = stale.client.http.post_followup.await_args.args[0]
        self.assertIn("This base is no longer on this page.", reply["content"])
        self.assertEqual(reply["flags"], int(ipy.MessageFlags.EPHEMERAL))
        stale.edit_origin.assert_not_awaited()
        self.assertEqual(self._card().components[0].content, header)


if __name__ == "__main__":
    unittest.main()
