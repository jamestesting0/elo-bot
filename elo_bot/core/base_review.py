from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from math import ceil, sqrt
from statistics import mean, median
from typing import Final

import numpy as np

from elo_bot.config.game import BASE_TIERS
from elo_bot.core.base_elo import LAYOUT_PENALTY, fit_effects

TIERS: Final = tuple(BASE_TIERS)
MIN_ATTACKERS: Final = 8
type Pool = tuple[str, str]


@dataclass(frozen=True, slots=True)
class Defense:
    attacker: str
    season: int
    stars: float
    at: float = 0
    verified: bool = True
    average: float | None = None

    @property
    def historical_stars(self) -> float:
        return self.stars if self.average is None else self.average


@dataclass(frozen=True, slots=True)
class ReviewLayout:
    id: str
    district: str
    quality: str
    defenses: tuple[Defense, ...]
    excluded: frozenset[str]
    tier_revision: int = 0
    previous_defenses: tuple[Defense, ...] = ()
    declined_target: str | None = None
    review_revision: int = 0
    entries: int = 0


@dataclass(frozen=True, slots=True)
class Proposal:
    layout: ReviewLayout
    target: str
    attackers: int
    raw: float
    adjusted: float
    boundary: float
    excess: float
    blocked: str = ""
    consistent: int = 0
    recent_attackers: int = 0
    historical: bool = False
    demand_known: bool = True
    minimum_pool: int = 0
    pool_sizes: tuple[int, int] | None = None

    @property
    def declined(self) -> bool:
        return self.layout.declined_target == self.target

    @property
    def category(self) -> str:
        if self.declined:
            return "Declined"
        if self.blocked:
            return "Blocked"
        if self.historical or not self.demand_known or self.consistent != self.attackers:
            return "Worth Reviewing"
        return "Recommended"

    @property
    def direction(self) -> str:
        return "Promotions" if TIERS.index(self.target) > TIERS.index(self.layout.quality) else "Demotions"


@dataclass(frozen=True, slots=True)
class ApprovedMove:
    layout: ReviewLayout
    target: str
    actor: str
    at: float
    blocked: str = ""
    minimum_pool: int = 0
    pool_sizes: tuple[int, int] | None = None


type ReviewEntry = Proposal | ApprovedMove


@dataclass(frozen=True, slots=True)
class Review:
    season: int | None
    evaluated: int
    eligible: int
    proposals: tuple[Proposal, ...]
    historical: int = 0
    approved: tuple[ApprovedMove, ...] = ()

    @property
    def entries(self) -> tuple[ReviewEntry, ...]:
        return self.proposals + self.approved


def _codes(values: list[str] | list[tuple[str, int]]) -> np.ndarray:
    codes = {}
    return np.array([codes.setdefault(value, len(codes)) for value in values], dtype=np.intp)


def _fit(districts: np.ndarray, layouts: np.ndarray, players: np.ndarray, stars: np.ndarray) -> np.ndarray:
    effects = fit_effects(districts, layouts, players, stars)
    return effects.district[districts] + effects.layout


def unseeded_base_elo(districts: list[str], defenses: list[tuple[Defense, ...]]) -> list[float | None]:
    observations = [(index, row) for index, rows in enumerate(defenses) for row in rows]
    if not observations:
        return [None] * len(districts)
    effects = fit_effects(
        _codes(districts), np.array([i for i, _ in observations]),
        _codes([(row.attacker, row.season) for _, row in observations]),
        np.array([row.stars for _, row in observations], dtype=float),
        attackers=_codes([row.attacker for _, row in observations]), layout_penalty=LAYOUT_PENALTY,
    ).calibrated()
    return [1000 - 400 * float(offset) if rows else None
            for offset, rows in zip(effects.layout, defenses, strict=True)]


