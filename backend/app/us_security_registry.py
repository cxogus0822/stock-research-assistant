"""Evidence-backed security identities, separate from today's research completion."""

import json
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def registry():
    return json.loads(Path(__file__).with_suffix(".json").read_text())


def verified_securities(universe, cutoff):
    """An ISIN change or historical cutoff must never inherit today's exception."""
    return {
        symbol: item
        for symbol, item in registry().items()
        if symbol in universe
        and universe[symbol].get("isinCode") == item["isin"]
        and item["checked_on"] <= cutoff.date().isoformat()
    }


def coverage_counts(stocks):
    return {
        "unresolved": sum(
            row.get("sec_mapped") is False and not row.get("security_verification") for row in stocks.values()
        ),
        "banks": sum(
            row.get("security_verification", {}).get("status") == "BANK_REGULATOR" for row in stocks.values()
        ),
        "excluded": sum(
            row.get("security_verification", {}).get("research_eligible") is False
            or bool(row.get("research_exclusion"))
            for row in stocks.values()
        ),
    }


def research_exclusions(universe, verified):
    result = {s: item["reason"] for s, item in verified.items() if not item["research_eligible"]}
    for symbol, row in universe.items():
        if symbol not in result and "우선주" in row.get("name", ""):
            result[symbol] = (
                "증권사 종목명에 우선주로 명시된 증권입니다. 보통주 신규 관찰 후보에서 제외합니다."
            )
    return result
