from typing import Awaitable, Callable

import interactions as ipy

TYPE_CHECK_FUNCTION = Callable[[ipy.BaseContext], Awaitable[bool]]


def has_any(*checks: TYPE_CHECK_FUNCTION) -> TYPE_CHECK_FUNCTION:
    async def check(ctx: ipy.BaseContext) -> bool:
        for check_func in checks:
            if await check_func(ctx):
                return True
        return False

    check.alternatives = checks
    return check


def depends_on_context(check: TYPE_CHECK_FUNCTION) -> TYPE_CHECK_FUNCTION:
    """Mark a check that depends on the channel or match it runs in, which `/help` cannot judge in advance."""
    check.depends_on_context = True
    return check


async def may_pass(check: TYPE_CHECK_FUNCTION, ctx: ipy.BaseContext) -> bool:
    """Whether the caller could pass `check` somewhere: role and ID checks run, and checks marked with
    `depends_on_context` count as passing."""
    if getattr(check, "depends_on_context", False):
        return True
    alternatives = getattr(check, "alternatives", None)
    if alternatives is None:
        return await check(ctx)
    for alternative in alternatives:
        if await may_pass(alternative, ctx):
            return True
    return False


def has_any_id(*user_ids: int) -> TYPE_CHECK_FUNCTION:
    async def check(ctx: ipy.BaseContext) -> bool:
        return int(ctx.author.id) in user_ids

    return check
