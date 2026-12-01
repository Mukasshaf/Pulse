"""Pre-session hardware sensor quality gate for PPG, GSR, and IMU telemetry."""
from __future__ import annotations

import argparse
import datetime
import json
import sys
import time
from pathlib import Path

import numpy as np

try:
    import serial
    _HAS_SERIAL = True
except ImportError:
    _HAS_SERIAL = False

_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ROOT / "src" / "pipeline"))
sys.path.insert(0, str(_ROOT / "src"))

from preprocess import clean_bvp, detect_peaks
from signal_quality import assess_gate, GSR_CONTACT_VERIFIED, GSR_CONTACT_UNVERIFIED, GSR_CONTACT_INVALID, PPG_CONTACT_VERIFIED
from signal_quality_config import (
    T2_STARTUP_DISCARD_S,
    T8_RATE_WARN_LOW_HZ,
    T8_RATE_WARN_HIGH_HZ,
    G6_CONTACT_ON_S,
    G6_CONTACT_AIR_S,
    G6_CONTACT_DROP_MIN,
    P1_SAT_FRAC,
    P2_AMP_MIN,
    P3_HR_GATE_LOW_BPM,
    P3_HR_GATE_HIGH_BPM,
    ACC_RAIL_VALUE,
    ACC_RAIL_VALUE_NEG,
    ACC_FLAT_SPREAD_MIN,
    IMU_GRAVITY_MIN,
)

INT16_MAX = ACC_RAIL_VALUE
INT16_MIN = ACC_RAIL_VALUE_NEG
IMU_MIN_SPREAD = ACC_FLAT_SPREAD_MIN
IMU_MIN_ABS = IMU_GRAVITY_MIN

DEFAULT_PORT = "/dev/ttyUSB0" if sys.platform.startswith("linux") else "COM9"
DEFAULT_BAUD = 115200
HW_FS: float = 1000.0 / 15.0

FIELD_NAMES = ["sample_idx", "timestamp_ms", "pulse_raw", "gsr_raw", "acc_x", "acc_y", "acc_z"]
N_FIELDS = len(FIELD_NAMES)


def _open_port(port: str, baud: int):
    if not _HAS_SERIAL:
        raise RuntimeError("pyserial not installed — run: uv add pyserial")
    ser = serial.Serial(port, baud, timeout=1.0)
    if hasattr(ser, "reset_input_buffer"):
        ser.reset_input_buffer()
    deadline = time.monotonic() + T2_STARTUP_DISCARD_S
    while time.monotonic() < deadline:
        ser.readline()
    if hasattr(ser, "reset_input_buffer"):
        ser.reset_input_buffer()
    return ser


def _collect_samples(ser, duration_s: float, prompt: str = "") -> list[dict]:
    if prompt:
        print(f"\n  {prompt}")
        print(f"  Collecting {duration_s:.0f}s of data...", end="", flush=True)

    samples: list[dict] = []
    deadline = time.monotonic() + duration_s

    while time.monotonic() < deadline:
        raw = ser.readline()
        if not raw:
            continue
        line = raw.decode("utf-8", errors="replace").strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(",")
        if len(parts) != N_FIELDS:
            continue
        try:
            row = {name: int(val) for name, val in zip(FIELD_NAMES, parts)}
            samples.append(row)
        except ValueError:
            continue

    if prompt:
        print(f" {len(samples)} samples collected.")
    return samples


def check_stream(samples: list[dict], duration_s: float) -> tuple[bool, str]:
    if not samples:
        return False, "FAIL  no samples received"

    rate = len(samples) / duration_s
    if rate < T8_RATE_WARN_LOW_HZ:
        return False, (
            f"FAIL  rate {rate:.1f} Hz < {T8_RATE_WARN_LOW_HZ:.0f} Hz — "
            "check firmware and USB connection"
        )
    if rate > T8_RATE_WARN_HIGH_HZ:
        return False, (
            f"FAIL  rate {rate:.1f} Hz > {T8_RATE_WARN_HIGH_HZ:.0f} Hz — unexpected"
        )

    gsr_arr = np.array([s["gsr_raw"] for s in samples], dtype=float)
    ppg_arr = np.array([s["pulse_raw"] for s in samples], dtype=float)
    gsr_rail = float(np.mean((gsr_arr <= 0) | (gsr_arr >= 4095)))
    ppg_rail = float(np.mean((ppg_arr <= 0) | (ppg_arr >= 4095)))

    if gsr_rail >= P1_SAT_FRAC:
        return False, f"FAIL  GSR rail fraction {gsr_rail:.1%} — check GSR module wiring"
    if ppg_rail >= P1_SAT_FRAC:
        return False, f"FAIL  PPG rail fraction {ppg_rail:.1%} — check PPG sensor"

    return True, f"PASS  {rate:.1f} Hz, {len(samples)} valid rows, no rails"