def _proposals(
        bases: list[ReviewLayout], pools: dict[str, list[int]], scores: np.ndarray,
        current: list[dict[str, float]], omit: str | None = None,
) -> list[Proposal]:
    result = []
    for indices in pools.values():
        sizes = Counter(bases[i].quality for i in indices)
        tiers = [tier for tier in TIERS if tier in sizes]
        ordered = sorted(indices, key=lambda i: (-scores[i], bases[i].id))
        edges = []
        end = 0
        for tier in tiers[:-1]:
            end += sizes[tier]
            edges.append(float(scores[ordered[end - 1]] + scores[ordered[end]]) / 2)
        for i in indices:
            base = bases[i]
            n = len(current[i]) - int(omit in current[i])
            if n < MIN_ATTACKERS - int(omit is not None):
                continue
            position = tiers.index(base.quality)
            indicated = sum(scores[i] < edge for edge in edges)
            if position == indicated:
                continue
            step = 1 if indicated > position else -1
            target = TIERS[TIERS.index(base.quality) + step]
            if target not in sizes:
                continue
            boundary = edges[min(position, position + step)]
            gap = abs(float(scores[i]) - boundary)
            margin = 0.08 + 1.282 * 0.65 / sqrt(n + 10)
            if gap > margin:
                raw = sum(v for u, v in current[i].items() if u != omit) / n
                result.append(Proposal(base, target, n, raw, float(scores[i]), boundary, gap - margin))
    return sorted(result, key=lambda row: (-row.excess, row.layout.id))


def guard_supply[T: (Proposal, ApprovedMove)](
        bases: list[ReviewLayout], proposals: list[T], demand: dict[Pool, set[str]],
        minimum_pools: dict[Pool, int] | None = None,
) -> list[T]:
    members = defaultdict(set)
    for base in bases:
        members[base.district, base.quality].add(base.id)
    sizes = {key: len(ids) for key, ids in members.items()}
    exclusions = {base.id: base.excluded for base in bases}
    minimum_choices = {
        (key, user): min(3, sum(user not in exclusions[b] for b in members[key]))
        for key in sizes for user in demand.get(key, ())
    }
    result = []
    for row in proposals:
        base = row.layout
        source = base.district, base.quality
        pool = members[source]
        target = members[base.district, row.target]
        minimum = max(row.minimum_pool, (minimum_pools or {}).get(source, 0),
                      min(sizes[source], max(3, ceil(0.8 * sizes[source]))))
        if len(pool) <= minimum:
            reason = f"{base.quality} needs at least {minimum} bases. This move would leave {len(pool) - 1}."
            if len(pool) != sizes[source]:
                reason = f"With other suggested moves, {base.quality} would fall below its minimum of {minimum} bases."
        elif not demand.get(source) and isinstance(row, Proposal) and not row.historical:
            reason = "No recorded demand for this district and tier."
        elif any(user not in exclusions[base.id] and
                 sum(user not in exclusions[b] for b in pool) <= minimum_choices[source, user]
                 for user in demand.get(source, ())):
            reason = "A player would lose one of their last three unseen choices."
        else:
            if isinstance(row, Proposal) and not row.historical and not row.declined:
                pool.remove(base.id)
                target.add(base.id)
            reason = ""
        # A reviewer can approve any one move first. Project it against the actual catalog.
        if isinstance(row, Proposal):
            row = replace(row, demand_known=bool(demand.get(source)))
        result.append(replace(row, blocked=reason, minimum_pool=minimum,
                              pool_sizes=(sizes[source], sizes.get((base.district, row.target), 0))))
    return result


def _recent_samples(bases: list[ReviewLayout], as_of: float) -> list[dict[str, float]]:
    latest = []
    spans = defaultdict(list)
    for base in bases:
        by_player = {}
        for record in base.defenses:
            if record.verified and (record.attacker not in by_player or record.at > by_player[record.attacker].at):
                by_player[record.attacker] = record
        latest.append(by_player)
        times = sorted((r.at for r in by_player.values()), reverse=True)
        if len(times) >= MIN_ATTACKERS:
            spans[base.district].append(times[0] - times[MIN_ATTACKERS - 1])
    day = 86400
    windows = {district: max(1, ceil(median(samples) / day)) * day for district, samples in spans.items()}
    return [
        {user: r.stars for user, r in rows.items() if as_of - r.at <= windows.get(base.district, 0)}
        for base, rows in zip(bases, latest, strict=True)
    ]


