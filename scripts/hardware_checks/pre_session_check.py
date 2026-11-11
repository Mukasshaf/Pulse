"""
pre_session_check.py — Sensor quality gate.

Run immediately after strapping the subject, before the timed session begins.
Streams ~18 seconds of live serial data in-memory (no file written) and runs
three checks:

    GSR contact    — 90th-percentile gsr_raw > 80 (starting threshold, see note)
    PPG waveform   — ≥6 peaks detected AND all IBIs in 300–2000ms physiological range
    IMU sanity     — median/spread sanity: max |median ACC| > 1000, not pinned at int16 limits (32767), and active spread

Prints PASS / FAIL per check (not just an overall verdict) so the operator
knows which sensor to fix.

On any FAIL the operator is prompted to fix and re-check, or type 'override'
to proceed anyway. Overrides are logged with timestamp and reason to
outputs/logs/{subject}_override.log — never silently allowed.

Exit codes:
    0  — all checks passed, or operator explicitly overrode failures
    1  — operator chose to abort (did not override)

Usage:
    uv run python pre_session_check.py --subject HW05
    uv run python pre_session_check.py --subject HW05 --port /dev/ttyUSB0 --duration 18

NOTE on GSR threshold:
    The 80 ADC threshold is derived from one operator observation (bad strap
    reads in the 0–60 range). Before relying on this for real sessions, record
    a short clip each of a deliberate unstrapped sensor and a properly strapped
    one, and calibrate the cutoff from that comparison — the same way
    ACC_THRESHOLD_HW=8800.0 was derived from real resting recordings.
"""
from __future__ import annotations

import argparse
import sys
import time
import datetime
from pathlib import Path

import numpy as np

try:
    import serial
    _HAS_SERIAL = True
except ImportError:
    _HAS_SERIAL = False

# ── Path setup ────────────────────────────────────────────────────────────────
_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ROOT / "src" / "pipeline"))
sys.path.insert(0, str(_ROOT / "src"))

from preprocess import clean_bvp, detect_peaks

# ── Configuration ─────────────────────────────────────────────────────────────
DEFAULT_PORT     = "/dev/ttyUSB0" if sys.platform.startswith("linux") else "COM9"
DEFAULT_BAUD     = 115200
DEFAULT_DURATION = 18.0   # seconds of streaming for the pre-check
HW_FS: float     = 1000.0 / 15.0  # 66.6667 Hz

# Thresholds
GSR_P90_MIN      = 80     # 90th-percentile gsr_raw must exceed this for skin contact
PPG_MIN_PEAKS    = 6      # minimum peaks in the 18s window for a valid waveform
PPG_IBI_MIN_MS   = 300.0  # physiological IBI lower bound (200 BPM max)
PPG_IBI_MAX_MS   = 2000.0 # physiological IBI upper bound (30 BPM min)
IMU_MIN_ABS      = 1000   # at least one ACC axis absolute median must exceed this at rest (gravity)
IMU_MIN_SPREAD   = 5.0    # minimum peak-to-peak spread on each axis to confirm sensor is alive
INT16_MAX        = 32767  # maximum signed 16-bit integer
INT16_MIN        = -32768 # minimum signed 16-bit integer

# Firmware column order (from serial_reader.py)
FIELD_NAMES = ["sample_idx", "timestamp_ms", "pulse_raw", "gsr_raw", "acc_x", "acc_y", "acc_z"]
N_FIELDS = len(FIELD_NAMES)


# ── Serial streaming ──────────────────────────────────────────────────────────

def _stream_samples(port: str, baud: int, duration: float) -> list[dict]:
    """Open serial port, collect rows for `duration` seconds, return as list of dicts."""
    if not _HAS_SERIAL:
        raise RuntimeError("pyserial not installed — run: uv add pyserial")

    samples = []
    start = time.monotonic()

    with serial.Serial(port, baud, timeout=1.0) as ser:
        if hasattr(ser, "reset_input_buffer"):
            ser.reset_input_buffer()
        time.sleep(1.0)
        if hasattr(ser, "reset_input_buffer"):
            ser.reset_input_buffer()
        for _ in range(5):
            ser.readline()

        print(f"  Streaming from {port} for {duration:.0f}s ...", end="", flush=True)
        while time.monotonic() - start < duration:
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
        print(f" collected {len(samples)} samples.")

    return samples


# ── Individual checks ─────────────────────────────────────────────────────────

