from dataclasses import dataclass

import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI


@dataclass(frozen=True, slots=True)
class InvalidPageError(Exception):
    message: str

    def __str__(self) -> str:
        return self.message


def clamp_page(page: int, total_pages: int) -> int:
    return min(max(1, page), max(1, total_pages))


def clamp_page_offset(offset: int, count: int, page_size: int) -> int:
    return max(0, min(offset, (count - 1) // page_size * page_size))


def build_page_button(current_page: int, total_pages: int, custom_id: str, *, disabled: bool = False) -> ipy.Button:
    return ipy.Button(
        style=ipy.ButtonStyle.SECONDARY,
        label=f"{current_page}/{total_pages}",
        custom_id=custom_id,
        disabled=disabled,
    )


def build_offset_pager(prefix: str, offset: int, count: int, page_size: int) -> ipy.ActionRow:
    total_pages = max(1, (count + page_size - 1) // page_size)
    return ipy.ActionRow(
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="◀️️", disabled=offset == 0,
                   custom_id=f"{prefix}_left|{offset - page_size}"),
        build_page_button(offset // page_size + 1, total_pages, f"{prefix}_page", disabled=count == 0),
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="▶️", disabled=offset + page_size >= count,
                   custom_id=f"{prefix}_right|{offset + page_size}"),
    )


def build_page_jump_modal(custom_id: str) -> ipy.Modal:
    return ipy.Modal(
        ipy.ShortText(
            label="Page number",
            custom_id="page",
            required=True,
        ),
        title="Jump to page",
        custom_id=custom_id,
    )


async def send_deferred_page_error(ctx: ipy.ComponentContext | ipy.ModalContext, message: str) -> None:
    await ctx.client.http.post_followup(
        {"content": f"{ERROR_EMOJI} {message}", "flags": int(ipy.MessageFlags.EPHEMERAL)},
        ctx.client.app.id, ctx.token,
    )


def parse_page_number(value: str, total_pages: int) -> int:
    normalized_value = value.strip()
    if not normalized_value.isdecimal():
        raise InvalidPageError("Page must be a positive integer.")

    page = int(normalized_value)
    if page < 1:
        raise InvalidPageError("Page must be a positive integer.")
    if total_pages == 0:
        raise InvalidPageError("No pages are available.")
    if page > total_pages:
        raise InvalidPageError(f"Page must be between 1 and {total_pages}.")

    return page
