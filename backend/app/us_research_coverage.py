"""Whole-universe accounting and restartable research without top-N discovery cuts."""

import asyncio
import hashlib
import json
import re
import time
from collections import Counter, defaultdict

from backend.app.analysis_provider import SETTINGS as ANALYSIS_SETTINGS
from backend.app.briefing_ai import BRIEFING_EFFORT, BRIEFING_MODEL, STRING, object_schema
from backend.app.discord_commands import read_json, write_private_json


def canonical_symbol(value, universe):
    value = str(value).strip().upper()
    if value in universe:
        return value
    matches = [s for s in universe if s.replace("-", ".") == value.replace("-", ".")]
    return matches[0] if len(matches) == 1 else None


def name_key(value):
    return " ".join(re.findall(r"[A-Z0-9]+", str(value).upper()))


def link_articles(articles, universe, mapping, names):
    """Explicit tickers or unique full legal names, never speculative short names."""
    by_symbol = {s: ss for ss in mapping.values() for s in ss}
    aliases = defaultdict(set)
    from backend.app.us_security_registry import registry
    for symbol, item in registry().items():
        if symbol in universe and universe[symbol].get("isinCode") == item["isin"]:
            aliases[name_key(item["name"])].add(symbol)
    for cik, company in names.items():
        key = name_key(company)
        if len(key) >= 8 and len(key.split()) >= 2:
            aliases[key].update(mapping.get(cik, []))
    unlinked, result = [], []
    for article in articles:
        symbols = {s for v in article.get("symbols", []) if (s := canonical_symbol(v, universe))}
        # Known exchange+symbol labels may be in titles even when RSS metadata omits them.
        for match in re.finditer(
            r"(?:NASDAQ|NYSE|AMEX)(?:\s+[A-Za-z]+)?\s*:\s*([A-Za-z][A-Za-z0-9.\-]*)",
            article["title"] + "\n" + article["text"],
            re.I,
        ):
            symbol = canonical_symbol(match[1], universe)
            if symbol:
                symbols.add(symbol)
        title = " " + name_key(article["title"]) + " "
        for alias, linked in aliases.items():
            issuers = {tuple(by_symbol.get(s, [s])) for s in linked}
            if len(issuers) == 1 and " " + alias + " " in title:
                symbols.update(linked)
        # Company disclosures apply to each mapped common share class.
        symbols = {v for s in symbols for v in by_symbol.get(s, [s])}
        if not symbols and article["kind"] not in ("policy",):
            unlinked.append({"id": article["id"], "symbols": article.get("symbols", [])})
        result.append({**article, "symbols": sorted(symbols)})
    return result, unlinked


