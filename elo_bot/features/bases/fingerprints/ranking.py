"""Display score and ordering shared by interactive and offline base search."""

from elo_bot.features.bases.fingerprints.types import LayoutMatch


def displayed_similarity(score: LayoutMatch) -> float | None:
    if score.similarity is not None:
        return score.similarity
    if score.verified and score.total:
        return round(100 * score.matched / score.total, 1)
    return None


def ranking_key(similarity: float, matched: int, candidate_id: str) -> tuple[float, int, str]:
    return -similarity, -matched, candidate_id
