"""Per-subject session orchestrator: pre-check, serial capture, game launch, alignment, and reporting."""
from __future__ import annotations

import argparse
import csv as csv_module
import datetime
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

_ROOT = Path(__file__).parent
sys.path.insert(0, str(_ROOT / "scripts" / "analysis"))
sys.path.insert(0, str(_ROOT / "src" / "pipeline"))
sys.path.insert(0, str(_ROOT / "src"))

from per_subject_features import (
    extract_domain_features,
    save_domain_features_csv,
    plot_subject_radar,
    DOMAIN_IDS,
    PRIMARY_FEATURE,
)

from signal_quality_config import (
    RESERVED_ID_RANGE_START,
    RESERVED_ID_RANGE_END,
    RETIRED_IDS,
    QUALITY_LOG_INTERVAL_S,
    VERDICT_ACCEPT_PPG_OK_FRAC,
    VERDICT_ACCEPT_DOMAINS_MIN,
    VERDICT_LIMITS_PPG_OK_FRAC,
    VERDICT_LIMITS_DOMAINS_MIN,
    VERDICT_REJECT_STREAM_LOST_S,
    T3_STALL_WARN_S,
    T4_STALL_LOST_S,
    S1_WINDOW_OK_FRAC_GSR,
    S1_WINDOW_OK_FRAC_PPG,
)

DEFAULT_PORT     = "/dev/ttyUSB0" if sys.platform.startswith("linux") else "COM9"
DEFAULT_BAUD     = 115200
DEFAULT_UDP_PORT = 5087
SUBJECT_COLORS   = [
    "#d62728", "#1f77b4", "#2ca02c", "#ff7f0e", "#9467bd",
    "#8c564b", "#e377c2", "#7f7f7f", "#bcbd22", "#17becf",
]


def _check_subject_id(subject: str) -> None:
    if subject.upper() in [r.upper() for r in RETIRED_IDS]:
        print(f"\n[ERROR] Subject ID '{subject}' is retired and cannot be used.")
        print(f"        Retired IDs: {', '.join(RETIRED_IDS)}")
        sys.exit(1)

    m = re.match(r"^S(\d+)$", subject, re.IGNORECASE)
    if m:
        num = int(m.group(1))
        if RESERVED_ID_RANGE_START <= num <= RESERVED_ID_RANGE_END:
            print(
                f"  NOTE: '{subject}' is a reserved rehearsal ID (S{RESERVED_ID_RANGE_START}–"
                f"S{RESERVED_ID_RANGE_END}). Session data will NOT count as a real subject.\n"
            )

    existing: list[str] = []
    for d in [_ROOT / "outputs" / "game_logs", _ROOT / "outputs" / "raw"]:
        if d.exists():
            matches = list(d.glob(f"{subject}_*")) + list(d.glob(f"{subject.upper()}_*"))
            existing.extend(str(p) for p in matches)
    report_dir = _ROOT / "outputs" / "reports" / subject
    if report_dir.exists():
        existing.append(str(report_dir))

    if existing:
        print(f"\n[ERROR] Subject '{subject}' already has session outputs:")
        for p in sorted(set(existing)):
            print(f"  {p}")
        print("\n  Use a new subject ID or delete the existing outputs first.")
        sys.exit(1)


def _uv_run(*args: str) -> list[str]:
    return [sys.executable] + list(args)


def _stop_process(proc: subprocess.Popen, name: str, timeout: float = 8.0) -> None:
    if proc.poll() is not None:
        return

    print(f"  Stopping {name} ...", end="", flush=True)
    try:
        proc.terminate()
    except Exception:
        pass

    try:
        proc.wait(timeout=timeout)
        print(" done.")
    except subprocess.TimeoutExpired:
        print(" timed out — force killing.")
        try:
            proc.kill()
            proc.wait(timeout=3.0)
        except (subprocess.TimeoutExpired, KeyboardInterrupt, OSError):
            pass
    except (KeyboardInterrupt, OSError):
        pass


