"""Two-day raw Noise fixtures; only synthetic public/broker-shaped bytes.

Import ``rollover_case`` as a pytest module fixture, or call
``build_rollover_sources(root, first_day=..., second_day=...)`` explicitly.
Each ``first``/``second`` dict is compatible with test_paper_noise_inputs.source_case.
All three archive roots remain shared. Copy the root before any corruption test.
"""
from copy import deepcopy
from datetime import timedelta
from pathlib import Path

import pytest

from backend.app import noise_actions_archive, noise_toss_archive, paper_noise_inputs
from backend.app.domain import timestamp
from backend.app.market import NY, calendar
from tests.test_noise_target_actions_merge import case as actions_case
from tests.test_noise_toss_history_contract import page
from tests.test_noise_toss_parser import candle
from tests.test_paper_noise_inputs import publish_minutes, raw_rows

FIRST_DAY = "2026-10-26"
SECOND_DAY = "2026-10-27"


def current_rows(day, *, opening_price="100", price="105", minutes=None):
    """Descending regular minute ends; longer prefixes never revise earlier rows."""
    opening = calendar().session_open(day).to_pydatetime()
    closing = calendar().session_close(day).to_pydatetime()
    count = int((closing - opening).total_seconds() // 60) if minutes is None else minutes
    low = str(min(int(opening_price), int(price)) - 1)
    high = str(max(int(opening_price), int(price)) + 1)
    return [candle(opening + timedelta(minutes=index),
                   openPrice=opening_price if index == 1 else price,
                   highPrice=high, lowPrice=low, closePrice=price)
            for index in range(count, 0, -1)]


def session_options(source):
    """The exact four options accepted by aggregate/profile/engine APIs."""
    root = source["root"]
    return dict(inputs_base=root / "inputs", inputs_id=source["bundle_id"],
                history_base=root / "history", actions_base=root / "actions")


def prefix_archive(source, minutes=30):
    """Return (real immutable archive, actual receipt) for this day's prefix."""
    value = source["prefixes"][minutes]
    archive = noise_toss_archive.load_toss_history(source["root"] / "history",
        value["archive_id"], as_of=value["received_at"])
    return archive, value["received_at"]


def build_source(root, day, *, historical_rows=None, opening_price="100", price="105"):
    """Build one mature target-day bundle and raw 30/35-minute current prefixes.

    historical_rows maps session dates to complete descending candle rows. It
    permits the next day's seed and previous daily to match the earlier prefix.
    """
    root = Path(root)
    historical_rows = historical_rows or {}
    values = actions_case(day)
    received = timestamp(values["yahoo_capture"][1]["received_at"])
    previous = str(calendar().previous_session(day).date())
    days = [str(item.date()) for item in calendar().sessions_window(previous, -14)]
    rows = []
    for past_day in reversed(days):
        rows.extend(deepcopy(historical_rows[past_day]) if past_day in historical_rows else raw_rows([past_day]))
    minute, captures = publish_minutes(root / "history", rows, received=received, as_of=values["as_of"])
    midnight = calendar().session_open(previous).to_pydatetime().astimezone(NY).replace(hour=0, minute=0)
    daily_row = candle(midnight)
    if previous in historical_rows:
        prior = historical_rows[previous]
        daily_row.update(openPrice=prior[-1]["openPrice"], closePrice=prior[0]["closePrice"],
                         highPrice=str(max(float(row["highPrice"]) for row in prior)),
                         lowPrice=str(min(float(row["lowPrice"]) for row in prior)),
                         volume=str(sum(int(row["volume"]) for row in prior)))
    daily_captures = [page([daily_row], before=midnight, received=received, interval="1d")]
    daily = noise_toss_archive.publish_toss_history(root / "history", daily_captures,
        symbol="SOXL", interval="1d", start=midnight, before=midnight, as_of=values["as_of"])
    actions = noise_actions_archive.publish_actions(root / "actions", **values)
    options = dict(history_base=root / "history", intraday_id=minute.archive_id, daily_id=daily.archive_id,
                   actions_base=root / "actions", actions_id=actions.archive_id, day=day, as_of=values["as_of"])
    bundle = paper_noise_inputs.publish_inputs(root / "inputs", **options)
    prefixes = {}
    opening = calendar().session_open(day).to_pydatetime()
    for minutes in (30, 35):
        at = opening + timedelta(minutes=minutes, seconds=2)
        prefix = current_rows(day, opening_price=opening_price, price=price, minutes=minutes)
        archived, _ = publish_minutes(root / "history", prefix, received=at, as_of=at)
        prefixes[minutes] = dict(archive_id=archived.archive_id, received_at=at,
                                last_row_at=opening + timedelta(minutes=minutes))
    return dict(root=root, day=day, days=days, rows=rows, captures=captures, received=received,
                options=options, values=values, bundle_id=bundle.archive_id, prefixes=prefixes,
                opening=opening, closing=calendar().session_close(day).to_pydatetime(),
                current_complete_rows=current_rows(day, opening_price=opening_price, price=price))


def build_rollover_sources(root, *, first_day=FIRST_DAY, second_day=None):
    """Two independently verified inputs with overlapping source-consistent history."""
    second_day = second_day or str(calendar().next_session(first_day).date())
    if second_day <= first_day:
        raise ValueError("Fixture requires increasing target days")
    first = build_source(root, first_day)
    second = build_source(root, second_day,
        historical_rows={first_day: first["current_complete_rows"]}, opening_price="105", price="110")
    return dict(root=Path(root), first=first, second=second,
                rollover_at=second["options"]["as_of"], next_inputs_id=second["bundle_id"])


@pytest.fixture(scope="module")
def rollover_case(tmp_path_factory):
    return build_rollover_sources(tmp_path_factory.mktemp("noise-rollover-raw"))
