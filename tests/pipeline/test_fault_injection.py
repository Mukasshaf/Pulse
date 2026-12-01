"""Fault injection tests covering ESP32 serial disconnect, corrupt packets, and signal faults."""
from __future__ import annotations

import csv
import json
import socket
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "src" / "pipeline"))
sys.path.insert(0, str(_ROOT / "src"))

from run_session import compute_session_verdict
from signal_quality import (
    assess_window,
    GSR_OK,
    GSR_INVALID_STEP,
    STREAM_OK,
    STREAM_RATE_WARN,
    STREAM_STALL,
)
from signal_quality_config import (
    T5_RECONNECT_TIMEOUT_S,
    T7_BRIDGE_NO_DATA_S,
    T8_RATE_STALL_LOW_HZ,
    VERDICT_REJECT_STREAM_LOST_S,
)
from src.game.sensor_bridge import SerialBridge
from src.hardware.serial_reader import (
    _validate_row,
    read_serial,
    OUTPUT_FIELDNAMES,
)

FS = 66.67
WINDOW_S = 5.0
N = int(FS * WINDOW_S)


class _FaultySerial:
    def __init__(self, sequence: list[bytes | Exception]) -> None:
        self.sequence = list(sequence)
        self.closed = False
        self.reset_count = 0

    def __enter__(self) -> _FaultySerial:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.closed = True

    def reset_input_buffer(self) -> None:
        self.reset_count += 1

    def readline(self) -> bytes:
        if not self.sequence:
            raise KeyboardInterrupt
        item = self.sequence.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


def _make_valid_row(idx: int, t_ms: int = 0) -> bytes:
    if t_ms == 0:
        t_ms = idx * 15
    return f"{idx},{t_ms},2048,1500,50,-100,16384\n".encode("ascii")


def _normal_acc(n: int = N) -> np.ndarray:
    acc = np.zeros((n, 3), dtype=np.int32)
    acc[:, 0] = 50
    acc[:, 1] = -100
    acc[:, 2] = 16384
    return acc


def _normal_ppg(n: int = N) -> np.ndarray:
    t = np.linspace(0, n / FS, n)
    return np.clip(60.0 * np.sin(2 * np.pi * 1.25 * t) + 2048, 1, 4094).astype(np.int32)


def test_F10_port_disconnect_and_reconnect(tmp_path: Path):
    import serial

    discard1 = [b"discard\n"] * 5
    valid1 = [_make_valid_row(i) for i in range(5)]
    run1 = discard1 + valid1 + [serial.SerialException("device disconnected / USB unplugged")]

    discard2 = [b"discard\n"] * 5
    valid2 = [_make_valid_row(i + 5) for i in range(10)]
    run2 = discard2 + valid2

    ports = [
        _FaultySerial(run1),
        _FaultySerial(run2),
    ]

    with patch("serial.Serial", side_effect=ports), \
         patch("time.sleep", return_value=None):
        csv_path = read_serial(
            port="MOCK_PORT",
            out_dir=str(tmp_path),
            duration=None,
            subject_id="F10",
        )

    assert csv_path.is_file()
    with open(csv_path, encoding="utf-8") as f:
        reader = list(csv.DictReader(f))
    assert len(reader) >= 10
    sample_indices = [int(r["sample_idx"]) for r in reader]
    assert 0 in sample_indices
    assert 14 in sample_indices

    events_path = tmp_path / "F10_stream_events.csv"
    assert events_path.is_file()
    with open(events_path, encoding="utf-8") as f:
        events = list(csv.DictReader(f))

    event_types = [e["event_type"] for e in events]
    assert "RECONNECT_START" in event_types, f"Expected RECONNECT_START, got {event_types}"
    assert "RECONNECT_SUCCESS" in event_types, f"Expected RECONNECT_SUCCESS, got {event_types}"