def _monitor_thread(
    subject: str,
    raw_csv: Path,
    quality_log_path: Path,
    gsr_contact: str,
    stop_event: threading.Event,
) -> None:
    try:
        from signal_quality import assess_window
    except ImportError:
        return

    quality_log_path.parent.mkdir(parents=True, exist_ok=True)

    last_log_t = time.monotonic()
    session_start = time.monotonic()
    gsr_history: list[np.ndarray] = []
    ppg_amplitudes: list[float] = []
    total_seen = 0
    rows_in_rate_window = 0
    rate_window_start = time.monotonic()
    rows_per_sec: float | None = None
    last_row_wall = time.monotonic()

    with open(quality_log_path, "w", newline="", encoding="utf-8") as qlog:
        qwriter = csv_module.writer(qlog)
        qwriter.writerow(["t_start_unix_ms", "gsr", "gsr_reason", "ppg", "ppg_reason", "acc", "stream"])
        qlog.flush()

        while not stop_event.is_set():
            stop_event.wait(timeout=1.0)

            try:
                if not raw_csv.exists():
                    continue

                with open(raw_csv, "rb") as f:
                    f.seek(0, 2)
                    size = f.tell()
                    f.seek(max(0, size - 25600))
                    tail = f.read().decode("utf-8", errors="replace")

                data_lines = [
                    ln for ln in tail.splitlines()
                    if ln and not ln.startswith("sample_idx")
                ]
                if not data_lines:
                    continue

                pulse_v, gsr_v, ax_v, ay_v, az_v, ts_v = [], [], [], [], [], []
                for ln in data_lines[-400:]:
                    parts = ln.split(",")
                    if len(parts) != 8:
                        continue
                    try:
                        pulse_v.append(int(parts[3]))
                        gsr_v.append(int(parts[4]))
                        ax_v.append(int(parts[5]))
                        ay_v.append(int(parts[6]))
                        az_v.append(int(parts[7]))
                        ts_v.append(int(parts[2]))
                    except (ValueError, IndexError):
                        continue

                if len(pulse_v) < 10:
                    continue

                n_new = len(pulse_v)
                if n_new > total_seen:
                    added = n_new - total_seen
                    rows_in_rate_window += added
                    total_seen = n_new
                    last_row_wall = time.monotonic()

                now = time.monotonic()
                window_elapsed = now - rate_window_start
                if window_elapsed >= 5.0:
                    rows_per_sec = rows_in_rate_window / window_elapsed
                    rows_in_rate_window = 0
                    rate_window_start = now

                pulse  = np.array(pulse_v, dtype=np.int32)
                gsr    = np.array(gsr_v,   dtype=np.int32)
                acc    = np.column_stack([
                    np.array(ax_v, dtype=np.int32),
                    np.array(ay_v, dtype=np.int32),
                    np.array(az_v, dtype=np.int32),
                ])
                ts     = np.array(ts_v, dtype=np.int64)

                wq = assess_window(
                    pulse, gsr, acc, ts,
                    fs=66.67,
                    gsr_history=gsr_history[-3:] if gsr_history else None,
                    recent_ppg_amplitudes=ppg_amplitudes[-3:] if ppg_amplitudes else None,
                    rows_per_sec=rows_per_sec,
                )

                gsr_history.append(gsr)
                if len(gsr_history) > 10:
                    gsr_history.pop(0)

                elapsed_s = now - session_start
                h = int(elapsed_s // 3600)
                m = int((elapsed_s % 3600) // 60)
                s = int(elapsed_s % 60)
                t_str = f"{h:02d}:{m:02d}:{s:02d}"
                secs_since_row = now - last_row_wall
                gsr_level = int(np.median(gsr)) if len(gsr) > 0 else 0
                gsr_banner = "UNVERIFIED" if gsr_contact != "VERIFIED" else wq.gsr
                rate_str = f"{rows_per_sec:.1f} Hz" if rows_per_sec is not None else "—"

                print(f"\n{'─'*60}")
                print(f"PULSE SESSION HEALTH   subject={subject}   t={t_str}")
                print(f"STREAM  {wq.stream:<13}  {rate_str:<8}  rows {total_seen:<6}  last {secs_since_row:.2f}s ago")
                print(f"PPG     {wq.ppg:<13}  {wq.ppg_reason}")
                print(f"GSR     {gsr_banner:<13}  level {gsr_level}   {wq.gsr_reason}")
                print(f"IMU     {wq.acc:<13}  {wq.acc_reason}")
                print(f"{'─'*60}", flush=True)

                if now - last_log_t >= QUALITY_LOG_INTERVAL_S:
                    now_ms = int(time.time() * 1000)
                    qwriter.writerow([
                        now_ms,
                        wq.gsr, wq.gsr_reason,
                        wq.ppg, wq.ppg_reason,
                        wq.acc,
                        wq.stream,
                    ])
                    qlog.flush()
                    last_log_t = now

            except Exception:
                pass


def compute_session_verdict(
    subject:           str,
    quality_log_path:  Path | None,
    gate_json_path:    Path | None,
    results:           dict,
    fast_baseline:     bool,
    recorder_restarts: int,
    gaps:              list,
    game_exit_time:    float,
) -> str:
    gsr_contact    = "UNVERIFIED"
    ppg_contact    = "INVALID"
    contact_drop   = 0.0
    override_reason = ""

    if gate_json_path and gate_json_path.exists():
        with open(gate_json_path) as f:
            gate = json.load(f)
        gsr_contact    = gate.get("gsr_contact", "UNVERIFIED")
        ppg_contact    = gate.get("ppg_contact", "INVALID")
        contact_drop   = gate.get("contact_drop_pct", 0.0)
        override_reason = gate.get("override_reason", "")

    pct_ok_gsr = pct_ok_ppg = pct_ok_acc = 0.0
    if quality_log_path and quality_log_path.exists():
        gsr_states, ppg_states, acc_states = [], [], []
        with open(quality_log_path, newline="", encoding="utf-8") as f:
            for row in csv_module.DictReader(f):
                gsr_states.append(row.get("gsr", ""))
                ppg_states.append(row.get("ppg", ""))
                acc_states.append(row.get("acc", ""))
        if gsr_states:
            pct_ok_gsr = sum(1 for s in gsr_states if s in ("OK", "DRIFT_WARN")) / len(gsr_states)
        if ppg_states:
            pct_ok_ppg = sum(1 for s in ppg_states if s == "OK") / len(ppg_states)
        if acc_states:
            pct_ok_acc = sum(1 for s in acc_states if s == "OK") / len(acc_states)

    valid_domains = sum(1 for v in results.values() if v is not None) if results else 0

    stream_lost_long = any(
        g.get("duration_s", 0) > VERDICT_REJECT_STREAM_LOST_S for g in gaps
    )

    verdict_limits: list[str] = []
    if gsr_contact != "VERIFIED":
        verdict_limits.append(f"GSR {gsr_contact}")

    if (
        stream_lost_long
        or valid_domains < VERDICT_LIMITS_DOMAINS_MIN
        or pct_ok_ppg < VERDICT_LIMITS_PPG_OK_FRAC
    ):
        verdict = "REJECTED"
    elif (
        gsr_contact == "VERIFIED"
        and pct_ok_ppg >= VERDICT_ACCEPT_PPG_OK_FRAC
        and valid_domains >= VERDICT_ACCEPT_DOMAINS_MIN
        and not fast_baseline
    ):
        verdict = "ACCEPTED"
    else:
        verdict = "ACCEPTED WITH LIMITS"
        if pct_ok_ppg < VERDICT_ACCEPT_PPG_OK_FRAC:
            verdict_limits.append(f"PPG OK {pct_ok_ppg:.0%}")
        if valid_domains < VERDICT_ACCEPT_DOMAINS_MIN:
            verdict_limits.append(f"only {valid_domains}/7 domains")
        if fast_baseline:
            verdict_limits.append("FAST BASELINE")

    if stream_lost_long:
        verdict_limits.append("stream lost >60s")

    quality_dir = _ROOT / "outputs" / "quality"
    quality_dir.mkdir(parents=True, exist_ok=True)
    quality_json_path = quality_dir / f"{subject}_quality.json"

    quality_data = {
        "subject":           subject,
        "verdict":           verdict,
        "verdict_limits":    verdict_limits,
        "gsr_contact":       gsr_contact,
        "ppg_contact":       ppg_contact,
        "fast_baseline":     fast_baseline,
        "override_reason":   override_reason,
        "pct_ok_gsr":        round(pct_ok_gsr, 3),
        "pct_ok_ppg":        round(pct_ok_ppg, 3),
        "pct_ok_acc":        round(pct_ok_acc, 3),
        "recorder_restarts": recorder_restarts,
        "gaps":              gaps,
        "gate_contact_drop_pct": round(contact_drop, 3),
        "valid_domains":     valid_domains,
        "baseline_windows":  None,
    }

    with open(quality_json_path, "w", encoding="utf-8") as f:
        json.dump(quality_data, f, indent=2)

    elapsed_since_game = time.monotonic() - game_exit_time
    print(f"\n{'='*62}")
    print(f"  SESSION VERDICT: {verdict}")
    if verdict_limits:
        print(f"  Limits: {', '.join(verdict_limits)}")
    print(f"  Valid domains : {valid_domains}/7")
    print(f"  PPG OK        : {pct_ok_ppg:.0%}  |  GSR OK: {pct_ok_gsr:.0%}")
    print(f"  Post-process  : {elapsed_since_game:.1f}s since game exit")
    print(f"  Quality report: {quality_json_path}")
    print(f"{'='*62}\n")

    return verdict


def _open_report(report_dir: Path) -> None:
    try:
        if sys.platform.startswith("linux"):
            result = subprocess.run(
                ["wslpath", "-w", str(report_dir)],
                capture_output=True, text=True, timeout=3,
            )
            if result.returncode == 0:
                subprocess.Popen(["explorer.exe", result.stdout.strip()])
        elif sys.platform == "win32":
            subprocess.Popen(["explorer", str(report_dir)])
    except Exception:
        pass


def step_pre_check(subject: str, port: str, baud: int) -> bool:
    print("\n── Step 1: Pre-Session Sensor Check ──────────────────────")
    cmd = _uv_run(
        str(_ROOT / "scripts" / "hardware_checks" / "pre_session_check.py"),
        "--subject", subject,
        "--port", port,
        "--baud", str(baud),
    )
    result = subprocess.run(cmd, cwd=str(_ROOT))
    return result.returncode == 0


def step_launch_capture(
    subject: str,
    port: str,
    baud: int,
    ts: str,
    udp_port: int = DEFAULT_UDP_PORT,
) -> tuple[subprocess.Popen, Path]:
    raw_dir = _ROOT / "outputs" / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_csv = raw_dir / f"{subject}_raw_{ts}.csv"

    cmd = _uv_run(
        "-m", "src.hardware.serial_reader",
        "--port", port,
        "--baud", str(baud),
        "--out-dir", str(raw_dir),
        "--udp-port", str(udp_port),
        "--subject-id", subject,
    )
    proc = subprocess.Popen(cmd, cwd=str(_ROOT))
    print(f"  Serial capture started (PID {proc.pid})")
    print(f"  Writing to: {raw_csv}")
    print(f"  Broadcasting live samples over localhost UDP {udp_port}")
    time.sleep(1.0)
    return proc, raw_csv


def step_launch_game(
    subject: str,
    fast_baseline: bool,
    fullscreen: bool,
    udp_port: int = DEFAULT_UDP_PORT,
) -> subprocess.Popen:
    cmd = _uv_run(
        "-m", "src.game.main",
        "--subject", subject,
        "--bridge-udp-port", str(udp_port),
    )
    if fast_baseline:
        cmd.append("--fast-baseline")
    if not fullscreen:
        cmd.append("--no-fullscreen")

    proc = subprocess.Popen(cmd, cwd=str(_ROOT))
    print(f"  Game engine started  (PID {proc.pid})")
    return proc


def step_align(subject: str, sensor_csv: Path) -> Path:
    print("\n── Step 3: Aligning Sensor + Game Logs ──────────────────")
    aligned_dir = _ROOT / "outputs" / "aligned"
    aligned_csv = aligned_dir / f"{subject}_aligned.csv"

    if not sensor_csv.exists():
        raw_dir = _ROOT / "outputs" / "raw"
        candidates = sorted(
            raw_dir.glob(f"{subject}_raw_*.csv"),
            key=lambda p: p.stat().st_mtime
        )
        if candidates:
            sensor_csv = candidates[-1]
            print(f"  Using most recent raw CSV: {sensor_csv.name}")
        else:
            raise FileNotFoundError(f"No raw sensor CSV found for {subject} in {raw_dir}")

    game_logs_dir = _ROOT / "outputs" / "game_logs"
    subject_dirs = sorted(
        [d for d in game_logs_dir.glob(f"{subject}_*") if d.is_dir()],
        key=lambda d: d.stat().st_mtime,
        reverse=True,
    )
    events_csv = None
    for d in subject_dirs:
        candidate = d / "events.csv"
        if candidate.exists():
            events_csv = candidate
            print(f"  Using events CSV: {events_csv.relative_to(_ROOT)}")
            break

    if events_csv is None:
        raise FileNotFoundError(
            f"No events.csv found for subject '{subject}' under {game_logs_dir}.\n"
            f"       Expected pattern: outputs/game_logs/{subject}_{{timestamp}}/events.csv"
        )

    cmd = _uv_run(
        str(_ROOT / "src" / "align_signals.py"),
        "--sensor-csv", str(sensor_csv),
        "--events-csv",  str(events_csv),
        "--output-csv",  str(aligned_csv),
    )
    result = subprocess.run(cmd, cwd=str(_ROOT))
    if result.returncode != 0:
        raise RuntimeError("align_signals.py failed — see output above.")

    print(f"  Aligned CSV: {aligned_csv}")
    return aligned_csv


def step_extract_features(subject: str, aligned_csv: Path, quality_log_path: Path | None) -> dict:
    print("\n── Step 4: Domain Feature Extraction ────────────────────")
    results = extract_domain_features(
        subject,
        aligned_csv,
        quality_log_csv=quality_log_path,
    )
    out_csv = _ROOT / "outputs" / "features" / "domain" / f"{subject}_domain_features.csv"
    save_domain_features_csv(results, subject, out_csv)
    return results


def step_generate_report(subject: str, results: dict, quality_json_path: Path | None) -> Path:
    print("\n── Step 5: Generating Report ─────────────────────────────")
    report_dir = _ROOT / "outputs" / "reports" / subject
    report_dir.mkdir(parents=True, exist_ok=True)

    quality_data: dict = {}
    if quality_json_path and quality_json_path.exists():
        with open(quality_json_path) as f:
            quality_data = json.load(f)

    valid_count = sum(1 for v in results.values() if v is not None) if results else 0
    radar_out = report_dir / f"{subject}_radar.png"

    if valid_count < 4:
        print(f"  S3: Only {valid_count}/7 valid domains — radar chart skipped.")
        print("  Insufficient valid data — see summary for domain table.")
    elif results:
        plot_subject_radar(
            subject, results, radar_out,
            color=SUBJECT_COLORS[0],
            quality_data=quality_data,
        )
    else:
        print("  WARNING: No results to plot — radar chart skipped.")

    summary_path = report_dir / f"{subject}_summary.md"
    _write_summary_md(subject, results, summary_path, quality_data)
    print(f"  Summary MD: {summary_path}")

    return report_dir


def _write_summary_md(
    subject: str,
    results: dict,
    out_path: Path,
    quality_data: dict,
) -> None:
    ts       = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    verdict  = quality_data.get("verdict", "UNKNOWN")
    gsr_contact  = quality_data.get("gsr_contact", "UNVERIFIED")
    fast_baseline = quality_data.get("fast_baseline", False)
    pct_ok_ppg = quality_data.get("pct_ok_ppg", None)
    pct_ok_gsr = quality_data.get("pct_ok_gsr", None)

    lines = [f"# {subject} — Session Report"]

    lines += [f"", f"## Verdict: {verdict}"]
    if quality_data.get("verdict_limits"):
        lines.append(f"**Limits:** {', '.join(quality_data['verdict_limits'])}")

    if fast_baseline:
        lines += [
            "",
            "> [!WARNING]",
            "> **FAST BASELINE — normalization skipped.** Values are in raw ADC units.",
            "> This report cannot be directly compared to normalized sessions.",
        ]

    if gsr_contact != "VERIFIED":
        lines += [
            "",
            "> [!CAUTION]",
            f"> **GSR {gsr_contact}** — contact test did not pass the 30% drop threshold.",
            "> GSR-derived features are present but cannot be validated.",
            "> The verdict is capped at ACCEPTED WITH LIMITS at best.",
        ]

    lines += [
        "",
        f"*Generated: {ts}*",
        "",
    ]

    lines += [
        "## PPG Panel",
        "",
        f"**Channel validity:** {pct_ok_ppg:.0%} of windows OK" if pct_ok_ppg is not None else "**Channel validity:** not measured",
        "",
        "| Domain | mean_hr (z) | rmssd (z) | HRV valid |",
        "|---|---|---|---|",
    ]
    for domain in DOMAIN_IDS:
        res = results.get(domain)
        if res is None:
            lines.append(f"| {domain} | — | — | — |")
            continue
        mean_hr = res["mean"].get("mean_hr", float("nan"))
        rmssd   = res["mean"].get("rmssd", float("nan"))
        def _fmt(v):
            return f"{v:.3f}" if not (isinstance(v, float) and v != v) else "NaN"
        lines.append(f"| {domain} | {_fmt(mean_hr)} | {_fmt(rmssd)} | — |")

    lines += [
        "",
        "## GSR Panel",
        "",
        f"**Channel validity:** {pct_ok_gsr:.0%} of windows OK/DRIFT_WARN" if pct_ok_gsr is not None else "**Channel validity:** not measured",
        "",
        "> [!NOTE]",
        "> GSR polarity (which direction means higher activation) is unconfirmed.",
        "> Values are reported as `scl_mean` z-score only.",
        "",
        "| Domain | scl_mean (z) | Normalized | Art. fraction |",
        "|---|---|---|---|",
    ]
    valid_count = 0
    for domain in DOMAIN_IDS:
        res = results.get(domain)
        if res is None:
            lines.append(f"| {domain} | — | — | — |")
            continue
        normalized  = "yes (z-score)" if res.get("normalized", True) else "**NO (raw units)**"
        art_frac    = res.get("art_frac_mean", float("nan"))
        art_str     = f"{art_frac:.1%}" if not (isinstance(art_frac, float) and art_frac != art_frac) else "—"
        scl_val     = res["mean"].get(PRIMARY_FEATURE, float("nan"))
        scl_str     = f"{scl_val:.3f}" if not (isinstance(scl_val, float) and scl_val != scl_val) else "NaN"
        lines.append(f"| {domain} | {scl_str} | {normalized} | {art_str} |")
        valid_count += 1

    lines += [
        "",
        f"**Valid domains: {valid_count}/7**",
        "",
        "## Notes",
        "",
        "- GSR polarity confirmation required before making directional claims.",
        "  Confirm sign handling in `decompose_eda` before reporting which domain",
        "  caused higher or lower sympathetic activity.",
        "",
    ]

    out_path.write_text("\n".join(lines), encoding="utf-8")


def _check_orphans() -> None:
    try:
        import psutil
        targets = ["serial_reader", "game.main"]
        orphans = [
            p.info for p in psutil.process_iter(["pid", "cmdline"])
            if any(
                any(t in " ".join(p.info.get("cmdline") or []) for t in targets)
                for _ in [1]
            )
        ]
        if orphans:
            print(f"\n[WARNING] Orphan processes still running:")
            for o in orphans:
                print(f"  PID {o['pid']}: {' '.join(o.get('cmdline', []))}")
    except Exception:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Pulse per-subject session orchestrator — one command, start to finish",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--subject",       required=True,  help="Subject ID (e.g. S10)")
    parser.add_argument("--port",          default=DEFAULT_PORT, help="Serial port")
    parser.add_argument("--baud",          default=DEFAULT_BAUD, type=int)
    parser.add_argument("--udp-port",      default=DEFAULT_UDP_PORT, type=int)
    parser.add_argument("--check",          action="store_true", help="Run pre-session sensor quality gate before recording")
    parser.add_argument("--fast-baseline", action="store_true", help="10s baseline (testing only)")
    parser.add_argument("--no-fullscreen", action="store_true", help="Windowed game mode")
    args = parser.parse_args()

    subject = args.subject
    ts      = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

    _check_subject_id(subject)

    print(f"\n{'='*62}")
    print(f"  Pulse Session Orchestrator — Subject: {subject}")
    print(f"  {ts}")
    print(f"{'='*62}")

    gsr_contact        = "UNVERIFIED"
    recorder_restarts  = 0
    gaps: list[dict]   = []
    game_exit_time     = time.monotonic()

    quality_log_path   = _ROOT / "outputs" / "quality" / f"{subject}_quality_log.csv"
    gate_json_path     = _ROOT / "outputs" / "quality" / f"{subject}_gate.json"
    quality_json_path  = _ROOT / "outputs" / "quality" / f"{subject}_quality.json"

    if args.check:
        passed = step_pre_check(subject, args.port, args.baud)
        if not passed:
            print("\nPre-session check failed and was not overridden. Session aborted.")
            sys.exit(1)
        if gate_json_path.exists():
            with open(gate_json_path) as f:
                gate_data = json.load(f)
            gsr_contact = gate_data.get("gsr_contact", "UNVERIFIED")
    else:
        if gate_json_path.exists():
            with open(gate_json_path) as f:
                gate_data = json.load(f)
            gsr_contact = gate_data.get("gsr_contact", "UNVERIFIED")
            print(f"\n── Step 1: Pre-Session Sensor Check  [skipped — using prior gate: GSR={gsr_contact}] ──")
        else:
            print("\n── Step 1: Pre-Session Sensor Check  [skipped] ──")
            gsr_contact = "UNVERIFIED"

    print("\n── Step 2: Session Recording ─────────────────────────────")
    sensor_proc, raw_csv = step_launch_capture(
        subject, args.port, args.baud, ts, udp_port=args.udp_port
    )
    game_proc = step_launch_game(
        subject, args.fast_baseline, not args.no_fullscreen, udp_port=args.udp_port
    )

    stop_monitor = threading.Event()
    monitor_t = threading.Thread(
        target=_monitor_thread,
        args=(subject, raw_csv, quality_log_path, gsr_contact, stop_monitor),
        daemon=True,
        name="pulse-monitor",
    )
    monitor_t.start()

    print(f"\n  Session in progress. Waiting for game engine to complete...")
    print(f"  (Do not close this terminal — it will proceed automatically when the game exits.)\n")

    recorder_failed = False
    last_csv_size   = 0
    last_data_time  = time.monotonic()
    last_stall_print = 0.0

    try:
        while True:
            game_code = game_proc.poll()
            if game_code is not None:
                break

            sensor_code = sensor_proc.poll()
            if sensor_code is not None:
                print(
                    f"\n  [ERROR] Serial recorder (PID {sensor_proc.pid}) died "
                    f"with exit code {sensor_code}"
                )
                recorder_restarts += 1
                if recorder_restarts == 1:
                    print("  Attempting one recorder restart...")
                    sensor_proc, raw_csv = step_launch_capture(
                        subject, args.port, args.baud, ts, udp_port=args.udp_port
                    )
                else:
                    print("  Recorder died twice — stream marked as lost. Game continues.")
                    recorder_failed = True
                    gaps.append({"type": "RECORDER_DIED", "duration_s": T4_STALL_LOST_S + 1})

            try:
                current_size = raw_csv.stat().st_size if raw_csv.exists() else 0
                if current_size > last_csv_size:
                    last_csv_size  = current_size
                    last_data_time = time.monotonic()
                else:
                    stall_s = time.monotonic() - last_data_time
                    if stall_s >= T4_STALL_LOST_S:
                        if not any(g.get("type") == "STREAM_LOST" for g in gaps):
                            print(
                                f"\n  [T4] Stream LOST — no data for {stall_s:.0f}s."
                                f"  Game continues; session will be REJECTED.",
                                flush=True,
                            )
                            gaps.append({"type": "STREAM_LOST", "duration_s": stall_s})
                    elif stall_s >= T3_STALL_WARN_S:
                        now_m = time.monotonic()
                        if now_m - last_stall_print >= 10.0:
                            print(f"\n  [T3] STALL — no sensor data for {stall_s:.0f}s ...", flush=True)
                            last_stall_print = now_m
            except OSError:
                pass

            time.sleep(0.5)

    except KeyboardInterrupt:
        print("\n  Session interrupted by operator.")
        _stop_process(game_proc, "game engine")
    finally:
        _stop_process(sensor_proc, "serial capture")
        stop_monitor.set()
        monitor_t.join(timeout=5.0)

    game_exit_time = time.monotonic()
    print(f"\n  Game engine exited. Proceeding to post-processing...")

    aligned_csv = None
    results     = {}
    report_dir  = None

    try:
        try:
            aligned_csv = step_align(subject, raw_csv)
        except (FileNotFoundError, RuntimeError) as exc:
            print(f"\n  WARN: Align failed: {exc}")
            print("  Raw data is preserved — align manually when ready.")

        if aligned_csv and aligned_csv.exists():
            try:
                results = step_extract_features(subject, aligned_csv, quality_log_path)
            except Exception as exc:
                print(f"\n  WARN: Feature extraction failed: {exc}")

        verdict = compute_session_verdict(
            subject=subject,
            quality_log_path=quality_log_path if quality_log_path.exists() else None,
            gate_json_path=gate_json_path if gate_json_path.exists() else None,
            results=results,
            fast_baseline=args.fast_baseline,
            recorder_restarts=recorder_restarts,
            gaps=gaps,
            game_exit_time=game_exit_time,
        )

        try:
            report_dir = step_generate_report(
                subject, results,
                quality_json_path=quality_json_path if quality_json_path.exists() else None,
            )
        except Exception as exc:
            print(f"\n  WARN: Report generation failed: {exc}")

    finally:
        _check_orphans()

    if report_dir and report_dir.exists():
        _open_report(report_dir)

    valid_count = sum(1 for v in results.values() if v is not None) if results else 0
    print(f"\n{'='*62}")
    print(f"     Session complete.")
    print(f"     Subject      : {subject}")
    print(f"     Valid domains: {valid_count}/7")
    print(f"     Report       : {report_dir}/")
    print(f"{'='*62}\n")


if __name__ == "__main__":
    main()
