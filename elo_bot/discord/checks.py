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


async def may_pass(check: TYPE_CHECK_FUNCTION, ctx: ipy.BaseContext, outcomes: dict[object, bool]) -> bool:
    """Whether the caller passes `check`, trying each alternative of a `has_any` check. `outcomes` keeps each
    plain check's result, so a check shared by several commands runs once per caller."""
    alternatives = getattr(check, "alternatives", None)
    if alternatives is None:
        if check not in outcomes:
            outcomes[check] = await check(ctx)
        return outcomes[check]
    for alternative in alternatives:
        if await may_pass(alternative, ctx, outcomes):
            return True
    return False


def has_any_id(*user_ids: int) -> TYPE_CHECK_FUNCTION:
    async def check(ctx: ipy.BaseContext) -> bool:
        return int(ctx.author.id) in user_ids

    return check
