import time

import interactions as ipy

from elo_bot.config.emojis import CLASHING_SWORD_EMOJI, CROSS_EMOJI, IMPORTANT_EMOJI, LOADING_EMOJI, SUCCESS_EMOJI
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.core.finals import FINAL_DISTRICTS
from elo_bot.core.match_results import is_valid_match_result_entry
from elo_bot.core.parsing import get_destruction, get_stars
from elo_bot.db import Match
from elo_bot.db.sequential_models import LIVE_SIDE, HelperSequentialRun
from elo_bot.discord.pagination import build_page_button
from elo_bot.features.hosting.sequential.policy import HELPER_DISTRICT_NAMES, STATUS_EVENT_COUNT
from elo_bot.features.hosting.sequential.runs import (
    district_codes,
    district_states,
    is_tracked,
    played_district_codes,
    result_sides,
    run_result,
)
from elo_bot.features.hosting.sequential.scores import outcome_entry, outcome_side
from elo_bot.integrations.helper_api import HelperSequentialJob, HelperSequentialResult, HelperSequentialScore

CANCEL_PREFIX = "helper_seq_cancel"
CONTINUE_PREFIX = "helper_seq_continue"
REPLAY_PREFIX = "helper_seq_replay"
CONTINUE_DISTRICT = "seq_continue_district"
CONTINUE_CONFIRM = "seq_continue_confirm"
LIST_LEFT_PREFIX = "helper_runs_left"
LIST_RIGHT_PREFIX = "helper_runs_right"
LIST_PAGE_PREFIX = "helper_runs_page"
LIST_JUMP_PREFIX = "helper_runs_jump"

def relative_time(timestamp: float | None) -> str:
    return f"<t:{int(timestamp)}:R>" if timestamp else "never"


def side_label(side: int) -> str:
    return "Live" if side == LIVE_SIDE else f"Player {side + 1}"


def helper_activity(result: HelperSequentialResult) -> str:
    challenges = [challenge for districts in result.challenges.values() for challenge in districts.values()]
    active = [result.challenges[player][code] for player, code in result.active_districts.items()
              if code in result.challenges.get(player, {})]
    if not any(challenge.posted_at is not None for challenge in challenges):
        return "Preparing layouts"
    if any(challenge.posted_at is not None and challenge.completed_at is None for challenge in active):
        return "Waiting for attacks"
    if any(challenge.posted_at is None for challenge in active):
        return "Sending challenges"
    if any(challenge.closed_at is None for challenge in active):
        return "Closing challenges"
    if any(challenge.score.status in ("pending", "running") for challenge in challenges):
        return "Reading scores"
    return "Finishing the run"


def run_status_line(run: HelperSequentialRun, result: HelperSequentialResult | None) -> str:
    match run.state:
        case "CREATING":
            return f"{LOADING_EMOJI} Sending the match to Helper."
        case "UNCERTAIN":
            if run.replay_baseline is not None:
                return (f"{IMPORTANT_EMOJI} Helper could not confirm the replay. "
                        "Staff: run `/match helper recover`.")
            return (f"{IMPORTANT_EMOJI} Helper's response could not be confirmed, so the job may be running. "
                    "Staff: run `/match helper recover`.")
        case "ACTIVE":
            # The message is edited only when it changes, so this is when it last changed, not the latest check.
            checked = relative_time(run.last_polled_at)
            if run.poll_failures:
                return f"{IMPORTANT_EMOJI} **Helper status unavailable** · since {checked}"
            if run.job_status in (None, "queued"):
                activity = "Waiting for a Helper device"
            else:
                activity = helper_activity(result) if result is not None else "Helper is hosting the match"
            side = "" if run.side == LIVE_SIDE else f" for {side_label(run.side)}"
            return f"{LOADING_EMOJI} **{activity}**{side} · updated {checked}"
        case "TERMINAL":
            if run.terminal_cleanup:
                return f"{IMPORTANT_EMOJI} Helper stopped. Match cleanup is still pending."
            return f"{IMPORTANT_EMOJI} {run.close_reason}"


def score_text(entry: str) -> str:
    return f"{get_stars(entry)}⭐ {get_destruction(entry)}%"


