def valid_defense(stars: int, destruction: int | float) -> bool:
    return (type(stars) is int and type(destruction) in (int, float)
            and 0 <= stars <= 3 and 0 <= destruction <= 100 and (stars, destruction) != (0, 0)
            and (stars == 3 or destruction < 100) and (stars <= 1 or destruction >= 50))


def performance_rank(avg_stars: float, avg_destruction: float) -> tuple[float, float]:
    """Compare average stars as shown (two decimals) first; average destruction only breaks a tie."""
    return round(avg_stars, 2), round(avg_destruction, 2)
