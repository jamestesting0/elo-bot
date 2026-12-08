import interactions as ipy
from beanie import Link, PydanticObjectId

from elo_bot.config.emojis import ERROR_EMOJI
from elo_bot.core.links import extract_base_link
from elo_bot.db import BaseLayout, Player
from elo_bot.discord.members import member_guild
from elo_bot.features.bases.layouts.ui import base_embed_names, construct_base_embed


PRIVATE_LIST_EMBED_TYPES = ("Performance", "Defense Log")


def parse_private_list_id(custom_id: str) -> tuple[str, str, int, list[str]]:
    """Read district, embed type, index and the trailing parts; lists sent before embed types were kept show
    Performance."""
    _, district, *parts = custom_id.split("|")
    embed_type = parts.pop(0) if parts[0] in PRIVATE_LIST_EMBED_TYPES else "Performance"
    return district, embed_type, int(parts[0]), parts[1:]


def preset_layout_id(preset: BaseLayout | Link | None) -> PydanticObjectId | None:
    """The layout a stored preset names: presets are stored as a copy of the layout, older ones as a reference."""
    if isinstance(preset, Link):
        return preset.ref.id
    return preset.id if preset is not None else None


def is_preset_base(player: Player | None, base: BaseLayout) -> bool:
    """By layout id, as match creation resolves presets: a renewal changes the layout's link, not its id."""
    preset = player.base_presets.get(base.district) if player else None
    return preset_layout_id(preset) == base.id


def private_base_controls(
        district: str, embed_type: str, index: int, count: int, base: BaseLayout, *, is_preset: bool,
) -> ipy.ActionRow:
    state = f"{district}|{embed_type}"
    return ipy.ActionRow(
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="◀️️", custom_id=f"p_base_left|{state}|{index - 1}",
                   disabled=index == 0),
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="▶️", custom_id=f"p_base_right|{state}|{index + 1}",
                   disabled=index >= count - 1),
        ipy.Button(style=ipy.ButtonStyle.DANGER if is_preset else ipy.ButtonStyle.SUCCESS,
                   label="Preset Remove" if is_preset else "Preset Add",
                   custom_id=f"p_base_preset|{state}|{index}|{base.id}|{'remove' if is_preset else 'add'}"),
        ipy.Button(style=ipy.ButtonStyle.DANGER, label="Delete", custom_id=f"p_base_delete|{state}|{index}|{base.id}"),
    )


async def update_private_base_message(
        ctx: ipy.ComponentContext, district: str, embed_type: str, index: int, status: str = "",
) -> None:
    """Redraw the private list at `index`, with `status` above it; an empty status clears an earlier one."""
    query = BaseLayout.find(BaseLayout.quality == "Private", BaseLayout.builder_id == str(ctx.author.id))
    if district != "Any":
        query = query.find(BaseLayout.district == district)

    bases = await query.sort("_id").to_list()

    if not bases:
        content = f"{status} No private bases remain." if status else f"{ERROR_EMOJI} No private bases found."
        await ctx.edit(ctx.message, content=content, embeds=[], components=[])
        return

    index = min(max(index, 0), len(bases) - 1)
    base = bases[index]
    player = await Player.find_one(Player.user_id == str(ctx.author.id))
    guild = await member_guild(ctx)
    embed = construct_base_embed(base, embed_type, names=await base_embed_names(guild, base, embed_type))
    await ctx.edit(ctx.message, content=status, embed=embed, components=private_base_controls(
        district, embed_type, index, len(bases), base, is_preset=is_preset_base(player, base),
    ))


async def find_private_base_action(
        ctx: ipy.ComponentContext, district: str, base_id: str | None,
) -> BaseLayout | None:
    query: dict[str, str | PydanticObjectId] = {
        "quality": "Private", "builder_id": str(ctx.author.id),
    }
    if base_id:
        query["_id"] = PydanticObjectId(base_id)
    else:
        if not ctx.message.embeds or not ctx.message.embeds[0].description:
            return None
        query["link"] = extract_base_link(ctx.message.embeds[0].description)
    if district != "Any":
        query["district"] = district
    return await BaseLayout.find_one(query)


def _preset_query(base: BaseLayout) -> tuple[str, dict]:
    """The preset field for `base`'s district, and the condition that it names `base`: a stored copy of the
    layout, or the reference older presets hold."""
    field = f"base_presets.{base.district}"
    return field, {"$or": [{f"{field}._id": base.id}, {field: base.to_ref()}]}


async def clear_private_base_preset(player: Player, base: BaseLayout) -> None:
    field, names_base = _preset_query(base)
    await player.get_pymongo_collection().update_one({"_id": player.id, **names_base}, {"$set": {field: None}})


async def clear_base_presets(base: BaseLayout) -> None:
    """Clear every player's preset for a deleted `base`."""
    field, names_base = _preset_query(base)
    await Player.get_pymongo_collection().update_many(names_base, {"$set": {field: None}})