def live_score(score: HelperSequentialScore) -> str | None:
    if (entry := outcome_entry(score)) is not None:
        return score_text(entry)
    # Before Helper confirms the counted attacks, show the first two attacks not known to be invalid.
    counted = [attack for attack in score.attacks if attack.selected_for_score is not False][:2]
    if not counted:
        return None
    # Written like a score (`2⭐ 73%`): the attack count, then the latest destruction.
    attacks = f"{len(counted)}🗡️"
    destruction = next((attack.destruction for attack in reversed(counted) if attack.destruction is not None), None)
    return attacks if destruction is None else f"{attacks} {destruction:g}%"


def stored_entries(match: Match | None, side: int, district: str) -> dict[int, str | None]:
    index = FINAL_DISTRICTS.index(district)
    entries = {}
    for player in result_sides(side):
        score = match.participants[player].result[index] if match is not None else None
        entries[player] = score if score and is_valid_match_result_entry(score) else None
    return entries


def district_line(state: str, district: str, scores: str, *, stored: bool, open_run: bool) -> str:
    if stored:
        return f"{SUCCESS_EMOJI} **{district}** · Scores stored{scores}"
    match state:
        case "played":
            scoring_state = "Scores pending" if open_run else "Scores missing"
            emoji = LOADING_EMOJI if open_run else IMPORTANT_EMOJI
            return f"{emoji} **{district}** · Attacked · {scoring_state}{scores}"
        case "in progress":
            return f"{CLASHING_SWORD_EMOJI} **{district}** · Challenge sent{scores}"
        case _:
            return f"➖ {district}{scores}"


def district_lines(
        run: HelperSequentialRun, match: Match | None, result: HelperSequentialResult | None, *, open_run: bool,
) -> str:
    states, live = {}, {}
    if result is not None:
        states = {HELPER_DISTRICT_NAMES.get(code): state for code, state in district_states(result).items()}
        for player, challenges in result.challenges.items():
            for code, challenge in challenges.items():
                live[HELPER_DISTRICT_NAMES.get(code), outcome_side(run, player)] = live_score(challenge.score)
    lines = []
    for district in run.districts:
        entries = stored_entries(match, run.side, district)
        stored = all(entries.values())
        kept = replaying = False
        if run.replay_baseline is not None and district not in run.replay_replacements:
            kept = district in run.replay_conflicts or (not open_run and any(entries.values()))
            # Saved scores here are the ones being replayed; once Helper reports the new attempt, show only it.
            replaying = not kept and any(live.get((district, player)) for player in entries)
            stored = False
        texts = []
        for player, entry in entries.items():
            saved = score_text(entry) if entry else None
            texts.append(live.get((district, player)) if replaying else saved or live.get((district, player)))
        # Scores follow the match's player order, so they need no player labels.
        scores = "".join(f" · `{text or '-'}`" for text in texts) if any(texts) else ""
        if kept:
            lines.append(f"{IMPORTANT_EMOJI} **{district}** · Scores kept{scores}")
        else:
            lines.append(district_line(states.get(district, "waiting"), district, scores, stored=stored,
                                       open_run=open_run))
    return "\n".join(lines)


def progress_embed(run: HelperSequentialRun, match: Match | None) -> ipy.Embed:
    heading = "Sequential Replay" if run.replay_baseline is not None else "Sequential Hosting"
    title = f"**{run.final_node_id} · {heading}**" if run.final_node_id else f"**{heading}**"
    result = run_result(run)
    status = run_status_line(run, result)
    districts = district_lines(run, match, result, open_run=run.open)
    return ipy.Embed(
        title=title,
        description=f"{status}\n\n{districts}",
        footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
        color=embed_color(),
    )


