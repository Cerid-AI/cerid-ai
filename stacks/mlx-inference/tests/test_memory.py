# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""MLX's memory budget and the heavy slot's fit rule, on fake readings, and the
host reading itself."""

from __future__ import annotations

import contextlib
import subprocess
import sys
import types

import pytest
import serve

GIB = serve.GIB
GPT_OSS = 59 * GIB
# The Studio with only the resident tiers loaded: MLX holds 18 GiB of its
# 150 GiB, the host has 168 GiB free + inactive, swap is quiet.
MLX = {"active": 17 * GIB, "cache": 1 * GIB, "limit": 150 * GIB}
HOST = {"available": 168 * GIB, "pressure": "normal", "swap_used_pct": 10.0, "swapout_gb_per_min": 0.0}


def shortfall(size=GPT_OSS, mlx=None, swapout_max=1, **host):
    return serve.heavy_shortfall(size, {**HOST, **host}, {**MLX, **(mlx or {})}, 8, 24, swapout_max)


# -- the heavy fit rule ----------------------------------------------------------


def test_a_heavy_model_fits_beside_the_resident_tiers():
    assert shortfall() is None


@pytest.mark.parametrize(
    ("mlx", "fits"),
    [
        ({"active": 83 * GIB, "cache": 0}, True),  # 83 + 59 + 8 = 150, exactly the limit
        ({"active": 83 * GIB, "cache": 1}, False),  # one byte over
        ({"active": 70 * GIB, "cache": 14 * GIB}, False),  # cached memory counts too
        ({"active": 170 * GIB, "cache": 0, "limit": 243 * GIB}, True),  # MLX's default limit let this in
        ({"active": None}, True),  # no reading: that check steps aside
        ({"limit": None}, True),
    ],
)
def test_mlx_side_active_plus_cache_plus_weights_plus_margin_within_the_limit(mlx, fits):
    assert (shortfall(mlx=mlx) is None) is fits


@pytest.mark.parametrize(
    ("available", "fits"),
    [
        (83 * GIB, True),  # 83 - 59 = 24, exactly the reserve
        (83 * GIB - 1, False),
        (200 * GIB, True),
        (None, True),
    ],
)
def test_host_side_free_plus_inactive_less_the_weights_keeps_the_reserve(available, fits):
    assert (shortfall(available=available) is None) is fits


def test_a_macos_host_with_full_but_idle_swap_files_admits():
    # What the Studio reads on 2026-10-23 after the swapping stopped: the swap
    # files stay 91% used, nothing is being swapped out, pressure is normal.
    probe = {"available": 216 * GIB, "pressure": "normal", "swap_used_pct": 91.0, "swapout_gb_per_min": 0.0}
    assert serve.heavy_shortfall(GPT_OSS, probe, MLX, 8, 24, 1) is None


@pytest.mark.parametrize(
    ("swapout", "pressure", "fits"),
    [
        (0.0, "normal", True),
        (1.0, "normal", True),  # at the line
        (1.01, "normal", False),
        (6.5, "normal", False),
        (None, "normal", True),  # not sampled yet
        (0.0, "warn", False),
        (0.0, "critical", False),
        (0.0, None, True),
    ],
)
def test_swap_out_rate_and_pressure(swapout, pressure, fits):
    assert (shortfall(swapout_gb_per_min=swapout, pressure=pressure) is None) is fits


def test_a_zero_swap_out_limit_turns_the_check_off():
    assert shortfall(swapout_gb_per_min=40.0, swapout_max=0) is None
    assert not serve.swapping_out(40.0, 0)
    assert serve.swapping_out(1.5, 1) and not serve.swapping_out(None, 1)


def test_shortfall_reports_every_reason_and_the_numbers():
    short = shortfall(
        mlx={"active": 120 * GIB, "cache": 10 * GIB}, available=70 * GIB, swapout_gb_per_min=3.5, pressure="warn"
    )
    assert short == {
        "reason": (
            "MLX holds 130.0 GiB; with 67.0 GiB more it would pass its 150.0 GiB limit; "
            "the host has 70.0 GiB free + inactive; the weights would leave 11.0 GiB, under the 24 GiB reserve; "
            "the host is swapping out 3.5 GiB a minute, over 1; memory pressure is warn"
        ),
        "need_gb": 67.0,
        "mlx_used_gb": 130.0,
        "mlx_limit_gb": 150.0,
        "available_gb": 70.0,
        "host_reserve_gb": 24,
        "swapout_gb_per_min": 3.5,
        "pressure": "warn",
    }


def test_deferred_message_names_the_reason():
    why = "memory pressure is warn"
    exc = serve.HeavyDeferred("gpt-oss-120b", {"reason": why})
    assert str(exc) == f"heavy deferred: memory (gpt-oss-120b: {why})"
    assert exc.payload == {"error": "heavy deferred: memory", "model": "gpt-oss-120b", "reason": why}


# -- the swap-out rate -------------------------------------------------------------


def test_swap_out_rate_over_the_window():
    rate = serve.SwapOutRate(read=lambda: None)
    assert rate.rate() is None
    rate.add(0.0, 10 * GIB)
    rate.add(2.0, 10 * GIB)
    assert rate.rate() is None  # under SWAP_SAMPLE_S apart
    rate.add(30.0, 12 * GIB)
    assert rate.rate() == 4.0  # 2 GiB in 30 s
    for t in range(35, 125, 5):
        rate.add(float(t), 12 * GIB)
    assert rate.rate() == 0.0  # the burst has left the 60 s window
    rate.add(125.0, None)  # an unread sample is skipped
    assert rate.rate() == 0.0


def test_swap_out_rate_keeps_one_sample_at_the_window_start():
    rate = serve.SwapOutRate(read=lambda: None)
    for t in range(0, 300, 5):
        rate.add(float(t), t * GIB // 60)  # 1 GiB a minute, steadily
    assert rate.rate() == 1.0
    assert 60 <= rate._samples[-1][0] - rate._samples[0][0] < 65


# -- the budget ------------------------------------------------------------------


def test_budget_defaults():
    assert serve.memory_budget({}) == {"limit": 150.0, "cache": 8.0, "wired": 110.0}


def test_budget_from_the_environment():
    env = {"CERID_MLX_MEMORY_LIMIT_GB": "96", "CERID_MLX_CACHE_LIMIT_GB": "0", "CERID_MLX_WIRED_LIMIT_GB": " 64.5 "}
    assert serve.memory_budget(env) == {"limit": 96.0, "cache": 0.0, "wired": 64.5}
    assert serve.memory_budget({"CERID_MLX_MEMORY_LIMIT_GB": ""})["limit"] == 150.0


@pytest.mark.parametrize(
    "env",
    [
        {"CERID_MLX_MEMORY_LIMIT_GB": "0"},
        {"CERID_MLX_MEMORY_LIMIT_GB": "lots"},
        {"CERID_MLX_CACHE_LIMIT_GB": "-1"},
        {"CERID_MLX_WIRED_LIMIT_GB": "nan"},
        {"CERID_MLX_WIRED_LIMIT_GB": "inf"},
    ],
)
def test_budget_rejects_bad_values(env):
    with pytest.raises(SystemExit, match=next(iter(env))):
        serve.memory_budget(env)


class FakeMx:
    """mlx.core as the budget sees it, recording every limit set."""

    def __init__(self, metal=True, default_limit=243.2 * GIB, recommended=222.7 * GIB):
        self.calls = []
        self.metal = types.SimpleNamespace(is_available=lambda: metal)
        self._default = int(default_limit)
        self._recommended = int(recommended)

    def get_memory_limit(self):
        return self._default

    def device_info(self):
        return {"max_recommended_working_set_size": self._recommended}

    def set_memory_limit(self, n):
        self.calls.append(("memory", n))

    def set_cache_limit(self, n):
        self.calls.append(("cache", n))

    def set_wired_limit(self, n):
        self.calls.append(("wired", n))


def test_startup_sets_the_three_limits():
    mx = FakeMx()
    applied = serve.apply_memory_budget(mx, {"limit": 150, "cache": 8, "wired": 110}, pinned=True)
    assert mx.calls == [("memory", 150 * GIB), ("cache", 8 * GIB), ("wired", 110 * GIB)]
    assert applied == {
        "limit": 150 * GIB, "cache": 8 * GIB, "wired": 110 * GIB,
        "default_limit": int(243.2 * GIB), "recommended": int(222.7 * GIB),
    }


def test_a_budget_only_lowers_what_mlx_allows():
    # A 64 GiB Mac: MLX's own default is below the budget, and so is the
    # recommended working set.
    mx = FakeMx(default_limit=48 * GIB, recommended=40 * GIB)
    serve.apply_memory_budget(mx, {"limit": 150, "cache": 64, "wired": 110}, pinned=True)
    assert mx.calls == [("memory", 48 * GIB), ("cache", 48 * GIB), ("wired", 40 * GIB)]


def test_without_the_pin_the_wired_limit_is_what_mlx_lm_resets_it_to():
    mx = FakeMx()
    applied = serve.apply_memory_budget(mx, {"limit": 150, "cache": 8, "wired": 110}, pinned=False)
    assert ("wired", int(222.7 * GIB)) in mx.calls and applied["wired"] == int(222.7 * GIB)


def test_without_metal_no_wired_limit_is_set():
    mx = FakeMx(metal=False)
    applied = serve.apply_memory_budget(mx, {"limit": 150, "cache": 8, "wired": 110}, pinned=True)
    assert [c[0] for c in mx.calls] == ["memory", "cache"] and applied["wired"] is None


def test_engine_start_pins_then_applies_and_logs(monkeypatch, capsys):
    mx = FakeMx()
    monkeypatch.setitem(sys.modules, "mlx", types.SimpleNamespace(core=mx))
    monkeypatch.setitem(sys.modules, "mlx.core", mx)
    monkeypatch.setattr(serve, "pin_wired_limit", lambda: None)
    engine = serve.Engine.__new__(serve.Engine)
    engine.budget = {"limit": 150.0, "cache": 8.0, "wired": 110.0}
    engine._apply_budget()
    assert mx.calls == [("memory", 150 * GIB), ("cache", 8 * GIB), ("wired", 110 * GIB)]
    assert engine.wired == 110 * GIB
    out = capsys.readouterr().out
    assert "memory budget: limit 150.0 GiB (MLX default 243.2 GiB), cache 8.0 GiB, wired 110.0 GiB" in out
    assert "wired limit pinned" in out


def test_engine_start_says_loudly_when_the_pin_is_refused(monkeypatch, capsys):
    mx = FakeMx()
    monkeypatch.setitem(sys.modules, "mlx", types.SimpleNamespace(core=mx))
    monkeypatch.setitem(sys.modules, "mlx.core", mx)
    monkeypatch.setattr(serve, "pin_wired_limit", lambda: "mlx-lm is 0.33.0, and the patch was read against 0.32.2")
    engine = serve.Engine.__new__(serve.Engine)
    engine.budget = {"limit": 150.0, "cache": 8.0, "wired": 110.0}
    engine._apply_budget()
    assert engine.wired == int(222.7 * GIB)
    assert "WARNING wired limit NOT pinned: mlx-lm is 0.33.0" in capsys.readouterr().out


# -- the pin on mlx-lm's wired_limit ---------------------------------------------


def maybe_set_recommended_wired_limit():
    return 0


@contextlib.contextmanager
def mlx_lm_wired_limit(model, streams=None):
    """The shape of mlx_lm 0.32.2's wired_limit."""
    old = maybe_set_recommended_wired_limit()  # noqa: F841
    yield


