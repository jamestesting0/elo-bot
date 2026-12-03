def performance_rank(avg_stars: float, avg_destruction: float) -> tuple[float, float]:
    """Compare average stars as shown (two decimals) first; average destruction only breaks a tie."""
    return round(avg_stars, 2), round(avg_destruction, 2)