def check_imu(samples: list[dict]) -> tuple[bool, str]:
    if not samples:
        return False, "FAIL  no samples collected"

    ax = np.array([s["acc_x"] for s in samples], dtype=float)
    ay = np.array([s["acc_y"] for s in samples], dtype=float)
    az = np.array([s["acc_z"] for s in samples], dtype=float)

    for name, arr in [("x", ax), ("y", ay), ("z", az)]:
        if np.any(arr >= ACC_RAIL_VALUE) or np.any(arr <= ACC_RAIL_VALUE_NEG):
            return False, (
                f"FAIL  ACC-{name} pinned at int16 rail (±{ACC_RAIL_VALUE}) — "
                "check MPU6050 wiring (I2C bus error)"
            )

    for name, arr in [("x", ax), ("y", ay), ("z", az)]:
        spread = float(np.ptp(arr))
        if spread < ACC_FLAT_SPREAD_MIN:
            return False, (
                f"FAIL  ACC-{name} spread {spread:.1f} < {ACC_FLAT_SPREAD_MIN:.0f} "
                "(flatlined sensor, no variation — check MPU6050 connection)"
            )

    med_x = float(np.median(ax))
    med_y = float(np.median(ay))
    med_z = float(np.median(az))
    max_med = max(abs(med_x), abs(med_y), abs(med_z))
    if max_med <= IMU_GRAVITY_MIN:
        return False, (
            f"FAIL  max |median ACC| {max_med:.0f} ≤ {IMU_GRAVITY_MIN:.0f} — "
            "gravity not detected (check MPU6050 wiring GPIO21/22)"
        )

    spread_x, spread_y, spread_z = float(np.ptp(ax)), float(np.ptp(ay)), float(np.ptp(az))
    return True, (
        f"PASS  med=({med_x:.0f}, {med_y:.0f}, {med_z:.0f})  "
        f"spread=({spread_x:.0f}, {spread_y:.0f}, {spread_z:.0f})  "
        f"max|med|={max_med:.0f}"
    )


def check_ppg(samples: list[dict]) -> tuple[bool, str, float, float]:
    if not samples:
        return False, "FAIL  no samples collected", 0.0, float("nan")

    ppg_arr = np.array([s["pulse_raw"] for s in samples], dtype=float)

    sat_frac = float(np.mean((ppg_arr <= 0) | (ppg_arr >= 4095)))
    if sat_frac >= P1_SAT_FRAC:
        return False, (
            f"FAIL  PPG saturation {sat_frac:.1%} — reduce finger pressure or check sensor"
        ), 0.0, float("nan")

    try:
        bvp_clean = clean_bvp(ppg_arr, fs=HW_FS)
        amp = float(np.percentile(np.abs(bvp_clean), 95) - np.percentile(np.abs(bvp_clean), 5))
    except Exception as exc:
        return False, f"FAIL  PPG processing error: {exc}", 0.0, float("nan")

    if amp < P2_AMP_MIN:
        return False, (
            f"FAIL  PPG amplitude {amp:.1f} < {P2_AMP_MIN:.0f} — "
            "re-press finger firmly on sensor"
        ), amp, float("nan")

    try:
        peaks_result = detect_peaks(bvp_clean, fs=HW_FS)
        mean_hr = peaks_result.get("mean_hr", float("nan"))
    except Exception as exc:
        return False, f"FAIL  PPG peak detection error: {exc}", amp, float("nan")

    if np.isnan(mean_hr):
        return False, (
            f"FAIL  could not detect heart rate — re-press finger on sensor"
        ), amp, float("nan")

    if mean_hr < P3_HR_GATE_LOW_BPM or mean_hr > P3_HR_GATE_HIGH_BPM:
        return False, (
            f"FAIL  HR {mean_hr:.1f} BPM outside gate range "
            f"[{P3_HR_GATE_LOW_BPM:.0f}–{P3_HR_GATE_HIGH_BPM:.0f}] — "
            "check sensor placement"
        ), amp, mean_hr

    return True, (
        f"PASS  amplitude {amp:.1f}  HR {mean_hr:.1f} BPM"
    ), amp, mean_hr