def _model_inputs(bases: list[ReviewLayout], *, verified_only: bool) -> tuple[np.ndarray, ...]:
    observations = [(i, r) for i, base in enumerate(bases) for r in base.defenses if not verified_only or r.verified]
    previous = [base for base in bases if base.previous_defenses]
    observations.extend((len(bases) + j, r) for j, base in enumerate(previous)
                        for r in base.previous_defenses if not verified_only or r.verified)
    districts = _codes([base.district for base in bases + previous])
    layouts = np.array([i for i, _ in observations], dtype=np.intp)
    players = _codes([(r.attacker, r.season) for _, r in observations])
    stars = np.array([r.stars if verified_only else r.historical_stars for _, r in observations], dtype=float)
    attackers = np.array([r.attacker for _, r in observations])
    return districts, layouts, players, stars, attackers


def review_tiers(
        bases: list[ReviewLayout], as_of: float, demand: dict[Pool, set[str]],
        district: str | None = None, quality: str | None = None, direction: str | None = None,
        *, season: int | None = None, approval_id: str | None = None,
        minimum_pools: dict[Pool, int] | None = None,
) -> Review:
    pools = defaultdict(list)
    recent = _recent_samples(bases, as_of)
    history = []
    selected = []
    for i, base in enumerate(bases):
        pools[base.district].append(i)
        by_player = defaultdict(list)
        for record in base.defenses:
            by_player[record.attacker].append(record.historical_stars)
        history.append({user: mean(values) for user, values in by_player.items()})
        if (not district or district == base.district) and (not quality or quality == base.quality):
            selected.append(i)
    eligible = sum(len(recent[i]) >= MIN_ATTACKERS for i in selected)
    historical = sum(len(recent[i]) < MIN_ATTACKERS <= len(history[i]) for i in selected)
    if not eligible and not historical:
        return Review(season, len(selected), 0, ())

    proposals = []
    samples = {base.id: sample for base, sample in zip(bases, recent, strict=True)}
    districts, layouts, players, stars, attackers = _model_inputs(bases, verified_only=True)
    if len(stars):
        scores = _fit(districts, layouts, players, stars)
        proposals = _proposals(bases, pools, scores, recent)

    if historical:
        old_districts, old_layouts, old_players, old_stars, _ = _model_inputs(bases, verified_only=False)
        all_scores = _fit(old_districts, old_layouts, old_players, old_stars)
        for row in _proposals(bases, pools, all_scores, history):
            count = len(samples[row.layout.id])
            if count < MIN_ATTACKERS:
                proposals.append(replace(row, historical=True, recent_attackers=count))

    selected_ids = {bases[i].id for i in selected}
    rows = [row for row in guard_supply(bases, proposals, demand, minimum_pools)
            if row.layout.id in selected_ids and (not direction or row.direction == direction)
            and (approval_id is None or row.layout.id == approval_id)]
    checks = defaultdict(set)
    for row in rows:
        if not row.blocked and not row.historical:
            for attacker in samples[row.layout.id]:
                checks[attacker].add((row.layout.id, row.target))

    support = Counter()
    for attacker, tested in checks.items():
        keep = attackers != attacker
        refit = _fit(districts, layouts[keep], players[keep], stars[keep])
        alternatives = _proposals(bases, pools, refit, recent, omit=attacker)
        for row in guard_supply(bases, alternatives, demand, minimum_pools):
            if not row.blocked and (row.layout.id, row.target) in tested:
                support[row.layout.id] += 1
    return Review(season, len(selected), eligible,
                  tuple(replace(row, consistent=support[row.layout.id]) for row in rows), historical)
