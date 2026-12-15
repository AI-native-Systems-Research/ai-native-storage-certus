# SPDX-License-Identifier: Apache-2.0
"""compat's capability probes: CAPS comes from what the installed vLLM has,
with the version table only as the per-flag fallback. The probes themselves are
checked against real vLLM source by tests/real_vllm_check.py."""

from __future__ import annotations

import logging

import pytest

from certus_shmq_connector import compat


def test_every_flag_is_probed_or_listed_as_unprobed():
    assert set(compat.PROBES) | compat.UNPROBED == set(compat.FEATURES)
    assert not set(compat.PROBES) & compat.UNPROBED


def test_no_probing_uses_the_table(monkeypatch):
    monkeypatch.setattr(compat, "PROBES", {n: lambda: (_ for _ in ()).throw(AssertionError("probed"))
                                           for n in compat.PROBES})
    caps = compat.detect_caps((0, 35), probe=False)
    assert caps == compat.caps_for((0, 35))
    assert set(compat.CAPS_SOURCE.values()) == {"table-only"}


def test_fakes_and_version_override_do_not_probe(monkeypatch):
    # Unit tests run on fake vLLM modules with no distribution metadata.
    assert not compat._real_vllm_installed()
    monkeypatch.setattr(compat, "_real_vllm_installed", lambda: True)
    monkeypatch.setenv("CERTUS_VLLM_VERSION", "0.30")
    compat.detect_caps((0, 30))
    assert set(compat.CAPS_SOURCE.values()) == {"table-only"}


def _with_probes(monkeypatch, answers):
    probes = {n: (lambda: None) for n in compat.PROBES}
    for name, value in answers.items():
        probes[name] = value if callable(value) else (lambda v=value: v)
    monkeypatch.setattr(compat, "PROBES", probes)


def test_probe_answer_wins_over_the_table_and_is_logged(monkeypatch, caplog):
    # A release that keeps calling touch() although the table says it stopped at 0.31.
    _with_probes(monkeypatch, {"manager_touch_called": True, "store_trigger_kwarg": True})
    with caplog.at_level(logging.WARNING, logger=compat.__name__):
        caps = compat.detect_caps((0, 35), probe=True)
    assert caps.manager_touch_called is True
    assert caps.store_trigger_kwarg is True
    assert compat.CAPS_SOURCE["manager_touch_called"] == "probe"
    messages = [r.getMessage() for r in caplog.records]
    assert any("manager_touch_called probed True" in m and "table says False" in m for m in messages)
    assert not any("store_trigger_kwarg" in m for m in messages)  # agrees with the table


def test_unanswered_or_failing_probe_falls_back_to_the_table(monkeypatch):
    def broken():
        raise ImportError("module moved")

    _with_probes(monkeypatch, {"device_pointers_submit": broken})
    caps = compat.detect_caps((0, 34), probe=True)
    table = compat.caps_for((0, 34))
    assert caps.device_pointers_submit == table.device_pointers_submit
    assert compat.CAPS_SOURCE["device_pointers_submit"] == "table"
    assert all(compat.CAPS_SOURCE[n] == "table" for n in compat.UNPROBED)


@pytest.mark.parametrize("name", sorted(compat.UNPROBED))
def test_unprobed_flags_always_come_from_the_table(monkeypatch, name):
    _with_probes(monkeypatch, {})
    for v in ((0, 20), (0, 26), (0, 35)):
        assert getattr(compat.detect_caps(v, probe=True), name) == getattr(compat.caps_for(v), name)
