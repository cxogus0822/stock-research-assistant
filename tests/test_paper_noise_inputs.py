"""Real raw-archive-to-context contracts using synthetic broker-shaped candle pages."""
import json
import shutil
from copy import deepcopy
from dataclasses import FrozenInstanceError
from datetime import timedelta

import pytest

from backend.app import noise_actions_archive as action_archive
from backend.app import noise_toss_archive as history_archive
from backend.app import paper_noise_inputs as inputs
from backend.app.domain import Bar, iso, timestamp
from backend.app.market import NY, calendar
from backend.app.paper_noise_context import data_hash
from tests.test_noise_target_actions_merge import case
from tests.test_noise_toss_history_contract import page
from tests.test_noise_toss_parser import candle

DAY = "2026-10-26"


def raw_rows(days):
    rows = []
    for day in reversed(days):
        start = calendar().session_open(day).to_pydatetime()
        end = calendar().session_close(day).to_pydatetime()
        rows.extend(candle(end - timedelta(minutes=index))
                    for index in range(int((end - start).total_seconds() // 60)))
    return rows


def minute_pages(rows, *, received, symbol="SOXL"):
    captures = []
    for offset in range(0, len(rows), 200):
        chunk = rows[offset:offset + 200]
        before = timestamp(chunk[0]["timestamp"])
        cursor = rows[offset + 200]["timestamp"] if offset + 200 < len(rows) else None
        captures.append(page(chunk, before=before, received=received, cursor=cursor, symbol=symbol))
    return captures


def publish_minutes(root, rows, *, received, as_of, symbol="SOXL"):
    captures = minute_pages(rows, received=received, symbol=symbol)
    result = history_archive.publish_toss_history(root, captures, symbol=symbol, interval="1m",
        start=rows[-1]["timestamp"], before=rows[0]["timestamp"], as_of=as_of)
    return result, captures


def publish_daily(root, day, *, received, as_of, symbol="SOXL"):
    midnight = calendar().session_open(day).to_pydatetime().astimezone(NY).replace(hour=0, minute=0)
    captures = [page([candle(midnight)], before=midnight, received=received, interval="1d", symbol=symbol)]
    return history_archive.publish_toss_history(root, captures, symbol=symbol, interval="1d",
        start=midnight, before=midnight, as_of=as_of)


@pytest.fixture(scope="module")
def source_case(tmp_path_factory):
    root = tmp_path_factory.mktemp("noise-input-raw-sources")
    values = case(DAY)
    received = timestamp(values["yahoo_capture"][1]["received_at"])
    previous = str(calendar().previous_session(DAY).date())
    days = [str(item.date()) for item in calendar().sessions_window(previous, -14)]
    rows = raw_rows(days)
    history_base, actions_base = root / "history", root / "actions"
    minute, captures = publish_minutes(history_base, rows, received=received, as_of=values["as_of"])
    daily = publish_daily(history_base, previous, received=received, as_of=values["as_of"])
    actions = action_archive.publish_actions(actions_base, **values)
    options = dict(history_base=history_base, intraday_id=minute.archive_id, daily_id=daily.archive_id,
                   actions_base=actions_base, actions_id=actions.archive_id, day=DAY, as_of=values["as_of"])
    bundle = inputs.publish_inputs(root / "inputs", **options)
    return dict(root=root, days=days, rows=rows, captures=captures, received=received,
                options=options, values=values, bundle_id=bundle.archive_id)


def options(source_case, root=None):
    result = dict(source_case["options"])
    if root is not None:
        result.update(history_base=root / "history", actions_base=root / "actions")
    return result


def cloned(source_case, tmp_path):
    root = tmp_path / "copied"
    shutil.copytree(source_case["root"], root)
    return root, options(source_case, root)


def load(source_case, *, root=None, as_of=None, archive_id=None):
    root = source_case["root"] if root is None else root
    return inputs.load_inputs(root / "inputs", archive_id or source_case["bundle_id"],
        history_base=root / "history", actions_base=root / "actions", as_of=as_of or source_case["options"]["as_of"])


def rewrite_bundle(root, archive_id, mutate):
    directory = root / "inputs" / archive_id
    value = json.loads((directory / "manifest.json").read_bytes())
    mutate(value, directory)
    raw = inputs.fs._json(value)
    (directory / "manifest.json").write_bytes(raw)
    replacement = inputs.fs._hash(raw)
    directory.rename(directory.with_name(replacement))
    return replacement


def test_exact_source_archives_produce_fourteen_latest_complete_sessions_and_parity(source_case):
    bundle = load(source_case)
    descriptor, context = bundle.descriptor(), bundle.context()
    payload = context.as_dict()
    spec = source_case["options"]
    assert context.schema_version == 2 and context.day == DAY and context.symbol == "SOXL"
    assert [item["day"] for item in payload["sessions"]] == source_case["days"]
    assert len(payload["sessions"]) == 14
    assert all(len(item["bars"]) == 390 and item["interval"] == 1 for item in payload["sessions"])
    assert payload["daily"]["rows"][-1]["date"] == source_case["days"][-1]
    assert payload["dividends"]["events"] == {} and payload["splits"]["events"] == {}
    assert payload["action_evidence"]["archive_id"] == spec["actions_id"]
    assert payload["action_evidence"]["all_actions_complete"] is False
    assert payload["action_evidence"]["scope"] == "target_day"
    assert descriptor["context_sha256"] == context.sha256
    assert descriptor["intraday_archive_id"] == spec["intraday_id"]
    for item in payload["sessions"]:
        assert item["source"]["raw_sha256"] == spec["intraday_id"]
        assert item["source"]["data_sha256"] == data_hash(item["bars"])
        assert all(bar["source"] == "toss_rest_unadjusted" for bar in item["bars"])
    opened = calendar().session_open(DAY).to_pydatetime()
    prefix = [Bar("SOXL", iso(opened + timedelta(minutes=n)), 100, 103, 99, 102, 1000, "synthetic_current") for n in range(1, 31)]
    row = context.row(prefix, as_of=spec["as_of"], interval=1)
    assert row["bar"].time == iso(opened + timedelta(minutes=30))
    assert row["minute"] == 30


def test_expired_bundle_reopens_original_context_without_new_entry_authority(source_case):
    original = load(source_case)
    expiry = timestamp(original.context().action_evidence["valid_until"])
    reopened = load(source_case, as_of=expiry + timedelta(days=1))
    assert reopened.descriptor() == original.descriptor()
    assert reopened.context().as_dict() == original.context().as_dict()
    assert timestamp(reopened.context().action_evidence["valid_until"]) < expiry + timedelta(days=1)
    assert "entry_ready" not in reopened.descriptor()


def test_descriptor_context_and_metadata_are_independent_copies(source_case):
    bundle = load(source_case)
    old = bundle.context().as_dict()
    bundle.descriptor()["day"] = "2026-10-27"
    first = bundle.context()
    first.as_dict()["sessions"][0]["bars"].clear()
    first.action_evidence["archive_id"] = "0" * 64
    assert bundle.context().as_dict() == old
    assert bundle.descriptor()["day"] == DAY
    with pytest.raises(FrozenInstanceError):
        bundle.archive_id = "0" * 64


def test_missing_fourteenth_seed_session_is_rejected_before_bundle_filesystem(source_case, tmp_path):
    root, spec = cloned(source_case, tmp_path)
    rows = raw_rows(source_case["days"][1:])
    archive, _ = publish_minutes(root / "history", rows, received=source_case["received"], as_of=spec["as_of"])
    spec["intraday_id"] = archive.archive_id
    destination = root / "bad-inputs"
    with pytest.raises(ValueError, match="FOURTEEN_COMPLETE"):
        inputs.publish_inputs(destination, **spec)
    assert not destination.exists()


def test_partial_minute_history_cannot_satisfy_complete_seed(source_case, tmp_path):
    root, spec = cloned(source_case, tmp_path)
    rows = deepcopy(source_case["rows"])
    rows.pop(10)
    archive, _ = publish_minutes(root / "history", rows, received=source_case["received"], as_of=spec["as_of"])
    assert archive.report()["complete"] is False
    spec["intraday_id"] = archive.archive_id
    with pytest.raises(ValueError, match="HISTORY_INCOMPLETE"):
        inputs.publish_inputs(root / "bad-inputs", **spec)
    assert not (root / "bad-inputs").exists()


def test_daily_source_must_end_at_immediately_previous_exchange_session(source_case, tmp_path):
    root, spec = cloned(source_case, tmp_path)
    daily = publish_daily(root / "history", source_case["days"][-2], received=source_case["received"], as_of=spec["as_of"])
    spec["daily_id"] = daily.archive_id
    with pytest.raises(ValueError, match="PREVIOUS_DAILY"):
        inputs.publish_inputs(root / "bad-inputs", **spec)


@pytest.mark.parametrize("kind", ["symbol", "interval"])
def test_wrong_symbol_or_interval_history_cannot_be_relabelled(source_case, tmp_path, kind):
    root, spec = cloned(source_case, tmp_path)
    if kind == "symbol":
        minute, _ = publish_minutes(root / "history", raw_rows(source_case["days"][-1:]),
                                   received=source_case["received"], as_of=spec["as_of"], symbol="TQQQ")
        spec["intraday_id"] = minute.archive_id
    else:
        spec["intraday_id"] = spec["daily_id"]
    with pytest.raises(ValueError, match="HISTORY_INCOMPLETE_OR_WRONG_BASIS"):
        inputs.publish_inputs(root / "bad-inputs", **spec)


@pytest.mark.parametrize("kind", ["stale", "wrong_day", "receipt_after_decision"])
def test_context_publication_requires_action_evidence_available_and_current_at_cutoff(source_case, tmp_path, kind):
    root, spec = cloned(source_case, tmp_path)
    if kind == "stale":
        spec["as_of"] += timedelta(minutes=16)
    elif kind == "wrong_day":
        values = case("2026-10-27")
        action = action_archive.publish_actions(root / "actions", **values)
        spec.update(actions_id=action.archive_id, as_of=values["as_of"])
    else:
        values = deepcopy(source_case["values"])
        values["issuer_capture"][1]["received_at"] = (spec["as_of"] + timedelta(seconds=1)).isoformat()
        values["as_of"] = spec["as_of"] + timedelta(seconds=2)
        action = action_archive.publish_actions(root / "actions", **values)
        spec["actions_id"] = action.archive_id
    with pytest.raises(ValueError):
        inputs.publish_inputs(root / "bad-inputs", **spec)
    assert not (root / "bad-inputs").exists()


def test_bundle_cannot_be_loaded_before_pinned_evaluation(source_case):
    with pytest.raises(ValueError, match="NOT_YET_AVAILABLE"):
        load(source_case, as_of=source_case["options"]["as_of"] - timedelta(microseconds=1))


@pytest.mark.parametrize("kind", ["bundle_manifest", "bundle_context", "minute_raw", "daily_receipt", "actions_raw", "missing_actions"])
def test_load_rechecks_bundle_and_every_referenced_source_without_repair(source_case, tmp_path, kind):
    root, spec = cloned(source_case, tmp_path)
    if kind == "bundle_manifest":
        path = root / "inputs" / source_case["bundle_id"] / "manifest.json"
    elif kind == "bundle_context":
        path = root / "inputs" / source_case["bundle_id"] / "context.json"
    elif kind == "minute_raw":
        path = next((root / "history" / spec["intraday_id"] / "raw").iterdir())
    elif kind == "daily_receipt":
        path = next((root / "history" / spec["daily_id"] / "receipts").iterdir())
    elif kind == "actions_raw":
        path = next((root / "actions" / spec["actions_id"] / "raw").iterdir())
    else:
        shutil.rmtree(root / "actions" / spec["actions_id"])
        with pytest.raises(ValueError):
            load(source_case, root=root)
        return
    corrupted = path.read_bytes() + b" "
    path.write_bytes(corrupted)
    with pytest.raises(ValueError):
        load(source_case, root=root)
    assert path.read_bytes() == corrupted


def test_resealed_context_and_manifest_cannot_override_raw_source_derivation(source_case, tmp_path):
    root, _ = cloned(source_case, tmp_path)
    def forge(manifest, directory):
        payload = json.loads((directory / "context.json").read_bytes())
        payload["daily"]["rows"][-1]["close"] = 101
        payload["daily"]["source"]["data_sha256"] = data_hash(payload["daily"]["rows"])
        raw = inputs.fs._json(payload)
        (directory / "context.json").write_bytes(raw)
        manifest["context_sha256"] = inputs.fs._hash(raw)
    archive_id = rewrite_bundle(root, source_case["bundle_id"], forge)
    with pytest.raises(ValueError, match="CONTEXT_DERIVATION_MISMATCH"):
        load(source_case, root=root, archive_id=archive_id)


def test_repeat_publication_never_overwrites_existing_bundle(source_case):
    directory = source_case["root"] / "inputs" / source_case["bundle_id"]
    original = {path.name: (path.stat().st_ino, path.read_bytes()) for path in directory.iterdir()}
    with pytest.raises(ValueError, match="ALREADY_EXISTS"):
        inputs.publish_inputs(source_case["root"] / "inputs", **options(source_case))
    assert {path.name: (path.stat().st_ino, path.read_bytes()) for path in directory.iterdir()} == original