def fingerprint(value):
    def stable(item):
        if isinstance(item, dict):
            return {k: stable(v) for k, v in item.items() if k not in ("captured_at", "collected_at")}
        if isinstance(item, list):
            return [stable(v) for v in item]
        return item

    return hashlib.sha256(json.dumps(stable(value), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def screening_deadline(deadline, *, now=None, resume=False):
    """Reserve most of each run for actual company analysis, including resumed runs."""
    now = time.monotonic() if now is None else now
    remaining = max(0, deadline - now)
    # Cached units are reused by screen_all; unfinished units still need a
    # bounded share of recovery time or they can never leave SCREEN_PENDING.
    return now + min(240, remaining * 0.25)


async def screen_all(leads, cache, analyze, instructions, deadline, audit, *, audit_path=None):
    """Every provided original enters a screening unit; every unit needs an explicit decision."""
    units = []
    for lead in leads:
        for offset in range(0, len(lead["originals"]), 3):
            unit = {**lead, "originals": lead["originals"][offset : offset + 3]}
            unit["unit_id"] = fingerprint({"unit": unit, "analysis_profile": ANALYSIS_SETTINGS.profile, "analysis_model": BRIEFING_MODEL,
                                          "analysis_effort": BRIEFING_EFFORT})
            units.append(unit)
    schema = object_schema(
        {
            "decisions": {
                "type": "array",
                "items": object_schema(
                    {
                        "unit_id": STRING,
                        "symbol": STRING,
                        "decision": {"type": "string", "enum": ["RESEARCH", "EXCLUDE"]},
                        "reason": STRING,
                        "ids": {"type": "array", "minItems": 1, "items": STRING},
                    }
                ),
            }
        }
    )
    decisions, pending = {}, []
    for unit in units:
        try:
            entry = read_json(cache / ("screen-" + unit["unit_id"] + ".json"))
            if entry["unit_id"] != unit["unit_id"] or entry["symbol"] != unit["symbol"]:
                raise ValueError("CACHE_MISMATCH")
            decisions[unit["unit_id"]] = entry
        except (OSError, ValueError, TypeError, KeyError):
            pending.append(unit)
    # Candidate names/lengths never determine who is dropped; pending units remain on disk.
    batches, batch, size = [], [], 0
    for unit in pending:
        length = len(json.dumps(unit, ensure_ascii=False))
        if batch and (size + length > 40_000 or len(batch) >= 8):
            batches.append(batch)
            batch, size = [], 0
        batch.append(unit)
        size += length
    if batch:
        batches.append(batch)
    for batch in batches:
        if deadline - time.monotonic() < 60:
            break
        try:
            response = await asyncio.wait_for(
                analyze(
                    "각 조사 단위의 원문 발췌를 확인하여 모든 unit_id에 정확히 한 번씩 판단하라. "
                    "종목 수 제한이나 상위 N개 선별은 없다. 사업·실적·가치·중요 위험에 의미 있는 새 재료가 있거나 "
                    "추가 원문 확인이 필요하면 RESEARCH, 단순 반복 공지 등 명확히 조사 불필요하면 EXCLUDE. "
                    "불확실하거나 악재가 있으면 누락시키지 말고 RESEARCH로 보내라. "
                    "각 판단에 구체적인 reason과 해당 단위의 실제 원문 ids를 반환하라.\n"
                    + json.dumps(batch, ensure_ascii=False),
                    schema,
                    instructions=instructions,
                ),
                timeout=min(150, deadline - time.monotonic() - 20),
            )
            by_id = {u["unit_id"]: u for u in batch}
            values = response["decisions"]
            if len(values) != len(batch) or {r["unit_id"] for r in values} != set(by_id):
                raise ValueError("US_SCREEN_DECISIONS_INCOMPLETE")
            for row in values:
                unit = by_id[row["unit_id"]]
                if (
                    row["symbol"] != unit["symbol"]
                    or row["decision"] not in ("RESEARCH", "EXCLUDE")
                    or not row["reason"].strip()
                    or not row["ids"]
                    or any(i not in {a["id"] for a in unit["originals"]} for i in row["ids"])
                ):
                    raise ValueError("US_SCREEN_DECISION_INVALID")
            for row in values:
                decisions[row["unit_id"]] = row
                write_private_json(cache / ("screen-" + row["unit_id"] + ".json"), row)
        except (ValueError, TypeError, KeyError, TimeoutError) as exc:
            audit["errors"].append(
                {"stage": "screen", "units": [u["unit_id"] for u in batch], "error_type": type(exc).__name__}
            )
        update_screen_audit(audit, units, decisions)
        if audit_path is not None:
            save_audit(audit_path, audit)
    update_screen_audit(audit, units, decisions)
    # Unscreened units remain pending rather than being mislabeled as exclusions.
    selected = []
    for symbol, entry in audit["stocks"].items():
        if entry.get("screen_research_units"):
            selected.append(symbol)
    return selected


def update_screen_audit(audit, units, decisions):
    grouped = defaultdict(list)
    for unit in units:
        grouped[unit["symbol"]].append(unit)
    for symbol, items in grouped.items():
        done = [decisions[u["unit_id"]] for u in items if u["unit_id"] in decisions]
        research = sum(d["decision"] == "RESEARCH" for d in done)
        row = audit["stocks"][symbol]
        row.update(
            screen_total_units=len(items),
            screen_done_units=len(done),
            screen_research_units=research,
            decisions=[{k: d[k] for k in ("decision", "reason", "ids")} for d in done],
        )
        row["status"] = (
            "RESEARCH_PENDING"
            if research
            else "SCREEN_PENDING"
            if len(done) < len(items)
            else "SCREENED_EXCLUDED"
        )


def save_audit(path, audit):
    audit["counts"] = dict(Counter(r["status"] for r in audit["stocks"].values()))
    write_private_json(path, audit)