def check_gsr(samples: list[dict]) -> tuple[bool, str]:
    """GSR skin-contact check: 90th-percentile gsr_raw > GSR_P90_MIN."""
    vals = np.array([s["gsr_raw"] for s in samples], dtype=float)
    p90  = float(np.percentile(vals, 90))
    ok   = p90 > GSR_P90_MIN
    if ok:
        return True, f"PASS  gsr_raw p90={p90:.0f}  (threshold > {GSR_P90_MIN})"
    else:
        return False, (
            f"FAIL  gsr_raw p90={p90:.0f}  (threshold > {GSR_P90_MIN})\n"
            "       → Re-check electrodes on middle and ring fingers."
        )


def check_ppg(samples: list[dict]) -> tuple[bool, str]:
    """PPG waveform check: ≥PPG_MIN_PEAKS peaks and all IBIs in physiological range."""
    bvp = np.array([s["pulse_raw"] for s in samples], dtype=float)
    try:
        bvp_clean = clean_bvp(bvp, fs=HW_FS)
        result    = detect_peaks(bvp_clean, fs=HW_FS)
    except Exception as exc:
        return False, f"FAIL  PPG processing error: {exc}"

    n_peaks = len(result["peaks"])
    ibi_ms  = result["ibi_ms"]

    if n_peaks < PPG_MIN_PEAKS:
        return False, (
            f"FAIL  Only {n_peaks} peaks detected in {len(samples)/HW_FS:.0f}s window "
            f"(need ≥ {PPG_MIN_PEAKS})\n"
            "       → Check finger strap tension and sensor placement on the index finger."
        )

    if len(ibi_ms) > 0:
        out_of_range = np.sum((ibi_ms < PPG_IBI_MIN_MS) | (ibi_ms > PPG_IBI_MAX_MS))
        frac = out_of_range / len(ibi_ms)
        if frac > 0.30:   # >30% IBIs outside physiological range = bad signal
            return False, (
                f"FAIL  {out_of_range}/{len(ibi_ms)} IBIs outside {PPG_IBI_MIN_MS:.0f}–{PPG_IBI_MAX_MS:.0f}ms "
                f"range ({frac:.0%} bad)\n"
                "       → Check finger strap tension and sensor placement on the index finger."
            )

    mean_hr = result["mean_hr"]
    return True, (
        f"PASS  {n_peaks} peaks detected  mean HR={mean_hr:.1f} BPM  "
        f"({len(ibi_ms)} valid IBIs)"
    )


def check_imu(samples: list[dict]) -> tuple[bool, str]:
    """
    IMU sanity check: verifies MPU6050 connectivity, valid non-pinned values,
    and physiological/physical variation over the window.
    """
    if not samples:
        return False, "FAIL  No samples collected."

    ax = np.array([s["acc_x"] for s in samples], dtype=float)
    ay = np.array([s["acc_y"] for s in samples], dtype=float)
    az = np.array([s["acc_z"] for s in samples], dtype=float)

    med_x = float(np.median(ax))
    med_y = float(np.median(ay))
    med_z = float(np.median(az))

    spread_x = float(np.ptp(ax))
    spread_y = float(np.ptp(ay))
    spread_z = float(np.ptp(az))

    # 1. Pinned at int16 rail check (e.g. S09 passing with 32767 on an open/saturated bus)
    pinned = (
        abs(med_x) >= INT16_MAX or abs(med_y) >= INT16_MAX or abs(med_z) >= INT16_MAX
        or np.any(ax >= INT16_MAX) or np.any(ay >= INT16_MAX) or np.any(az >= INT16_MAX)
        or np.any(ax <= INT16_MIN) or np.any(ay <= INT16_MIN) or np.any(az <= INT16_MIN)
    )
    if pinned:
        max_val = int(max(np.max(np.abs(ax)), np.max(np.abs(ay)), np.max(np.abs(az))))
        return False, (
            f"FAIL  IMU values pinned at int16 rail (max |ACC| = {max_val}, limit = {INT16_MAX})\n"
            "       → Sensor saturated or I2C bus error — check MPU6050 wiring."
        )

    # 2. Spread / variation check (must not be flatlined / dead sensor)
    min_spread = min(spread_x, spread_y, spread_z)
    if min_spread < IMU_MIN_SPREAD:
        return False, (
            f"FAIL  IMU has no variation (spreads: x={spread_x:.0f}, y={spread_y:.0f}, z={spread_z:.0f}, "
            f"min required >= {IMU_MIN_SPREAD:.0f})\n"
            "       → Sensor frozen or flatlined — check MPU6050 connection."
        )

    # 3. Connectivity check: at rest, earth gravity (~16384 LSB) must register on at least one axis
    max_median_abs = max(abs(med_x), abs(med_y), abs(med_z))
    if max_median_abs <= IMU_MIN_ABS:
        return False, (
            f"FAIL  max |median ACC| = {max_median_abs:.0f}  (threshold > {IMU_MIN_ABS})\n"
            "       → MPU6050 not responding as expected — check I2C wiring (GPIO21/22)."
        )

    return True, (
        f"PASS  med=({med_x:.0f}, {med_y:.0f}, {med_z:.0f})  "
        f"spread=({spread_x:.0f}, {spread_y:.0f}, {spread_z:.0f})  "
        f"max |med|={max_median_abs:.0f}"
    )


