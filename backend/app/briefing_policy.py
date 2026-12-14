"""Shared display threshold for Korean and US stock recommendations."""

MIN_RECOMMENDATION_STARS = 3


def recommendation_allowed(stars):
    return type(stars) is int and MIN_RECOMMENDATION_STARS <= stars <= 5
