import ast
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "elo_bot"
# Builtins that are safe to call with None.
NONE_SAFE_CALLS = frozenset({"getattr", "hasattr", "isinstance", "bool", "type", "id"})
# Fetched messages handed to a helper that accepts None, with the reason it is safe.
ALLOWED = {
    ("elo_bot/features/hosting/live/request.py", "message"): "_validate takes Message | None and reports a stale request",
    ("elo_bot/features/base_submission/delivery.py", "message"): "its getattr author check raises for None",
}


def fetched_messages(function: ast.AST) -> dict[str, int]:
    """Names assigned from a channel's ``fetch_message``, which returns None for a deleted message.

    ``bot.cache.fetch_message`` raises NotFound instead, so it is not collected.
    """
    names = {}
    for node in ast.walk(function):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target, value = node.targets[0].id, node.value
        elif isinstance(node, ast.NamedExpr):
            target, value = node.target.id, node.value
        else:
            continue
        for call in ast.walk(value):
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "fetch_message"
                    and not (isinstance(call.func.value, ast.Attribute) and call.func.value.attr == "cache")):
                names.setdefault(target, node.lineno)
    return names


def none_checked(test: ast.expr) -> set[str]:
    """Names a condition tests for None: ``x``, ``not x``, ``x is None`` or ``x is not None``, also inside and/or."""
    match test:
        case ast.Name(id=name) | ast.UnaryOp(op=ast.Not(), operand=ast.Name(id=name)):
            return {name}
        case ast.Compare(left=ast.Name(id=name), ops=[ast.Is() | ast.IsNot()], comparators=[ast.Constant(value=None)]):
            return {name}
        case ast.BoolOp(values=values):
            return {name for value in values for name in none_checked(value)}
    return set()


def none_check_lines(function: ast.AST) -> dict[str, list[int]]:
    # A conditional counts from its first line: `x.attr if x else None` may put the test after the read.
    tests = []
    for node in ast.walk(function):
        if isinstance(node, (ast.If, ast.IfExp, ast.While, ast.Assert)):
            tests.append((node.lineno, node.test))
        elif isinstance(node, ast.BoolOp):
            tests.append((node.lineno, node))
        elif isinstance(node, ast.comprehension):
            tests.extend((condition.lineno, condition) for condition in node.ifs)
    lines: dict[str, list[int]] = {}
    for line, test in tests:
        for name in none_checked(test):
            lines.setdefault(name, []).append(line)
    return lines


def use_lines(function: ast.AST) -> dict[str, list[int]]:
    """Reads of a name's attributes, and positional arguments that hand it to a helper that may read them."""
    lines: dict[str, list[int]] = {}
    for node in ast.walk(function):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            lines.setdefault(node.value.id, []).append(node.lineno)
        elif isinstance(node, ast.Call) and not (isinstance(node.func, ast.Name) and node.func.id in NONE_SAFE_CALLS):
            for argument in node.args:
                if isinstance(argument, ast.Name):
                    lines.setdefault(argument.id, []).append(argument.lineno)
    return lines


def unchecked_fetches(source: str) -> list[tuple[int, str]]:
    """Fetched messages used before any None check that follows the fetch."""
    found = []
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        checks, uses = none_check_lines(function), use_lines(function)
        for name, fetched_at in fetched_messages(function).items():
            later_uses = [line for line in uses.get(name, []) if line > fetched_at]
            if not later_uses:
                continue
            first_use = min(later_uses)
            if not any(fetched_at <= line <= first_use for line in checks.get(name, [])):
                found.append((fetched_at, name))
    return sorted(set(found))


class TestFetchedMessagesAreCheckedForNone(unittest.TestCase):
    def test_the_check_flags_an_unchecked_fetch_and_accepts_a_checked_one(self):
        unchecked = "async def f(channel):\n    message = await channel.fetch_message(1)\n    return message.embeds\n"
        checked = ("async def f(channel):\n    message = await channel.fetch_message(1)\n"
                   "    if message is None:\n        return None\n    return message.embeds\n")
        cached = "async def f(bot):\n    message = await bot.cache.fetch_message(1, 2)\n    return message.embeds\n"
        # Testing an attribute is not a None check: `not message.embeds` itself raises for a deleted message.
        attribute_only = ("async def f(channel):\n    message = await channel.fetch_message(1)\n"
                          "    if not message.embeds:\n        return None\n    return message.embeds[0]\n")
        # Handing the message to a helper reads it too, and a check after the first read is too late.
        handed_on = ("async def f(channel):\n    message = await channel.fetch_message(1)\n"
                     "    await mark_match_message_ended(message)\n")
        checked_too_late = ("async def f(channel):\n    message = await channel.fetch_message(1)\n"
                            "    bind(int(message.id))\n    if message is None:\n        return None\n")
        self.assertEqual(unchecked_fetches(unchecked), [(2, "message")])
        self.assertEqual(unchecked_fetches(attribute_only), [(2, "message")])
        self.assertEqual(unchecked_fetches(handed_on), [(2, "message")])
        self.assertEqual(unchecked_fetches(checked_too_late), [(2, "message")])
        self.assertEqual(unchecked_fetches(checked), [])
        self.assertEqual(unchecked_fetches(cached), [])

    def test_no_code_reads_a_fetched_message_without_checking_for_none(self):
        # A deleted message makes channel.fetch_message return None; reading it raised AttributeError in production.
        failures = [f"{relative}:{line} `{name}`"
                    for path in sorted(PACKAGE.rglob("*.py"))
                    for relative in [path.relative_to(PACKAGE.parent).as_posix()]
                    for line, name in unchecked_fetches(path.read_text(encoding="utf-8"))
                    if (relative, name) not in ALLOWED]
        self.assertEqual(failures, [])