def progress_components(
        run: HelperSequentialRun, *, can_continue: bool, can_submit: bool, match_token: str, can_replay: bool = False,
) -> list[ipy.Button]:
    if run.open:
        return [ipy.Button(style=ipy.ButtonStyle.DANGER, label="Cancel", emoji=CROSS_EMOJI,
                           custom_id=f"{CANCEL_PREFIX}|{run.id}")]
    buttons = []
    if can_continue:
        buttons.append(ipy.Button(style=ipy.ButtonStyle.GRAY, label="Continue", emoji=ipy.PartialEmoji(name="▶️"),
                                  custom_id=f"{CONTINUE_PREFIX}|{run.id}"))
    if can_replay:
        buttons.append(ipy.Button(style=ipy.ButtonStyle.GRAY, label="Replay", emoji="🔁",
                                  custom_id=f"{REPLAY_PREFIX}|{run.id}"))
    if can_submit:
        buttons.append(ipy.Button(style=ipy.ButtonStyle.GRAY, label="Submit Result",
                                  emoji=ipy.PartialEmoji(name="📥"), custom_id=f"submit_button|{match_token}"))
    return buttons


def continuation_picker(districts: list[str], start: str) -> tuple[str, list[ipy.ActionRow]]:
    text = f"Continue from **{start}**."
    if start != districts[0]:
        text += " Earlier unfinished districts stay pending."
    options = [ipy.StringSelectOption(label=district, value=district, default=district == start)
               for district in districts]
    return text, [
        ipy.ActionRow(ipy.StringSelectMenu(*options, custom_id=CONTINUE_DISTRICT)),
        ipy.ActionRow(ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="Continue", custom_id=CONTINUE_CONFIRM)),
    ]


def replay_picker(scores: dict[str, list[str | None]], selected: list[str]) -> tuple[str, list[ipy.ActionRow]]:
    options = [ipy.StringSelectOption(
        label=district, value=district, default=district in selected,
        description=" · ".join(score or "–" for score in values) if any(values) else "No saved scores",
    ) for district, values in scores.items()]
    return "Choose districts to replay.", [
        ipy.ActionRow(ipy.StringSelectMenu(*options, min_values=0, max_values=len(options),
                                         placeholder="⚔️ Select districts", custom_id=CONTINUE_DISTRICT)),
        ipy.ActionRow(ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="Start Replay", disabled=not selected,
                                 custom_id=CONTINUE_CONFIRM)),
    ]


def helper_summary(job_status: str | None, result: HelperSequentialResult | None, error: str | None) -> str:
    lines = [f"Status: **{job_status or 'unknown'}**"]
    if result is not None:
        challenges = [challenge for districts in result.challenges.values() for challenge in districts.values()]
        complete = sum(challenge.score.status == "complete" for challenge in challenges)
        lines.append(f"Round {result.active_round} · districts {len(played_district_codes(result))}/"
                     f"{len(district_codes(result))} · scores **{complete}/{len(challenges)} complete**")
        if result.label:
            lines.append(f"Label: {result.label}")
        if result.failure_cause:
            lines.append(f"Failure cause: `{result.failure_cause}`")
    if error:
        lines.append(f"Error: {error}")
    return "\n".join(lines)


def verified_versus_stored(run: HelperSequentialRun, result: HelperSequentialResult | None,
                           match: Match | None) -> str:
    if result is None:
        return "No Helper result yet."
    recorded = [(player, code, challenge.score) for player, challenges in result.challenges.items()
                for code, challenge in challenges.items() if challenge.score.status in ("complete", "incomplete")]
    lines = []
    for player, code, score in recorded:
        district = HELPER_DISTRICT_NAMES.get(code, code)
        side = outcome_side(run, player)
        entry = outcome_entry(score)
        stored = None
        if match is not None and district in FINAL_DISTRICTS:
            stored = match.participants[side].result[FINAL_DISTRICTS.index(district)] or None
        if score.status != "complete":
            flag = f"⚠️ unresolved ({score.cause or 'no cause'})"
        elif entry is None:
            flag = "⚠️ verified but not storable; enter it manually"
        elif stored != entry:
            flag = f"⚠️ stored `{stored or '-'}`"
        else:
            flag = "✅ stored"
        lines.append(f"**{district}** P{side + 1}: Helper `{entry or '-'}` · {flag}")
    return "\n".join(lines) or "No scores recorded yet."


