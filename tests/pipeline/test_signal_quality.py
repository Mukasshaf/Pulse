"""Unit tests for signal_quality.py rules and signal_quality_config.py guardrails."""
from __future__ import annotations

import sys
import os
from pathlib import Path

import numpy as np
import pytest

_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ROOT / "src" / "pipeline"))

from signal_quality import (
    assess_window,
    assess_gate,
    gsr_contact_drop,
    is_feature_window_valid,
    GSR_OK, GSR_DRIFT_WARN, GSR_INVALID_RAIL, GSR_INVALID_DEAD,
    GSR_INVALID_FLAT, GSR_INVALID_STEP, GSR_NO_DATA,
    PPG_OK, PPG_INVALID_SAT, PPG_INVALID_NO_PULSE, PPG_INVALID_HR, PPG_NO_DATA,
    ACC_OK, ACC_INVALID_RAIL, ACC_INVALID_FLAT,
    STREAM_OK, STREAM_RATE_WARN, STREAM_STALL,
    GSR_CONTACT_VERIFIED, GSR_CONTACT_UNVERIFIED, GSR_CONTACT_INVALID,
    PPG_CONTACT_VERIFIED, PPG_CONTACT_INVALID,
)
from signal_quality_config import (
    G1_RAIL_FRAC, G2_DEAD_MEDIAN, G3_FLAT_SD_MIN,
    P1_SAT_FRAC, P2_AMP_MIN,
    ACC_RAIL_VALUE, ACC_FLAT_SPREAD_MIN,
    T8_RATE_WARN_LOW_HZ, T8_RATE_STALL_LOW_HZ,
    G6_CONTACT_DROP_MIN,
    FORBIDDEN_REPORT_WORDS,
)

FS = 66.67
WINDOW_S = 5.0
N = int(FS * WINDOW_S)


def _normal_gsr(n: int = N, mean: float = 500.0, noise: float = 15.0) -> np.ndarray:
    rng = np.random.default_rng(42)
    return np.clip(rng.normal(mean, noise, n), 1, 4094).astype(np.int32)


def _normal_ppg(n: int = N, amplitude: float = 60.0, noise: float = 3.0) -> np.ndarray:
    t = np.linspace(0, n / FS, n)
    signal = amplitude * np.sin(2 * np.pi * 1.25 * t) + 2048
    rng = np.random.default_rng(42)
    signal += rng.normal(0, noise, n)
    return np.clip(signal, 1, 4094).astype(np.int32)


def _normal_acc(n: int = N) -> np.ndarray:
    rng = np.random.default_rng(42)
    acc = np.zeros((n, 3), dtype=np.int32)
    acc[:, 0] = rng.integers(-50, 50, n)
    acc[:, 1] = rng.integers(-50, 50, n)
    acc[:, 2] = rng.integers(16200, 16400, n)
    return acc


def _timestamps(n: int = N, fs: float = FS) -> np.ndarray:
    start_ms = 1_700_000_000_000
    dt_ms = int(1000 / fs)
    return np.array([start_ms + i * dt_ms for i in range(n)], dtype=np.int64)


def test_F01_normal_signal_all_ok():
    pulse = _normal_ppg()
    gsr = _normal_gsr()
    acc = _normal_acc()
    ts = _timestamps()

    result = assess_window(pulse, gsr, acc, ts, fs=FS, rows_per_sec=66.5)

    assert result.stream == STREAM_OK, f"stream={result.stream}: {result.stream_reason}"
    assert result.acc == ACC_OK, f"acc={result.acc}: {result.acc_reason}"
    assert result.gsr not in (GSR_INVALID_RAIL, GSR_INVALID_DEAD), (
        f"gsr={result.gsr}: {result.gsr_reason}"
    )


def test_F02_gsr_all_zero():
    pulse = _normal_ppg()
    gsr = np.zeros(N, dtype=np.int32)
    acc = _normal_acc()
    ts = _timestamps()

    result = assess_window(pulse, gsr, acc, ts, fs=FS)
    assert result.gsr == GSR_INVALID_DEAD, f"expected INVALID_DEAD, got {result.gsr}: {result.gsr_reason}"


def test_F03_gsr_flat():
    rng = np.random.default_rng(1)
    make_flat = lambda: np.clip(rng.normal(208, 1.2, N), 1, 4094).astype(np.int32)

    history = [make_flat() for _ in range(3)]
    gsr = make_flat()

    pulse = _normal_ppg()
    acc = _normal_acc()
    ts = _timestamps()

    result = assess_window(pulse, gsr, acc, ts, fs=FS, gsr_history=history)
    assert result.gsr == GSR_INVALID_FLAT, (
        f"expected INVALID_FLAT, got {result.gsr}: {result.gsr_reason}"
    )