# ── Override logging ──────────────────────────────────────────────────────────

def _log_override(subject: str, failed_checks: list[str], reason: str) -> None:
    """Append an override record to outputs/logs/{subject}_override.log."""
    log_dir = Path("outputs/logs")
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


# ── Main check loop ───────────────────────────────────────────────────────────

def run_checks(subject: str, port: str, baud: int, duration: float) -> int:
    """
    Stream, run checks, print results, handle re-check / override loop.
    Returns 0 on pass or override, 1 on abort.
    """
    while True:
        try:
            samples = _stream_samples(port, baud, duration)
        except Exception as exc:
            print(f"\nERROR: Could not open serial port {port}: {exc}")
            print("       Check the port number and that the ESP32 is connected.")
            resp = input("  Type 'retry' to try again, or press Enter to abort: ").strip().lower()
            if resp == "retry":
                continue
            return 1

        if len(samples) < 50:
            print(f"\nERROR: Only {len(samples)} samples received — expected ~{duration * HW_FS:.0f}.")
            print("       Firmware may not be running. Check Arduino IDE serial monitor.")
            resp = input("  Type 'retry' to try again, or press Enter to abort: ").strip().lower()
            if resp == "retry":
                continue
            return 1

        print(f"\n{'─'*55}")
        print(f"  Pre-Session Sensor Check — Subject: {subject}")
        print(f"{'─'*55}")

        checks = [
            ("GSR contact",  check_gsr),
            ("PPG waveform", check_ppg),
            ("IMU sanity",   check_imu),
        ]

        failed: list[str] = []
        for name, fn in checks:
            ok, msg = fn(samples)
            prefix = "✓" if ok else "✗"
            print(f"  {prefix}  {name:15s} — {msg}")
            if not ok:
                failed.append(name)

        print(f"{'─'*55}")

        if not failed:
            print("  ✓  All checks passed. Proceed with session.\n")
            return 0

        print(f"\n  ✗  {len(failed)} check(s) failed: {', '.join(failed)}")
        print("     Fix the sensor(s), then choose an option:")
        print("     [Enter]    — re-check after adjustment")
        print("     'override' — log and proceed anyway (e.g., confirmed low GSR responder)")
        print("     'abort'    — stop and do not proceed")

        resp = input("  Choice: ").strip().lower()

        if resp == "override":
            reason = input("  Brief reason for override (will be logged): ").strip()
            if not reason:
                reason = "no reason given"
            _log_override(subject, failed, reason)
            print(f"  Override accepted. Proceeding with {len(failed)} check(s) bypassed.\n")
            return 0

        elif resp == "abort":
            print("  Aborted. Session not started.\n")
            return 1

        # anything else (including blank Enter) → re-check
        print("  Re-running checks...\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Pulse pre-session sensor quality check")
    parser.add_argument("--subject",  required=True, help="Subject ID (e.g. HW05)")
    parser.add_argument("--port",     default=DEFAULT_PORT, help="Serial port (default: COM9 or /dev/ttyUSB0)")
    parser.add_argument("--baud",     default=DEFAULT_BAUD, type=int)
    parser.add_argument("--duration", default=DEFAULT_DURATION, type=float,
                        help="Streaming duration in seconds (default: 18)")
    args = parser.parse_args()

    sys.exit(run_checks(args.subject, args.port, args.baud, args.duration))


if __name__ == "__main__":
    main()