def status_embed(
        run: HelperSequentialRun,
        match: Match | None,
        checks: list[str],
        live: HelperSequentialJob | str,
        progress_link: str | None,
        clan_name: str,
) -> ipy.Embed:
    now = time.time()
    saved = run_result(run)
    tracking = (f"✅ Tracked, last check {relative_time(run.last_polled_at)}" if is_tracked(run, now)
                else f"⚠️ Not tracked, last check {relative_time(run.last_polled_at)}"
                + (". Run `/match helper recover`." if run.open and run.state == "ACTIVE" else "."))
    if run.poll_failures:
        tracking += f"\nFailed checks in a row: {run.poll_failures} · last error: {run.last_poll_error}"
    district_result, open_run = saved, run.open
    if isinstance(live, HelperSequentialJob):
        district_result = live.result or saved
        open_run = live.status in ("queued", "running")
        live_text = helper_summary(live.status, live.result, live.error)
        live_snapshot = live.result.model_dump(mode="json") if live.result else None
        saved_snapshot = saved.model_dump(mode="json") if saved else None
        if (live.status, live.error, live_snapshot) != (run.job_status, run.error, saved_snapshot):
            live_text = f"⚠️ Differs from the saved state.\n{live_text}"
    else:
        live_text = live
    events = "\n".join(
        f"{relative_time(event.at)} `{event.kind}` {event.detail}"[:120]
        + (f" by <@{event.actor_id}>" if event.actor_id else "")
        for event in run.events[-STATUS_EVENT_COUNT:]
    )
    overview = (f"Run `{run.id}` · {side_label(run.side)} · **{clan_name}**\n"
                f"State **{run.state}** · {'open' if run.open else 'closed'} · requested by <@{run.requested_by}> "
                f"{relative_time(run.created_at)}")
    if run.previous_run_id:
        overview += f"\nContinues run `{run.previous_run_id}`"
    if progress_link:
        overview += f"\n[Progress message]({progress_link})"
    fields = [
        ipy.EmbedField(name="**Run**", value=overview),
        ipy.EmbedField(name="**Tracking**", value=tracking),
        ipy.EmbedField(name="**Helper (saved)**", value=helper_summary(run.job_status, saved, run.error)),
        ipy.EmbedField(name="**Helper (live)**", value=live_text),
        ipy.EmbedField(name="**Districts**", value=district_lines(run, match, district_result, open_run=open_run)),
        ipy.EmbedField(name="**Scores**", value=verified_versus_stored(run, saved, match)[:1024]),
        ipy.EmbedField(name="**Checks**", value="\n".join(checks)),
        ipy.EmbedField(name="**Recent Events**", value=events[:1024] or "None"),
    ]
    return ipy.Embed(title="**Helper Run Status**", fields=fields,
                     footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()), color=embed_color())


def list_line(run: HelperSequentialRun, now: float, clan_name: str) -> str:
    flag = ""
    if run.open and (run.state != "ACTIVE" or not is_tracked(run, now)):
        flag = "⚠️ "
    result = run_result(run)
    progress = f"{len(played_district_codes(result))}/{len(district_codes(result))}" if result else "-"
    return (f"{flag}**{run.final_node_id}** <#{run.thread_id}> · {side_label(run.side)} · **{clan_name}** · "
            f"{run.state} · Helper {run.job_status or '-'} · {progress} · checked {relative_time(run.last_polled_at)}")


def list_embed(runs: list[HelperSequentialRun], clan_names: dict[str, str]) -> ipy.Embed:
    now = time.time()
    description = "\n".join(list_line(run, now, clan_names[run.host_clan_tag]) for run in runs) or "No matching Helper runs."
    return ipy.Embed(title="**Helper Runs**", description=description,
                     footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()), color=embed_color())


def list_components(page: int, total_pages: int, state: str, clan: str | None) -> ipy.ActionRow:
    scope = f"{state}|{clan or '-'}"
    return ipy.ActionRow(
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="◀️️", custom_id=f"{LIST_LEFT_PREFIX}|{max(page - 1, 0)}|{scope}",
                   disabled=page == 0),
        build_page_button(page + 1, total_pages, f"{LIST_PAGE_PREFIX}|{scope}"),
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="▶️",
                   custom_id=f"{LIST_RIGHT_PREFIX}|{min(page + 1, total_pages - 1)}|{scope}",
                   disabled=page == total_pages - 1),
    )


def check_line(passed: bool, text: str) -> str:
    return f"{'✅' if passed else '⚠️'} {text}"