def test_F04_gsr_rail():
    pulse = _normal_ppg()
    gsr = np.full(N, 4095, dtype=np.int32)
    acc = _normal_acc()
    ts = _timestamps()

    result = assess_window(pulse, gsr, acc, ts, fs=FS)
    assert result.gsr == GSR_INVALID_RAIL, (
        f"expected INVALID_RAIL, got {result.gsr}: {result.gsr_reason}"
    )


def test_F05_ppg_noise():
    rng = np.random.default_rng(2)
    pulse = np.clip(rng.normal(2048, 1, N), 0, 4095).astype(np.int32)
    gsr = _normal_gsr()
    acc = _normal_acc()
    ts = _timestamps()

    result = assess_window(pulse, gsr, acc, ts, fs=FS)
    assert result.ppg == PPG_INVALID_NO_PULSE, (
        f"expected INVALID_NO_PULSE, got {result.ppg}: {result.ppg_reason}"
    )


def test_F06_ppg_sat():
    pulse = np.full(N, 4095, dtype=np.int32)
    gsr = _normal_gsr()
    acc = _normal_acc()
    ts = _timestamps()

    result = assess_window(pulse, gsr, acc, ts, fs=FS)
    assert result.ppg == PPG_INVALID_SAT, (
        f"expected INVALID_SAT, got {result.ppg}: {result.ppg_reason}"
    )


def test_F07_acc_rail():
    pulse = _normal_ppg()
    gsr = _normal_gsr()
    acc = np.full((N, 3), 32767, dtype=np.int32)
    ts = _timestamps()

    result = assess_window(pulse, gsr, acc, ts, fs=FS)
    assert result.acc == ACC_INVALID_RAIL, (
        f"expected INVALID_RAIL, got {result.acc}: {result.acc_reason}"
    )
    assert result.motion_unverified, "expected motion_unverified=True when ACC rail"


def test_F14_gsr_sudden_step():
    rng = np.random.default_rng(3)
    base_level = 400.0
    make_stable = lambda level: np.clip(
        rng.normal(level, 10, N), 1, 4094
    ).astype(np.int32)

    history = [make_stable(base_level) for _ in range(4)]
    new_level = base_level * 1.5
    gsr = make_stable(new_level)

    pulse = _normal_ppg()
    acc = _normal_acc()
    ts = _timestamps()

    result = assess_window(pulse, gsr, acc, ts, fs=FS, gsr_history=history)
    assert result.gsr == GSR_INVALID_STEP, (
        f"expected INVALID_STEP, got {result.gsr}: {result.gsr_reason}"
    )


def test_acc_flat():
    pulse = _normal_ppg()
    gsr = _normal_gsr()
    acc = _normal_acc()
    acc[:, 2] = 16000
    ts = _timestamps()

    result = assess_window(pulse, gsr, acc, ts, fs=FS)
    assert result.acc == ACC_INVALID_FLAT, (
        f"expected INVALID_FLAT, got {result.acc}: {result.acc_reason}"
    )


def test_stream_rate_warn_low():
    pulse = _normal_ppg()
    gsr = _normal_gsr()
    acc = _normal_acc()
    ts = _timestamps()

    result = assess_window(pulse, gsr, acc, ts, fs=FS, rows_per_sec=55.0)
    assert result.stream == STREAM_RATE_WARN, (
        f"expected RATE_WARN, got {result.stream}: {result.stream_reason}"
    )


def test_stream_stall():
    pulse = _normal_ppg()
    gsr = _normal_gsr()
    acc = _normal_acc()
    ts = _timestamps()

    result = assess_window(pulse, gsr, acc, ts, fs=FS, rows_per_sec=20.0)
    assert result.stream == STREAM_STALL, (
        f"expected STALL, got {result.stream}: {result.stream_reason}"
    )


def test_gate_gsr_verified():
    rng = np.random.default_rng(4)
    air = np.clip(rng.normal(2550, 5, int(FS * 10)), 1, 4094).astype(np.int32)
    on = np.clip(rng.normal(700, 20, int(FS * 10)), 1, 4094).astype(np.int32)
    ppg = _normal_ppg()
    acc = _normal_acc()

    result = assess_gate(on, air, ppg, acc, fs=FS)
    assert result.gsr_contact == GSR_CONTACT_VERIFIED, (
        f"expected VERIFIED, got {result.gsr_contact}: {result.gsr_reason}"
    )
    assert result.contact_drop_pct >= G6_CONTACT_DROP_MIN


def test_gate_gsr_unverified():
    rng = np.random.default_rng(5)
    air = np.clip(rng.normal(204, 15, int(FS * 10)), 1, 4094).astype(np.int32)
    on = np.clip(rng.normal(172, 5, int(FS * 10)), 1, 4094).astype(np.int32)
    ppg = _normal_ppg()
    acc = _normal_acc()

    result = assess_gate(on, air, ppg, acc, fs=FS)
    assert result.gsr_contact == GSR_CONTACT_UNVERIFIED, (
        f"expected UNVERIFIED, got {result.gsr_contact}: {result.gsr_reason}"
    )


