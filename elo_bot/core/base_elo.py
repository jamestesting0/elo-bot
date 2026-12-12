from bisect import bisect_right
from dataclasses import dataclass
from typing import Final

import numpy as np

SHRINKAGE: Final = 3
LAYOUT_PENALTY: Final = 5
REFERENCE_RATINGS: Final = {"Average": 866, "Good": 967, "Great": 1011, "Excellent": 1054}
_ANCHORS: Final = tuple(REFERENCE_RATINGS.values())


@dataclass(frozen=True, slots=True)
class BaseEffects:
    district: np.ndarray
    career: np.ndarray
    seasonal: np.ndarray
    layout: np.ndarray

    def calibrated(self) -> "BaseEffects":
        return BaseEffects(0.08153 + 0.95678 * self.district, 0.70607 * self.career,
                           0.70607 * self.seasonal, 0.90072 * self.layout)


def fit_effects(
        districts: np.ndarray, layouts: np.ndarray, players: np.ndarray, stars: np.ndarray,
        *, attackers: np.ndarray | None = None, layout_penalty: int = SHRINKAGE,
) -> BaseEffects:
    district = districts[layouts]
    district_counts = np.maximum(1, np.bincount(district, minlength=int(districts.max()) + 1))
    player_counts = np.bincount(players) + SHRINKAGE
    layout_counts = np.bincount(layouts, minlength=len(districts)) + layout_penalty
    career_counts = np.bincount(attackers) + SHRINKAGE if attackers is not None else np.empty(0)
    career = np.zeros(len(career_counts))
    skill = np.zeros(len(player_counts))
    offset = np.zeros(len(layout_counts))
    for _ in range(1000 if attackers is not None else 90):
        previous, previous_skill, previous_career = offset, skill, career
        adjusted = stars - skill[players] - offset[layouts]
        if attackers is not None:
            adjusted -= career[attackers]
        means = np.bincount(district, adjusted, minlength=len(district_counts)) / district_counts
        residual = stars - means[district]
        if attackers is not None:
            career = np.bincount(attackers, residual - skill[players] - offset[layouts]) / career_counts
            residual -= career[attackers]
        skill = np.bincount(players, residual - offset[layouts]) / player_counts
        offset = np.bincount(layouts, residual - skill[players], minlength=len(layout_counts)) / layout_counts
        if np.max(np.abs(previous - offset)) >= 1e-9:
            continue
        if attackers is None or (np.max(np.abs(previous_skill - skill)) < 1e-9
                                 and np.max(np.abs(previous_career - career)) < 1e-9):
            break
    return BaseEffects(means, career, skill, offset)


def display_base_elo(score: float) -> int:
    index = min(max(bisect_right(_ANCHORS, score) - 1, 0), len(_ANCHORS) - 2)
    lower, upper = _ANCHORS[index:index + 2]
    return round(950 + 100 * (index + (score - lower) / (upper - lower)))


def base_elo(score: float | None, observations: int, seed: float | None) -> int | None:
    if score is None:
        return display_base_elo(seed) if seed is not None else None
    if seed is not None:
        score += (seed - 1000) * LAYOUT_PENALTY / (observations + LAYOUT_PENALTY)
    return display_base_elo(score)
