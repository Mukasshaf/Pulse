"""Fake ESP32 serial stream emulator generating synthetic PPG, GSR, and IMU CSV packets."""
from __future__ import annotations

import argparse
import csv
import math
import os
import sys
import time

_HAS_PTY = hasattr(os, "openpty")

if not _HAS_PTY:
    print(
        "ERROR: os.openpty() not available on this platform.\n"
        "fake_esp32.py requires Linux or WSL (Windows Subsystem for Linux).\n"
        "On Windows, run:  wsl python tools/fake_esp32.py [flags]",
        file=sys.stderr,
    )
    sys.exit(1)

HW_FS: float = 1000.0 / 15.0
ROW_INTERVAL_S: float = 1.0 / HW_FS
ADC_MAX: int = 4095
ACC_MAX: int = 32767

_PPG_AMP: int = 400
_PPG_NOISE_AMP: int = 5
_GSR_BASELINE: int = 2550
_GSR_FLAT_DEFAULT: int = 200
_ACC_GRAVITY: int = 2048
_TEMP_TYPICAL: int = 1024


def _ppg_clean(t: float) -> int:
    signal = _PPG_AMP * (0.6 * math.sin(2 * math.pi * 1.0 * t) +
                         0.3 * math.sin(2 * math.pi * 2.0 * t) +
                         0.1 * math.sin(2 * math.pi * 3.0 * t))
    return max(0, min(ADC_MAX, int(2048 + signal)))


def _ppg_noisy(t: float) -> int:
    import random
    return int(2048 + random.gauss(0, _PPG_NOISE_AMP))


def _gsr_live(t: float, baseline: int) -> int:
    drift = 80 * math.sin(2 * math.pi * 0.02 * t)
    scr = 0.0
    phase = (t % 20.0) / 20.0
    if phase < 0.3:
        scr = 300 * math.exp(-phase * 15)
    return max(0, min(ADC_MAX, int(baseline + drift + scr)))


def _acc_still(t: float) -> tuple[int, int, int]:
    import random
    jitter = lambda: int(random.gauss(0, 30))
    return jitter(), jitter(), _ACC_GRAVITY + jitter()


def _acc_motion(t: float) -> tuple[int, int, int]:
    return ACC_MAX, ACC_MAX, ACC_MAX