def fake_generate(wired_limit):
    module = types.ModuleType("mlx_lm.generate")
    exec("def stream_generate(model):\n    with wired_limit(model, []):\n        yield\n", module.__dict__)
    module.wired_limit = wired_limit
    return module


@pytest.fixture
def generate(monkeypatch):
    def install(wired_limit, version=serve.WIRED_PATCH_MLX_LM):
        module = fake_generate(wired_limit)
        monkeypatch.setitem(sys.modules, "mlx_lm.generate", module)
        monkeypatch.setitem(sys.modules, "mlx_lm", types.SimpleNamespace(generate=module))
        monkeypatch.setattr(serve, "_package_version", lambda name: version)
        return module

    return install


def test_pin_replaces_wired_limit_with_a_context_that_changes_nothing(generate):
    module = generate(mlx_lm_wired_limit)
    assert serve.pin_wired_limit() is None
    assert module.wired_limit.cerid_pinned
    with module.wired_limit(object(), None):
        pass
    assert serve.pin_wired_limit() is None  # a second call keeps it


def test_pin_refuses_another_mlx_lm_version(generate):
    original = mlx_lm_wired_limit
    module = generate(original, version="0.33.0")
    assert serve.pin_wired_limit() == "mlx-lm is 0.33.0, and the patch was read against 0.32.2"
    assert module.wired_limit is original