def test_gate_gsr_dead():
    on = np.zeros(int(FS * 10), dtype=np.int32)
    air = np.zeros(int(FS * 10), dtype=np.int32)
    ppg = _normal_ppg()
    acc = _normal_acc()

    result = assess_gate(on, air, ppg, acc, fs=FS)
    assert result.gsr_contact == GSR_CONTACT_INVALID, (
        f"expected INVALID, got {result.gsr_contact}: {result.gsr_reason}"
    )


def test_contact_drop_good_state():
    drop = gsr_contact_drop(2550, 700)
    assert drop > 0.70, f"expected >70% drop, got {drop:.1%}"


def test_contact_drop_faulty_state():
    drop = gsr_contact_drop(204, 172)
    assert drop < G6_CONTACT_DROP_MIN, f"expected <30% drop, got {drop:.1%}"


def test_contact_drop_zero_air():
    assert gsr_contact_drop(0, 100) == 0.0
    assert gsr_contact_drop(-5, 100) == 0.0


def test_feature_window_valid():
    gsr_labels = [GSR_OK] * 8 + [GSR_DRIFT_WARN] * 2
    ppg_labels = [PPG_OK] * 10
    gsr_v, ppg_v = is_feature_window_valid(gsr_labels, ppg_labels, 0.80, 0.80)
    assert gsr_v
    assert ppg_v


def test_feature_window_invalid_gsr():
    gsr_labels = [GSR_OK] * 5 + [GSR_INVALID_FLAT] * 5
    ppg_labels = [PPG_OK] * 10
    gsr_v, ppg_v = is_feature_window_valid(gsr_labels, ppg_labels, 0.80, 0.80)
    assert not gsr_v
    assert ppg_v


def test_feature_window_drift_warn_counts_as_ok():
    gsr_labels = [GSR_DRIFT_WARN] * 10
    ppg_labels = [PPG_OK] * 10
    gsr_v, ppg_v = is_feature_window_valid(gsr_labels, ppg_labels, 0.80, 0.80)
    assert gsr_v, "DRIFT_WARN should count as valid for GSR features"


def test_no_forbidden_words_in_report_code():
    files_to_scan = [
        _ROOT / "scripts" / "analysis" / "per_subject_features.py",
        _ROOT / "run_session.py",
    ]
    violations = []
    for filepath in files_to_scan:
        if not filepath.exists():
            continue
        text = filepath.read_text(encoding="utf-8", errors="replace").lower()
        for word in FORBIDDEN_REPORT_WORDS:
            lines = filepath.read_text(encoding="utf-8", errors="replace").splitlines()
            for lineno, line in enumerate(lines, 1):
                line_lower = line.lower()
                if word in line_lower:
                    if any(skip in line_lower for skip in ("forbidden", "g7", "polarity", "not use")):
                        continue
                    violations.append(f"{filepath.name}:{lineno}: '{word}' in: {line.strip()!r}")

    assert not violations, (
        "G7 violation — forbidden polarity words found in report code:\n"
        + "\n".join(violations)
    )


def test_no_threshold_constants_outside_config():
    config_path = _ROOT / "src" / "pipeline" / "signal_quality_config.py"
    config_text = config_path.read_text(encoding="utf-8")

    import re
    config_names = re.findall(r"^([A-Z][A-Z0-9_]+)\s*:", config_text, re.MULTILINE)

    scan_dirs = [
        _ROOT / "src" / "pipeline",
        _ROOT / "src" / "hardware",
        _ROOT / "scripts" / "hardware_checks",
        _ROOT / "scripts" / "analysis",
    ]
    skip_files = {"signal_quality_config.py", "signal_quality.py"}

    violations = []
    for scan_dir in scan_dirs:
        if not scan_dir.exists():
            continue
        for py_file in scan_dir.glob("*.py"):
            if py_file.name in skip_files:
                continue
            text = py_file.read_text(encoding="utf-8", errors="replace")
            for name in config_names:
                pattern = rf"^{re.escape(name)}\s*[:=]\s*[\d\.\-]"
                if re.search(pattern, text, re.MULTILINE):
                    violations.append(f"{py_file.name}: defines '{name}' (should only be in signal_quality_config.py)")

    assert not violations, (
        "Threshold constants defined outside signal_quality_config.py:\n"
        + "\n".join(violations)
    )


def test_empty_gsr_returns_no_data():
    result = assess_window(
        pulse=_normal_ppg(),
        gsr=np.array([], dtype=np.int32),
        acc_xyz=_normal_acc(),
        timestamps_ms=_timestamps(),
        fs=FS,
    )
    assert result.gsr == GSR_NO_DATA


def test_empty_ppg_returns_no_data():
    result = assess_window(
        pulse=np.array([], dtype=np.int32),
        gsr=_normal_gsr(),
        acc_xyz=_normal_acc(),
        timestamps_ms=_timestamps(),
        fs=FS,
    )
    assert result.ppg == PPG_NO_DATA
