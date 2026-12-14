"""Historical boots must bind to their own verified context and chain prefix."""
from copy import deepcopy

import pytest

from backend.app.paper_profile import _noise_boot_binding
from backend.app.paper_runtime import _validate_noise_boot_records


def evidence():
    first = dict(inputs_archive_id="1" * 64, context_sha256="2" * 64, day="2026-10-26")
    second = dict(inputs_archive_id="3" * 64, context_sha256="4" * 64, day="2026-10-27")
    contexts = []
    for binding, head in ((first, "5" * 64), (second, "6" * 64)):
        at = binding["day"] + "T14:00:00+00:00"
        point = dict(context_sha256=binding["context_sha256"], head=head, count=1)
        contexts.append(dict(binding=binding, action_checkpoint=point,
            action_records=[dict(id=head, context_sha256=binding["context_sha256"],
                                 parent_id=None, evaluated_at=at)],
            prefix_checkpoint=dict(head=None, count=0), closed_at=None))
    seal = "2026-10-27T14:00:00+00:00"
    contexts[0]["closed_at"] = seal
    closed = dict(id="7" * 64, sealed_at=seal, from_binding=first, to_binding=second)
    catalog = dict(binding=second, contexts=contexts, close_records=[closed],
                   closed_sessions=dict(head=closed["id"], count=1))
    lifecycle = {}
    for index, context in enumerate(contexts):
        binding = context["binding"]
        boot = {**binding, "action_checkpoint": deepcopy(context["action_checkpoint"])}
        if index:
            boot["closed_sessions"] = deepcopy(catalog["closed_sessions"])
        lifecycle[str(index)] = dict(noise_boot=boot, initialized_at="2026-10-26T14:00:00+00:00",
            last_started_at=binding["day"] + "T14:00:01+00:00",
            last_clean_stop_at=binding["day"] + "T14:00:02+00:00")
    return catalog, lifecycle


def test_old_boot_remains_valid_after_context_rollover_without_rewriting_it():
    catalog, lifecycle = evidence()
    before = deepcopy(lifecycle)
    _validate_noise_boot_records({"schema_version": 2}, lifecycle, {}, catalog)
    assert lifecycle == before


def test_sealed_context_requires_each_started_boot_to_have_clean_evidence():
    catalog, lifecycle = evidence()
    old = lifecycle.pop("0")
    key = "b" * 32
    lifecycle[key + ":active"] = {**old, "phase": "ACTIVE"}
    lifecycle[key + ":clean"] = {**old, "phase": "CLEAN"}
    _validate_noise_boot_records({"schema_version": 2}, lifecycle, {}, catalog)
    del lifecycle[key + ":clean"]
    with pytest.raises(ValueError, match="PAPER_NOISE_BOOT_CLOSE_MISSING"):
        _validate_noise_boot_records({"schema_version": 2}, lifecycle, {}, catalog)


def test_current_active_boot_remains_readable_but_fatal_past_context_cannot_be_sealed():
    catalog, lifecycle = evidence()
    lifecycle["1"]["phase"] = "ACTIVE"
    _validate_noise_boot_records({"schema_version": 2}, lifecycle, {}, catalog)
    lifecycle["0"]["phase"] = "FATAL"
    with pytest.raises(ValueError, match="PAPER_NOISE_BOOT_CLOSE_MISSING"):
        _validate_noise_boot_records({"schema_version": 2}, lifecycle, {}, catalog)


@pytest.mark.parametrize("mutation", ["cross_action", "future_action", "missing_close",
    "wrong_close", "boot_before_seal", "old_boot_after_seal", "close_before_boot_stop"])
def test_boot_cannot_borrow_another_context_or_unobserved_checkpoint(mutation):
    catalog, lifecycle = evidence()
    if mutation == "cross_action":
        lifecycle["0"]["noise_boot"]["action_checkpoint"]["head"] = "6" * 64
    elif mutation == "future_action":
        catalog["contexts"][0]["action_records"][0]["evaluated_at"] = "2026-10-26T14:01:00+00:00"
    elif mutation == "missing_close":
        del lifecycle["1"]["noise_boot"]["closed_sessions"]
    elif mutation == "wrong_close":
        lifecycle["1"]["noise_boot"]["closed_sessions"]["head"] = "8" * 64
    elif mutation == "boot_before_seal":
        catalog["close_records"][0]["sealed_at"] = "2026-10-27T14:00:03+00:00"
    elif mutation == "old_boot_after_seal":
        lifecycle["0"]["last_started_at"] = "2026-10-27T14:00:01+00:00"
    else:
        catalog["contexts"][0]["closed_at"] = "2026-10-26T14:00:01+00:00"
    with pytest.raises(ValueError, match="PAPER_NOISE_BOOT_BINDING_INVALID"):
        _validate_noise_boot_records({"schema_version": 2}, lifecycle, {}, catalog)


@pytest.mark.parametrize("point", [None, {"head": None, "count": 0},
    {"head": "7" * 64, "count": True}, {"head": "7" * 64, "count": 513}])
def test_explicit_rollover_checkpoint_cannot_be_empty_or_ambiguous(point):
    _, lifecycle = evidence()
    value = lifecycle["1"]["noise_boot"]
    value["closed_sessions"] = point
    with pytest.raises(ValueError, match="PAPER_NOISE_BOOT_BINDING_INVALID"):
        _noise_boot_binding(value)
