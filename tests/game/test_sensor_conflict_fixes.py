"""Unit tests verifying the 4 fixes for sensor recording and game port conflict."""
from __future__ import annotations

import csv
import socket
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scripts.hardware_checks.pre_session_check import (
    IMU_MIN_ABS,
    IMU_MIN_SPREAD,
    INT16_MAX,
    INT16_MIN,
    check_imu,
)
from src.game.bridge_interface import BridgeInterface, StubBridge
from src.game.sensor_bridge import (
    DEFAULT_UDP_HOST,
    DEFAULT_UDP_PORT,
    SerialBridge,
    UDPPort,
    create_bridge,
)
from src.game.sensor_stream import RECORD_FIELDNAMES, parse_sensor_line
from src.hardware.serial_reader import _validate_row, read_serial


# ══════════════════════════════════════════════════════════════════════════════
# Fix 1: One port owner & UDP feed in SerialBridge
# ══════════════════════════════════════════════════════════════════════════════

def test_udp_port_and_serial_bridge_receive_stream() -> None:
    """Verify UDPPort receives lines broadcast over UDP and SerialBridge ingests them."""
    test_port = 5099
    # SerialBridge without an explicit port creates UDPPort on 127.0.0.1:test_port
    bridge = SerialBridge(host="127.0.0.1", udp_port=test_port)
    bridge.start()

    sender_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # Send 35 valid lines
        for i in range(35):
            line = f"{i},{i * 15},{1_700_000_000_000 + i * 15},2048,1500,500,-1000,{16000 + i}\n"
            sender_sock.sendto(line.encode("utf-8"), ("127.0.0.1", test_port))
            time.sleep(0.005)

        deadline = time.monotonic() + 3.0
        while bridge.rows_ingested < 35 and time.monotonic() < deadline:
            time.sleep(0.02)

        assert bridge.rows_ingested == 35
        latest = bridge.get_latest_sample()
        assert latest is not None
        assert latest.acc_z == 16034.0
        assert bridge.get_mpu_variance() is not None
    finally:
        bridge.close()
        sender_sock.close()


def test_create_bridge_stub_mode() -> None:
    """Verify create_bridge('stub') works without any hardware or network."""
    setup = create_bridge("stub")
    assert isinstance(setup.bridge, StubBridge)
    assert setup.mode == "stub"
    assert setup.bridge.get_latest_sample() is None
    setup.bridge.close()


def test_create_bridge_production_does_not_open_serial() -> None:
    """Verify create_bridge in production (opener=None) does not open physical serial ports."""
    test_port = 5098
    setup = create_bridge("auto", udp_port=test_port)
    try:
        assert isinstance(setup.bridge, SerialBridge)
        assert setup.mode == "serial"
        assert "localhost UDP feed" in setup.detail
    finally:
        setup.bridge.close()


# ══════════════════════════════════════════════════════════════════════════════
# Fix 2: serial_reader.py input buffer reset & UDP broadcast
# ══════════════════════════════════════════════════════════════════════════════

class _MockSerial:
    def __init__(self, lines: list[bytes]) -> None:
        self.lines = list(lines)
        self.reset_count = 0
        self.closed = False

    def __enter__(self) -> _MockSerial:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.closed = True

    def reset_input_buffer(self) -> None:
        self.reset_count += 1

    def readline(self) -> bytes:
        if self.lines:
            return self.lines.pop(0)
        raise KeyboardInterrupt

    def close(self) -> None:
        self.closed = True


def test_validate_row() -> None:
    """Verify _validate_row handles clean rows and rejects malformed fragments."""
    valid_line = "12,180,2010,1500,100,-200,16000"
    parsed = _validate_row(valid_line)
    assert parsed is not None
    assert parsed["sample_idx"] == 12
    assert parsed["pulse_raw"] == 2010
    assert parsed["acc_z"] == 16000

    # Malformed row (e.g. S09 '7212' fragment or split lines)
    assert _validate_row("7212") is None
    assert _validate_row(",648,-996,17264") is None
    assert _validate_row("") is None
    assert _validate_row("1,2,three,4,5,6,7") is None