def test_F11_junk_lines_at_startup_discarded(tmp_path: Path):
    junk = [f"rst:0x1 (POWERON_RESET),boot:0x13 (SPI_FAST_FLASH_BOOT)_junk_{i}\n".encode("utf-8")
            for i in range(60)]
    valid = [_make_valid_row(i) for i in range(15)]
    mock_ser = _FaultySerial(junk + valid)

    with patch("serial.Serial", return_value=mock_ser), \
         patch("time.sleep", return_value=None):
        csv_path = read_serial(
            port="MOCK_PORT",
            out_dir=str(tmp_path),
            duration=None,
            subject_id="F11",
        )

    assert csv_path.is_file()
    with open(csv_path, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    assert len(rows) > 0
    for r in rows:
        assert int(r["pulse_raw"]) == 2048
        assert int(r["gsr_raw"]) == 1500
        assert int(r["acc_z"]) == 16384
        assert "rst" not in str(r.values())


def test_F12_recorder_stops_sending_udp_bridge_unavailable():
    bridge = SerialBridge(host="127.0.0.1", udp_port=5096)
    try:
        bridge._last_data_ts = time.monotonic() - (T7_BRIDGE_NO_DATA_S + 1.0)
        assert bridge.is_data_unavailable is True

        sample = bridge.get_latest_sample()
        assert sample is None
        variance = bridge.get_mpu_variance()
        assert variance is None or isinstance(variance, (int, float))
    finally:
        bridge.close()


def test_F13_repeated_or_backwards_sample_idx(tmp_path: Path):
    assert _validate_row("not,enough,fields") is None
    assert _validate_row("0,0,bad_pulse,1500,0,0,16000") is None

    discard = [b"discard\n"] * 5
    lines = [
        _make_valid_row(0, 0),
        _make_valid_row(1, 15),
        _make_valid_row(1, 30),
        _make_valid_row(0, 45),
        _make_valid_row(2, 60),
    ]
    mock_ser = _FaultySerial(discard + lines)

    with patch("serial.Serial", return_value=mock_ser), \
         patch("time.sleep", return_value=None):
        csv_path = read_serial(
            port="MOCK_PORT",
            out_dir=str(tmp_path),
            duration=None,
            subject_id="F13",
        )

    assert csv_path.is_file()
    with open(csv_path, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) > 0


def test_F14_sudden_gsr_step_detection():
    rng = np.random.default_rng(14)
    base = 500.0
    make_win = lambda m: np.clip(rng.normal(m, 10, N), 1, 4094).astype(np.int32)

    history = [make_win(base) for _ in range(4)]
    pulse = _normal_ppg()
    acc = _normal_acc()
    ts = np.array([1_700_000_000_000 + i * 15 for i in range(N)], dtype=np.int64)

    gsr_step = make_win(base * 1.5)
    res_step = assess_window(pulse, gsr_step, acc, ts, fs=FS, gsr_history=history)
    assert res_step.gsr == GSR_INVALID_STEP, (
        f"Expected INVALID_STEP for 50% jump, got {res_step.gsr}: {res_step.gsr_reason}"
    )

    gsr_gentle = make_win(base * 1.10)
    res_gentle = assess_window(pulse, gsr_gentle, acc, ts, fs=FS, gsr_history=history)
    assert res_gentle.gsr == GSR_OK, (
        f"Expected OK for 10% change, got {res_gentle.gsr}: {res_gentle.gsr_reason}"
    )


def test_F15_stream_stops_recorder_timeout(tmp_path: Path):
    import serial

    with patch("serial.Serial", side_effect=serial.SerialException("device disconnected / port dead")), \
         patch("src.hardware.serial_reader.T5_RECONNECT_TIMEOUT_S", 0.01), \
         patch("time.sleep", return_value=None):
        csv_path = read_serial(
            port="MOCK_PORT",
            out_dir=str(tmp_path),
            duration=None,
            subject_id="F15",
        )

    events_path = tmp_path / "F15_stream_events.csv"
    assert events_path.is_file()
    with open(events_path, encoding="utf-8") as f:
        events = list(csv.DictReader(f))
    event_types = [e["event_type"] for e in events]
    assert "STREAM_LOST" in event_types, f"Expected STREAM_LOST in events, got {event_types}"


def test_F15_verdict_rejected_when_stream_lost_gt_60s(tmp_path: Path):
    quality_json_path = _ROOT / "outputs" / "quality" / "S99_quality.json"
    if quality_json_path.exists():
        quality_json_path.unlink()

    gaps = [{"start_unix_ms": 1_700_000_000_000, "duration_s": 70.0}]
    results = {f"D{i}": {"scl_mean": 1.0} for i in range(1, 8)}

    verdict = compute_session_verdict(
        subject="S99",
        quality_log_path=None,
        gate_json_path=None,
        results=results,
        fast_baseline=False,
        recorder_restarts=1,
        gaps=gaps,
        game_exit_time=time.monotonic(),
    )

    assert verdict == "REJECTED"
    assert quality_json_path.is_file()

    with open(quality_json_path, encoding="utf-8") as f:
        qdata = json.load(f)

    assert qdata["verdict"] == "REJECTED"
    assert any("stream lost >60s" in limit for limit in qdata["verdict_limits"])
    assert qdata["subject"] == "S99"


def test_F08_stream_stall_under_30hz():
    pulse = _normal_ppg()
    gsr = np.full(N, 500, dtype=np.int32)
    acc = _normal_acc()
    ts = np.array([1_700_000_000_000 + i * 15 for i in range(N)], dtype=np.int64)

    result = assess_window(pulse, gsr, acc, ts, fs=FS, rows_per_sec=15.0)
    assert result.stream == STREAM_STALL, (
        f"Expected STREAM_STALL, got {result.stream}: {result.stream_reason}"
    )