def _log_override(subject: str, failed_checks: list[str], reason: str) -> None:
    log_dir = _ROOT / "outputs" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{subject}_override.log"
    ts = datetime.datetime.now().isoformat(timespec="seconds")
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(
            f"[{ts}] OVERRIDE — subject={subject}\n"
            f"  Failed checks: {', '.join(failed_checks)}\n"
            f"  Operator reason: {reason}\n\n"
        )
    print(f"  Override logged -> {log_path}")


def _write_gate_json(subject: str, result: dict) -> Path:
    gate_dir = _ROOT / "outputs" / "quality"
    gate_dir.mkdir(parents=True, exist_ok=True)
    gate_path = gate_dir / f"{subject}_gate.json"
    with open(gate_path, "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2)
    return gate_path


def run_checks(subject: str, port: str, baud: int) -> int:
    ppg_override_used = False

    while True:
        print(f"\n{'─'*58}")
        print(f"  Pre-Session Sensor Check — Subject: {subject}")
        print(f"  Port: {port}  Baud: {baud}")
        print(f"{'─'*58}")

        try:
            ser = _open_port(port, baud)
        except Exception as exc:
            print(f"\n  ERROR: Could not open {port}: {exc}")
            resp = input("  [R]etry  [A]bort: ").strip().lower()
            if resp == "r":
                continue
            return 1

        gate_result = {
            "gsr_contact": "UNVERIFIED",
            "ppg_contact": "INVALID",
            "acc_ok": False,
            "stream_ok": False,
            "contact_drop_pct": 0.0,
            "gsr_air_median": 0.0,
            "gsr_on_median": 0.0,
            "ppg_amplitude": 0.0,
            "ppg_hr": float("nan"),
            "override_reason": "",
            "overridden": False,
        }

        failed: list[str] = []
        results_table: list[tuple[bool, str, str]] = []

        with ser:
            print("\n  Step 1/4: Stream check (5s)")
            stream_samples = _collect_samples(ser, 5.0)
            stream_ok, stream_msg = check_stream(stream_samples, 5.0)
            results_table.append((stream_ok, "Stream", stream_msg))
            gate_result["stream_ok"] = stream_ok
            if not stream_ok:
                failed.append("Stream")

            print("  Step 2/4: IMU check")
            imu_ok, imu_msg = check_imu(stream_samples)
            results_table.append((imu_ok, "IMU", imu_msg))
            gate_result["acc_ok"] = imu_ok
            if not imu_ok:
                failed.append("IMU")

            ppg_samples = _collect_samples(
                ser, 15.0,
                prompt="Place your finger on the PPG sensor and hold still"
            )
            ppg_ok, ppg_msg, ppg_amp, ppg_hr = check_ppg(ppg_samples)
            results_table.append((ppg_ok, "PPG", ppg_msg))
            gate_result["ppg_amplitude"] = round(ppg_amp, 1)
            gate_result["ppg_hr"] = round(ppg_hr, 1) if not (isinstance(ppg_hr, float) and ppg_hr != ppg_hr) else None
            if ppg_ok:
                gate_result["ppg_contact"] = "VERIFIED"
            if not ppg_ok:
                failed.append("PPG")

            on_samples_list = _collect_samples(
                ser, G6_CONTACT_ON_S,
                prompt=f"Place BOTH fingers on the electrode pads and hold still ({G6_CONTACT_ON_S:.0f}s)"
            )
            air_samples_list = _collect_samples(
                ser, G6_CONTACT_AIR_S,
                prompt=f"Lift fingers — pads in AIR, don't touch anything ({G6_CONTACT_AIR_S:.0f}s)"
            )
            print("\n  Put fingers back on the same spot — this is the settle period.")
            _collect_samples(ser, 5.0)

        on_arr  = np.array([s["gsr_raw"] for s in on_samples_list], dtype=np.int32)  if on_samples_list else np.array([], dtype=np.int32)
        air_arr = np.array([s["gsr_raw"] for s in air_samples_list], dtype=np.int32) if air_samples_list else np.array([], dtype=np.int32)
        ppg_arr = np.array([s["pulse_raw"] for s in ppg_samples], dtype=np.int32)    if ppg_samples else np.array([], dtype=np.int32)
        acc_arr = np.column_stack([
            [s["acc_x"] for s in stream_samples],
            [s["acc_y"] for s in stream_samples],
            [s["acc_z"] for s in stream_samples],
        ]).astype(np.int32) if stream_samples else np.zeros((0, 3), dtype=np.int32)

        gate = assess_gate(on_arr, air_arr, ppg_arr, acc_arr, fs=HW_FS)
        gate_result["gsr_contact"]     = gate.gsr_contact
        gate_result["contact_drop_pct"] = round(gate.contact_drop_pct, 3)
        gate_result["gsr_air_median"]  = round(gate.gsr_air_median, 1)
        gate_result["gsr_on_median"]   = round(gate.gsr_on_median, 1)

        gsr_symbol = "✓" if gate.gsr_contact == GSR_CONTACT_VERIFIED else "✗"
        gsr_state_str = gate.gsr_contact
        gsr_msg = f"{gsr_state_str}  {gate.gsr_reason}"
        gsr_ok = (gate.gsr_contact == GSR_CONTACT_VERIFIED)
        results_table.append((gsr_ok, "GSR contact", gsr_msg))
        if not gsr_ok:
            failed.append("GSR contact")

        print(f"\n{'─'*58}")
        print(f"  Results")
        print(f"{'─'*58}")
        for ok, name, msg in results_table:
            sym = "✓" if ok else "✗"
            print(f"  {sym}  {name:<15}  {msg}")
        print(f"{'─'*58}")

        if not failed:
            print("\n  ✓  All checks passed. Ready to begin session.\n")
            _write_gate_json(subject, gate_result)
            return 0

        print(f"\n  ✗  {len(failed)} check(s) failed: {', '.join(failed)}")
        print()
        print("  Operator options:")
        print("  [R] Retry the check from the beginning")

        can_proceed = False
        only_gsr_failed = all(f == "GSR contact" for f in failed)
        ppg_failed = "PPG" in failed

        if only_gsr_failed or (ppg_failed and not ppg_override_used):
            print("  [P] Proceed degraded — log reason and continue with caveats")
            can_proceed = True

        print("  [A] Abort session")
        print()

        resp = input("  Choice [R/P/A]: ").strip().lower()

        if resp == "r":
            print("\n  Re-running checks...\n")
            continue
        elif resp == "p" and can_proceed:
            if ppg_failed:
                ppg_override_used = True

            reason = input("  Brief reason for proceeding (will be logged): ").strip()
            if not reason:
                reason = "no reason given"

            _log_override(subject, failed, reason)
            gate_result["override_reason"] = reason
            gate_result["overridden"] = True
            _write_gate_json(subject, gate_result)

            print(f"\n  Proceeding with caveats: {', '.join(failed)}")
            if "GSR contact" in failed:
                print("  ⚠  GSR contact UNVERIFIED — verdict capped at ACCEPTED WITH LIMITS")
                print("     Charts will be watermarked GSR UNVERIFIED")
            if ppg_failed:
                print("  ⚠  PPG check failed — session data may be unreliable")
            print()
            return 0
        elif resp == "a":
            print("\n  Aborted. Session not started.\n")
            return 1

        else:
            print("  Invalid choice — retrying checks...\n")
            continue


def main() -> None:
    parser = argparse.ArgumentParser(description="Pulse pre-session sensor quality gate")
    parser.add_argument("--subject", required=True, help="Subject ID (e.g. S10)")
    parser.add_argument("--port",    default=DEFAULT_PORT, help="Serial port")
    parser.add_argument("--baud",    default=DEFAULT_BAUD, type=int)
    args = parser.parse_args()

    sys.exit(run_checks(args.subject, args.port, args.baud))


if __name__ == "__main__":
    main()