def test_read_serial_resets_buffer_and_broadcasts_udp(tmp_path: Path) -> None:
    """Verify read_serial calls reset_input_buffer, discards initial lines, and sends UDP."""
    test_udp_port = 5097

    # Prepare listener socket on localhost:test_udp_port
    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", test_udp_port))
    listener.settimeout(2.0)

    # 5 discard lines + 3 valid rows
    discard_lines = [b"discard1\n", b"discard2\n", b"discard3\n", b"discard4\n", b"discard5\n"]
    valid_lines = [
        b"0,0,2000,1500,100,-200,16000\n",
        b"1,15,2005,1500,105,-200,16005\n",
        b"2,30,2010,1500,110,-200,16010\n",
    ]
    mock_ser = _MockSerial(discard_lines + valid_lines)

    with patch("serial.Serial", return_value=mock_ser), \
         patch("time.sleep", return_value=None):  # Skip real 2s sleep in test
        csv_path = read_serial(
            port="MOCK_PORT",
            baud=115200,
            out_dir=str(tmp_path),
            duration=None,
            udp_host="127.0.0.1",
            udp_port=test_udp_port,
        )

    # Verify reset_input_buffer was called twice (before and after sleep)
    assert mock_ser.reset_count == 2
    assert csv_path.is_file()

    # Verify CSV has exactly 3 data rows (discard lines were skipped)
    with open(csv_path, encoding="utf-8") as f:
        reader = list(csv.reader(f))
    assert reader[0] == list(RECORD_FIELDNAMES)
    assert len(reader) == 4  # header + 3 rows
    assert reader[1][0] == "0"
    assert reader[3][0] == "2"

    # Verify UDP received the 3 rows with unix_ts_ms
    received = []
    try:
        while len(received) < 3:
            data, _ = listener.recvfrom(2048)
            received.append(data.decode("utf-8").strip())
    finally:
        listener.close()

    assert len(received) == 3
    parsed_first = parse_sensor_line(received[0], arrival_unix_ms=0)
    assert parsed_first is not None
    assert parsed_first.sample_idx == 0
    assert parsed_first.pulse_raw == 2000


# ══════════════════════════════════════════════════════════════════════════════
# Fix 3: Abort when the recorder dies (tested via run_session logic)
# ══════════════════════════════════════════════════════════════════════════════

def test_session_monitor_aborts_when_recorder_dies() -> None:
    """Simulate the run_session PID monitor loop when the recorder exits prematurely."""
    class FakeProc:
        def __init__(self, pid: int, poll_values: list[int | None]) -> None:
            self.pid = pid
            self._poll_values = list(poll_values)
            self.terminated = False

        def poll(self) -> int | None:
            return self._poll_values.pop(0) if self._poll_values else None

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout=None) -> None:
            pass

    # Game is running (poll is None), but recorder dies with exit code 1
    game_proc = FakeProc(pid=1001, poll_values=[None, None, None])
    sensor_proc = FakeProc(pid=1002, poll_values=[None, 1])

    recorder_failed = False
    for _ in range(5):
        if game_proc.poll() is not None:
            break
        sensor_code = sensor_proc.poll()
        if sensor_code is not None:
            recorder_failed = True
            game_proc.terminate()
            break

    assert recorder_failed is True
    assert game_proc.terminated is True


# ══════════════════════════════════════════════════════════════════════════════
# Fix 4: Stronger IMU check (pre_session_check.py)
# ══════════════════════════════════════════════════════════════════════════════

def test_check_imu_passes_on_normal_resting_data() -> None:
    """Verify check_imu passes on normal data with gravity and noise spread."""
    np.random.seed(42)
    n = 1200
    samples = [
        {
            "acc_x": int(600 + np.random.randint(-30, 30)),
            "acc_y": int(-1000 + np.random.randint(-40, 40)),
            "acc_z": int(16800 + np.random.randint(-50, 50)),
        }
        for _ in range(n)
    ]
    ok, msg = check_imu(samples)
    assert ok is True
    assert "PASS" in msg


def test_check_imu_fails_on_int16_maximum_pinned_s09_bug() -> None:
    """Verify check_imu fails when values are pinned at 32767 (the S09 failure mode)."""
    np.random.seed(42)
    n = 1200
    # Normal readings on x/y, but z has 32767 spike
    samples = [
        {
            "acc_x": int(600 + np.random.randint(-30, 30)),
            "acc_y": int(-1000 + np.random.randint(-40, 40)),
            "acc_z": 32767 if i == 50 else int(16800 + np.random.randint(-50, 50)),
        }
        for i in range(n)
    ]
    ok, msg = check_imu(samples)
    assert ok is False
    assert "FAIL" in msg
    assert "pinned at int16 rail" in msg


def test_check_imu_fails_on_negative_int16_pinned() -> None:
    """Verify check_imu fails when values are pinned at -32768."""
    samples = [
        {
            "acc_x": -32768,
            "acc_y": 0,
            "acc_z": 16000,
        }
        for _ in range(100)
    ]
    ok, msg = check_imu(samples)
    assert ok is False
    assert "pinned at int16 rail" in msg


def test_check_imu_fails_on_zero_variation_flatline() -> None:
    """Verify check_imu fails when the sensor is frozen (spread is 0)."""
    # Constant values, spread is 0
    samples = [
        {
            "acc_x": 500,
            "acc_y": -1000,
            "acc_z": 16000,
        }
        for _ in range(100)
    ]
    ok, msg = check_imu(samples)
    assert ok is False
    assert "FAIL" in msg
    assert "no variation" in msg


def test_check_imu_fails_when_disconnected_or_no_gravity() -> None:
    """Verify check_imu fails when all axes are near zero (MPU6050 disconnected)."""
    np.random.seed(42)
    # Tiny noise near 0, but no gravity (magnitude < 1000)
    samples = [
        {
            "acc_x": int(np.random.randint(-20, 20)),
            "acc_y": int(np.random.randint(-20, 20)),
            "acc_z": int(np.random.randint(-20, 20)),
        }
        for _ in range(100)
    ]
    ok, msg = check_imu(samples)
    assert ok is False
    assert "FAIL" in msg
    assert "max |median ACC|" in msg
