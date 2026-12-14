"""Select newly completed US research for one clearly labeled follow-up."""

from copy import deepcopy

from backend.app.briefing_policy import recommendation_allowed
from backend.app.discord_commands import read_json
from backend.app.us_briefing import artifact_for


def initial_briefing(directory):
    day = directory.name
    for suffix, filename in (("preopen", "ready.json"), ("catchup", "catchup-ready.json")):
        try:
            receipt = read_json(directory / f"delivery-us-{day}-{suffix}.json")
        except OSError:
            continue
        if receipt.get("status") == "SENT":
            return read_json(directory / filename, 5_000_000)
    raise ValueError("US_PREOPEN_NOT_SENT")


def preopen_analyzed_symbols(directory):
    day = directory.name
    preopen = initial_briefing(directory)
    report = preopen["report"]
    if preopen.get("date") != day or report.get("date") != day:
        raise ValueError("US_PREOPEN_DATE_MISMATCH")
    count = report["coverage"]["reviewed_count"]
    symbols = report["coverage"].get("analyzed_symbols")
    if isinstance(symbols, list) and len(symbols) == count and len(set(symbols)) == count:
        return set(symbols)
    # Older prepared reports saved the complete analyzed set in their matching
    # work directory, even though only ten rows appeared in the sent summary.
    for ready_path in sorted(directory.glob("*/ready.json"), reverse=True):
        candidate = read_json(ready_path, 5_000_000)
        if (candidate.get("content_sha256") != preopen.get("content_sha256")
                or candidate.get("generated_at") != preopen.get("generated_at")):
            continue
        rows = read_json(ready_path.parent / "analysis.json", 30_000_000)["all_stocks"]
        codes = [r["symbol"] for r in rows]
        if len(codes) == count and len(set(codes)) == count:
            return set(codes)
    raise ValueError("US_PREOPEN_ANALYZED_SET_UNAVAILABLE")


def build_followup(directory, work, recovered):
    report = recovered["report"]
    if (report.get("date") != directory.name or not report.get("recovery")
            or report.get("testing") or report.get("followup")):
        raise ValueError("US_FOLLOWUP_SOURCE_INVALID")
    baseline = preopen_analyzed_symbols(directory)
    rows = read_json(work / "analysis.json", 30_000_000)["all_stocks"]
    codes = [r["symbol"] for r in rows]
    if (len(codes) != report["coverage"]["reviewed_count"]
            or len(set(codes)) != len(codes)):
        raise ValueError("US_FOLLOWUP_ANALYSIS_INCOMPLETE")
    eligible = [r for r in rows if recommendation_allowed(r.get("grade", {}).get("stars"))]
    added = [r for r in eligible if r["symbol"] not in baseline]
    already_shared = {r["symbol"] for r in initial_briefing(directory)["report"]["stocks"]}
    supplement_receipt_path = directory / f"delivery-us-{directory.name}-supplement.json"
    if supplement_receipt_path.exists() and read_json(supplement_receipt_path).get("status") == "SENT":
        supplement = read_json(directory / "supplement-ready.json", 5_000_000)
        if supplement.get("date") != directory.name or supplement.get("report", {}).get("date") != directory.name:
            raise ValueError("US_SUPPLEMENT_DATE_MISMATCH")
        already_shared.update(r["symbol"] for r in supplement["report"]["stocks"])
    prior_unshared = [r for r in eligible if r["symbol"] in baseline and r["symbol"] not in already_shared]
    selected = (added + prior_unshared)[:10]
    if not selected:
        return None
    update = deepcopy(report)
    update["stocks"] = selected
    update["followup"] = True
    update["followup_new_count"] = len(added)
    update["followup_prior_count"] = len(prior_unshared)
    update["followup_new_shown"] = min(len(added), len(selected))
    return artifact_for(update)