def _run(args: argparse.Namespace) -> None:
    master_fd, slave_fd = os.openpty()
    slave_name = os.ttyname(slave_fd)
    print(f"PTY: {slave_name}", flush=True)
    print(f"     Connect recorder/check with:  --port {slave_name}", flush=True)

    master = os.fdopen(master_fd, "wb", buffering=0)

    gsr_base = _GSR_FLAT_DEFAULT if args.gsr_flat is not None else _GSR_BASELINE
    if args.gsr_flat is not None:
        gsr_base = args.gsr_flat
        print(f"  [fault] GSR FLAT at {gsr_base}", flush=True)
    if args.gsr_dead:
        print("  [fault] GSR DEAD (stuck at 0)", flush=True)
    if args.gsr_rail:
        print(f"  [fault] GSR RAILED at {ADC_MAX}", flush=True)
    if args.ppg_noise:
        print("  [fault] PPG NOISE (below noise floor)", flush=True)
    if args.ppg_sat:
        print(f"  [fault] PPG SATURATED (railed at {ADC_MAX})", flush=True)
    if args.acc_rail:
        print("  [fault] ACC RAILED (motion artifact)", flush=True)
    if args.stall is not None:
        print(f"  [fault] STALL will trigger after 10s, lasting {args.stall}s", flush=True)
    if args.source:
        print(f"  [mode]  Replaying from {args.source}", flush=True)

    replay_rows: list[dict] | None = None
    replay_idx = 0
    if args.source:
        with open(args.source, newline="", encoding="utf-8") as f:
            replay_rows = list(csv.DictReader(f))
        if not replay_rows:
            print("ERROR: source CSV is empty", file=sys.stderr)
            sys.exit(1)

    t_start = time.monotonic()
    stall_done = False
    sample_num = 0
    normal_rows = int(10.0 * HW_FS)

    print(f"\nStreaming at {HW_FS:.1f} Hz — press Ctrl+C to stop.\n", flush=True)

    try:
        while True:
            now = time.monotonic()
            t = now - t_start

            if (args.stall is not None and not stall_done
                    and sample_num >= normal_rows):
                stall_done = True
                print(f"  [fault] STALL: pausing {args.stall}s at t={t:.1f}s", flush=True)
                time.sleep(args.stall)
                print(f"  [fault] STALL over — resuming", flush=True)
                now = time.monotonic()
                t = now - t_start

            if replay_rows is not None:
                row = replay_rows[replay_idx % len(replay_rows)]
                replay_idx += 1
                sample_idx   = int(row.get("sample_idx", sample_num))
                timestamp_ms = int(row.get("timestamp_ms", int(t * 1000)))
                pulse        = int(row.get("pulse_raw", 2048))
                gsr_val      = int(row.get("gsr_raw",   gsr_base))
                ax           = int(row.get("acc_x", 0))
                ay           = int(row.get("acc_y", 0))
                az           = int(row.get("acc_z", _ACC_GRAVITY))
            else:
                sample_idx   = sample_num
                timestamp_ms = int(t * 1000)

                if args.ppg_sat:
                    pulse = ADC_MAX
                elif args.ppg_noise:
                    pulse = _ppg_noisy(t)
                else:
                    pulse = _ppg_clean(t)

                if args.gsr_dead:
                    gsr_val = 0
                elif args.gsr_rail:
                    gsr_val = ADC_MAX
                elif args.gsr_flat is not None:
                    gsr_val = gsr_base
                else:
                    gsr_val = _gsr_live(t, gsr_base)

                if args.acc_rail:
                    ax, ay, az = _acc_motion(t)
                else:
                    ax, ay, az = _acc_still(t)

            line = f"{sample_idx},{timestamp_ms},{pulse},{gsr_val},{ax},{ay},{az}\n"
            try:
                master.write(line.encode("ascii"))
                master.flush()
            except OSError:
                print("\n  [pty] Slave closed — waiting for reconnect …", flush=True)
                time.sleep(0.5)

            sample_num += 1
            next_t = t_start + sample_num * ROW_INTERVAL_S
            sleep_s = next_t - time.monotonic()
            if sleep_s > 0:
                time.sleep(sleep_s)

    except KeyboardInterrupt:
        print(f"\n  Stopped after {sample_num} rows ({t:.1f}s).", flush=True)
    finally:
        try:
            master.close()
        except OSError:
            pass
        try:
            os.close(slave_fd)
        except OSError:
            pass


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Fake ESP32 serial emulator for PULSE guardrail testing (Linux/WSL only).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Usage")[1].split("NOTE")[0],
    )
    p.add_argument("--gsr-dead",  action="store_true",
                   help="GSR stuck at 0 (completely dead sensor)")
    p.add_argument("--gsr-flat",  type=int, metavar="N", nargs="?",
                   const=_GSR_FLAT_DEFAULT,
                   help=f"GSR flat at value N (default {_GSR_FLAT_DEFAULT}, faulty resting state)")
    p.add_argument("--gsr-rail",  action="store_true",
                   help="GSR railed at 4095 (saturated)")
    p.add_argument("--ppg-noise", action="store_true",
                   help="PPG replaced by white noise (amplitude < noise floor)")
    p.add_argument("--ppg-sat",   action="store_true",
                   help="PPG railed at 4095 (saturated)")
    p.add_argument("--acc-rail",  action="store_true",
                   help="ACC channels railed at 32767 (sustained motion)")
    p.add_argument("--stall",     type=float, metavar="SECONDS",
                   help="Stop emitting rows for SECONDS after 10s of normal data")
    p.add_argument("--source",    type=str, metavar="RAW_CSV",
                   help="Replay rows from an existing raw CSV at HW_FS rate")
    return p.parse_args()


if __name__ == "__main__":
    _run(_parse_args())