def test_pin_refuses_a_different_shape(generate):
    @contextlib.contextmanager
    def wired_limit(model, streams=None):
        yield

    module = generate(wired_limit)
    assert "changed shape" in serve.pin_wired_limit()
    assert module.wired_limit is wired_limit


# -- the host reading ----------------------------------------------------------


@pytest.mark.skipif(sys.platform != "darwin", reason="reads the macOS kernel")
def test_probe_reads_this_host():
    probe = serve.memory_probe()
    assert probe["pressure"] in ("normal", "warn", "critical")
    memsize = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, check=True).stdout)
    assert 0 < probe["available"] <= memsize
    usage = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True, check=True).stdout.split()
    total, used = float(usage[2].rstrip("M")), float(usage[5].rstrip("M"))
    want = 0.0 if total == 0 else 100 * used / total
    assert abs(probe["swap_used_pct"] - want) < 5  # swap moves between the two reads
    assert serve._swapout_bytes() >= 0
    assert probe["swapout_gb_per_min"] is None or probe["swapout_gb_per_min"] >= 0


@pytest.mark.skipif(sys.platform == "darwin", reason="the non-macOS path")
def test_probe_elsewhere_has_no_reading():
    assert serve.memory_probe() == {"available": None, "pressure": None, "swap_used_pct": None, "swapout_gb_per_min": None}
