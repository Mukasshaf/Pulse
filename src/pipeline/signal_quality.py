"""Signal quality assessment rules for PPG, GSR, and IMU windows and sessions."""
from __future__ import annotations

import sys
import os
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from signal_quality_config import (
    G1_RAIL_FRAC,
    G2_DEAD_MEDIAN,
    G3_FLAT_SD_WINDOW_S,
    G3_FLAT_SD_MIN,
    G4_STEP_WINDOW_LAST_S,
    G4_STEP_WINDOW_PREV_S,
    G4_STEP_THRESHOLD_FRAC,
    G5_DRIFT_WINDOW_S,
    G5_DRIFT_THRESHOLD_FRAC,
    G6_CONTACT_DROP_MIN,
    P1_SAT_FRAC,
    P2_AMP_MIN,
    P2_AMP_MEDIAN_WINDOWS,
    P3_HR_GATE_LOW_BPM,
    P3_HR_GATE_HIGH_BPM,
    P3_HR_SESSION_LOW_BPM,
    P3_HR_SESSION_HIGH_BPM,
    P4_IBI_SURVIVAL_MIN,
    ACC_RAIL_VALUE,
    ACC_RAIL_VALUE_NEG,
    ACC_FLAT_SPREAD_MIN,
    IMU_GRAVITY_MIN,
    T8_RATE_WARN_LOW_HZ,
    T8_RATE_WARN_HIGH_HZ,
    T8_RATE_STALL_LOW_HZ,
)


GSR_OK = "OK"
GSR_DRIFT_WARN = "DRIFT_WARN"
GSR_INVALID_RAIL = "INVALID_RAIL"
GSR_INVALID_DEAD = "INVALID_DEAD"
GSR_INVALID_FLAT = "INVALID_FLAT"
GSR_INVALID_STEP = "INVALID_STEP"
GSR_NO_DATA = "NO_DATA"

PPG_OK = "OK"
PPG_INVALID_SAT = "INVALID_SAT"
PPG_INVALID_NO_PULSE = "INVALID_NO_PULSE"
PPG_INVALID_HR = "INVALID_HR"
PPG_NO_DATA = "NO_DATA"

ACC_OK = "OK"
ACC_INVALID_RAIL = "INVALID_RAIL"
ACC_INVALID_FLAT = "INVALID_FLAT"
ACC_MOTION = "MOTION"

STREAM_OK = "OK"
STREAM_RATE_WARN = "RATE_WARN"
STREAM_STALL = "STALL"
STREAM_LOST = "LOST"

GSR_CONTACT_VERIFIED = "VERIFIED"
GSR_CONTACT_UNVERIFIED = "UNVERIFIED"
GSR_CONTACT_INVALID = "INVALID"

PPG_CONTACT_VERIFIED = "VERIFIED"
PPG_CONTACT_INVALID = "INVALID"


@dataclass
class WindowQuality:
    gsr: str
    gsr_reason: str
    ppg: str
    ppg_reason: str
    acc: str
    acc_reason: str
    stream: str
    stream_reason: str
    hrv_valid: bool = True
    motion_unverified: bool = False


@dataclass
class GateResult:
    gsr_contact: str
    ppg_contact: str
    acc_ok: bool
    stream_ok: bool
    gsr_reason: str
    ppg_reason: str
    acc_reason: str
    stream_reason: str
    contact_drop_pct: float
    gsr_on_median: float
    gsr_air_median: float


def _get_preprocess():
    try:
        from preprocess import clean_bvp, detect_peaks
        return clean_bvp, detect_peaks
    except ImportError:
        return None, None


def _assess_gsr_window(
    gsr: np.ndarray,
    fs: float,
    gsr_history: Optional[list[np.ndarray]] = None,
) -> tuple[str, str]:
    if len(gsr) == 0:
        return GSR_NO_DATA, "no samples"

    gsr_f = gsr.astype(np.float64)

    median = float(np.median(gsr_f))
    if median < G2_DEAD_MEDIAN:
        return GSR_INVALID_DEAD, f"median {median:.1f} < {G2_DEAD_MEDIAN}"

    rail_frac = float(np.mean((gsr_f <= 0) | (gsr_f >= 4095)))
    if rail_frac >= G1_RAIL_FRAC:
        return GSR_INVALID_RAIL, f"rail fraction {rail_frac:.1%} ≥ {G1_RAIL_FRAC:.1%}"

    if gsr_history is not None:
        samples_needed = int(G3_FLAT_SD_WINDOW_S * fs)
        all_samples = np.concatenate(gsr_history + [gsr_f])
        if len(all_samples) >= samples_needed:
            recent = all_samples[-samples_needed:]
            sd = float(np.std(recent))
            if sd < G3_FLAT_SD_MIN:
                return GSR_INVALID_FLAT, f"SD {sd:.2f} < {G3_FLAT_SD_MIN} over last {G3_FLAT_SD_WINDOW_S:.0f}s"

    if gsr_history is not None:
        last_n = int(G4_STEP_WINDOW_LAST_S * fs)
        prev_n = int(G4_STEP_WINDOW_PREV_S * fs)
        all_samples = np.concatenate(gsr_history + [gsr_f])
        step_window = last_n + prev_n
        if len(all_samples) >= step_window:
            start_check = max(step_window, len(all_samples) - len(gsr_f) + last_n)
            checkpoints = list(range(start_check, len(all_samples), max(1, int(fs))))
            if len(all_samples) not in checkpoints:
                checkpoints.append(len(all_samples))

            for end_idx in checkpoints:
                last_seg = all_samples[end_idx - last_n : end_idx]
                prev_seg = all_samples[end_idx - step_window : end_idx - last_n]
                last_med = float(np.median(last_seg))
                prev_med = float(np.median(prev_seg))
                if prev_med > 0:
                    step_frac = abs(last_med - prev_med) / prev_med
                    if step_frac >= G4_STEP_THRESHOLD_FRAC:
                        return GSR_INVALID_STEP, (
                            f"step {step_frac:.1%} ≥ {G4_STEP_THRESHOLD_FRAC:.1%} "
                            f"({prev_med:.0f} → {last_med:.0f})"
                        )

    if gsr_history is not None:
        drift_n = int(G5_DRIFT_WINDOW_S * fs)
        all_samples = np.concatenate(gsr_history + [gsr_f])
        if len(all_samples) >= drift_n:
            drift_seg = all_samples[-drift_n:].astype(np.float64)
            x = np.arange(len(drift_seg), dtype=np.float64)
            coeffs = np.polyfit(x, drift_seg, 1)
            trend_total = abs(coeffs[0]) * len(drift_seg)
            drift_frac = trend_total / (abs(median) + 1e-6)
            if drift_frac >= G5_DRIFT_THRESHOLD_FRAC:
                return GSR_DRIFT_WARN, (
                    f"drift {drift_frac:.1%} of median over {G5_DRIFT_WINDOW_S:.0f}s — usable"
                )

    return GSR_OK, "ok"


def _assess_ppg_window(
    pulse: np.ndarray,
    fs: float,
    gate_mode: bool = False,
    recent_amplitudes: Optional[list[float]] = None,
) -> tuple[str, str, bool]:
    if len(pulse) == 0:
        return PPG_NO_DATA, "no samples", False

    pulse_f = pulse.astype(np.float64)

    sat_frac = float(np.mean((pulse_f <= 0) | (pulse_f >= 4095)))
    if sat_frac >= P1_SAT_FRAC:
        return PPG_INVALID_SAT, f"saturation fraction {sat_frac:.1%} ≥ {P1_SAT_FRAC:.1%}", False

    clean_bvp_fn, detect_peaks_fn = _get_preprocess()
    if clean_bvp_fn is not None:
        try:
            bvp_clean = clean_bvp_fn(pulse_f, fs=fs)
            amp = float(np.percentile(np.abs(bvp_clean), 95) - np.percentile(np.abs(bvp_clean), 5))
        except Exception:
            amp = float(np.percentile(pulse_f, 95) - np.percentile(pulse_f, 5))
    else:
        amp = float(np.percentile(pulse_f, 95) - np.percentile(pulse_f, 5))

    if recent_amplitudes is not None:
        amps = recent_amplitudes[-P2_AMP_MEDIAN_WINDOWS:] + [amp]
        amp_median = float(np.median(amps))
    else:
        amp_median = amp

    if amp_median < P2_AMP_MIN:
        return (
            PPG_INVALID_NO_PULSE,
            f"amplitude {amp_median:.1f} < {P2_AMP_MIN} (median over {P2_AMP_MEDIAN_WINDOWS} windows)",
            False,
        )

    hr_low = P3_HR_GATE_LOW_BPM if gate_mode else P3_HR_SESSION_LOW_BPM
    hr_high = P3_HR_GATE_HIGH_BPM if gate_mode else P3_HR_SESSION_HIGH_BPM
    hrv_valid = True

    if detect_peaks_fn is not None:
        try:
            if clean_bvp_fn is not None:
                bvp_clean = clean_bvp_fn(pulse_f, fs=fs)
            else:
                bvp_clean = pulse_f
            peaks_result = detect_peaks_fn(bvp_clean, fs=fs)
            mean_hr = peaks_result.get("mean_hr", float("nan"))
            ibi_ms = peaks_result.get("ibi_ms", np.array([]))

            if not np.isnan(mean_hr):
                if mean_hr < hr_low or mean_hr > hr_high:
                    return (
                        PPG_INVALID_HR,
                        f"HR {mean_hr:.1f} BPM outside [{hr_low:.0f}, {hr_high:.0f}]",
                        False,
                    )

            if len(ibi_ms) > 0:
                expected_beats = (mean_hr / 60.0) * (len(pulse) / fs) if not np.isnan(mean_hr) else 0
                if expected_beats > 0:
                    survival = len(ibi_ms) / max(expected_beats - 1, 1)
                    if survival < P4_IBI_SURVIVAL_MIN:
                        hrv_valid = False
            else:
                hrv_valid = False

        except Exception:
            pass

    return PPG_OK, f"amplitude {amp:.1f}", hrv_valid


def _assess_acc_window(acc_xyz: np.ndarray) -> tuple[str, str, bool]:
    if acc_xyz is None or len(acc_xyz) == 0:
        return ACC_OK, "no data", False

    acc_f = acc_xyz.astype(np.float64)
    if acc_f.ndim == 1:
        acc_f = acc_f.reshape(-1, 1)

    if np.any(acc_f >= ACC_RAIL_VALUE) or np.any(acc_f <= ACC_RAIL_VALUE_NEG):
        return ACC_INVALID_RAIL, f"sample at int16 rail (±{ACC_RAIL_VALUE})", True

    for i, axis_name in enumerate(["x", "y", "z"][:acc_f.shape[1]]):
        spread = float(np.ptp(acc_f[:, i]))
        if spread < ACC_FLAT_SPREAD_MIN:
            return ACC_INVALID_FLAT, f"axis {axis_name} spread {spread:.1f} < {ACC_FLAT_SPREAD_MIN}", True

    return ACC_OK, "ok", False


def assess_window(
    pulse: np.ndarray,
    gsr: np.ndarray,
    acc_xyz: np.ndarray,
    timestamps_ms: np.ndarray,
    fs: float = 66.67,
    gate_mode: bool = False,
    gsr_history: Optional[list[np.ndarray]] = None,
    recent_ppg_amplitudes: Optional[list[float]] = None,
    rows_per_sec: Optional[float] = None,
) -> WindowQuality:
    gsr_state, gsr_reason = _assess_gsr_window(gsr, fs, gsr_history)

    ppg_state, ppg_reason, hrv_valid = _assess_ppg_window(
        pulse, fs, gate_mode=gate_mode, recent_amplitudes=recent_ppg_amplitudes
    )

    acc_state, acc_reason, motion_unverified = _assess_acc_window(acc_xyz)

    if rows_per_sec is not None:
        if rows_per_sec < T8_RATE_STALL_LOW_HZ:
            stream_state = STREAM_STALL
            stream_reason = f"rate {rows_per_sec:.1f} Hz < {T8_RATE_STALL_LOW_HZ:.0f} Hz"
        elif rows_per_sec < T8_RATE_WARN_LOW_HZ or rows_per_sec > T8_RATE_WARN_HIGH_HZ:
            stream_state = STREAM_RATE_WARN
            stream_reason = (
                f"rate {rows_per_sec:.1f} Hz outside [{T8_RATE_WARN_LOW_HZ:.0f}, "
                f"{T8_RATE_WARN_HIGH_HZ:.0f}] Hz"
            )
        else:
            stream_state = STREAM_OK
            stream_reason = f"{rows_per_sec:.1f} Hz"
    else:
        stream_state = STREAM_OK
        stream_reason = "rate not measured"

    return WindowQuality(
        gsr=gsr_state,
        gsr_reason=gsr_reason,
        ppg=ppg_state,
        ppg_reason=ppg_reason,
        acc=acc_state,
        acc_reason=acc_reason,
        stream=stream_state,
        stream_reason=stream_reason,
        hrv_valid=hrv_valid,
        motion_unverified=motion_unverified,
    )


def gsr_contact_drop(air_median: float, on_median: float) -> float:
    if air_median <= 0:
        return 0.0
    return (air_median - on_median) / air_median


def assess_gate(
    on_samples: np.ndarray,
    air_samples: np.ndarray,
    ppg_samples: np.ndarray,
    acc_samples: np.ndarray,
    fs: float = 66.67,
) -> GateResult:
    gsr_contact = GSR_CONTACT_UNVERIFIED
    gsr_reason = ""
    contact_drop_pct = 0.0
    gsr_on_median = 0.0
    gsr_air_median = 0.0

    on_f = on_samples.astype(np.float64) if len(on_samples) > 0 else np.array([])
    air_f = air_samples.astype(np.float64) if len(air_samples) > 0 else np.array([])

    if len(on_f) == 0 or len(air_f) == 0:
        gsr_contact = GSR_CONTACT_INVALID
        gsr_reason = "no GSR samples collected"
    else:
        on_rail = float(np.mean((on_f <= 0) | (on_f >= 4095)))
        air_rail = float(np.mean((air_f <= 0) | (air_f >= 4095)))
        if on_rail >= G1_RAIL_FRAC or air_rail >= G1_RAIL_FRAC:
            gsr_contact = GSR_CONTACT_INVALID
            gsr_reason = f"rail in {'on' if on_rail >= G1_RAIL_FRAC else 'air'} recording"
        else:
            on_med = float(np.median(on_f))
            air_med = float(np.median(air_f))
            gsr_on_median = on_med
            gsr_air_median = air_med

            if on_med < G2_DEAD_MEDIAN:
                gsr_contact = GSR_CONTACT_INVALID
                gsr_reason = f"on-recording median {on_med:.1f} < {G2_DEAD_MEDIAN} (dead channel)"
            elif air_med < G2_DEAD_MEDIAN:
                gsr_contact = GSR_CONTACT_INVALID
                gsr_reason = f"air-recording median {air_med:.1f} < {G2_DEAD_MEDIAN} (dead channel)"
            else:
                if len(on_f) > 0:
                    on_sd = float(np.std(on_f))
                    if on_sd < G3_FLAT_SD_MIN:
                        gsr_contact = GSR_CONTACT_UNVERIFIED
                        gsr_reason = (
                            f"on-recording SD {on_sd:.2f} < {G3_FLAT_SD_MIN} — flat signal "
                            f"(contact unverified)"
                        )
                    else:
                        drop = gsr_contact_drop(air_med, on_med)
                        contact_drop_pct = drop
                        if drop >= G6_CONTACT_DROP_MIN:
                            gsr_contact = GSR_CONTACT_VERIFIED
                            gsr_reason = (
                                f"contact drop {drop:.1%} ≥ {G6_CONTACT_DROP_MIN:.0%} "
                                f"(air={air_med:.0f}, on={on_med:.0f})"
                            )
                        else:
                            gsr_contact = GSR_CONTACT_UNVERIFIED
                            gsr_reason = (
                                f"contact drop {drop:.1%} < {G6_CONTACT_DROP_MIN:.0%} — "
                                f"channel responding but not verifiable "
                                f"(air={air_med:.0f}, on={on_med:.0f})"
                            )

    ppg_contact = PPG_CONTACT_INVALID
    ppg_reason = ""
    if len(ppg_samples) == 0:
        ppg_reason = "no PPG samples collected"
    else:
        ppg_state, ppg_msg, _ = _assess_ppg_window(
            ppg_samples.astype(np.float64), fs, gate_mode=True
        )
        ppg_reason = ppg_msg
        if ppg_state == PPG_OK:
            ppg_contact = PPG_CONTACT_VERIFIED
        else:
            ppg_contact = PPG_CONTACT_INVALID
            ppg_reason = f"{ppg_state}: {ppg_msg}"

    acc_ok = False
    acc_reason = ""
    if len(acc_samples) == 0:
        acc_reason = "no ACC samples collected"
    else:
        acc_f = acc_samples.astype(np.float64)
        if acc_f.ndim == 1:
            acc_f = acc_f.reshape(-1, 3) if len(acc_f) % 3 == 0 else acc_f.reshape(-1, 1)

        acc_state, acc_state_reason, _ = _assess_acc_window(acc_f)
        if acc_state in (ACC_INVALID_RAIL, ACC_INVALID_FLAT):
            acc_ok = False
            acc_reason = f"{acc_state}: {acc_state_reason}"
        else:
            medians = np.median(acc_f, axis=0)
            max_med = float(np.max(np.abs(medians)))
            if max_med <= IMU_GRAVITY_MIN:
                acc_ok = False
                acc_reason = f"max |median ACC| {max_med:.0f} ≤ {IMU_GRAVITY_MIN:.0f} (gravity not detected)"
            else:
                acc_ok = True
                acc_reason = f"ok (max |median|={max_med:.0f}, spread ok)"

    stream_ok = True
    stream_reason = "not checked here — see gate runner"

    return GateResult(
        gsr_contact=gsr_contact,
        ppg_contact=ppg_contact,
        acc_ok=acc_ok,
        stream_ok=stream_ok,
        gsr_reason=gsr_reason,
        ppg_reason=ppg_reason,
        acc_reason=acc_reason,
        stream_reason=stream_reason,
        contact_drop_pct=contact_drop_pct,
        gsr_on_median=gsr_on_median,
        gsr_air_median=gsr_air_median,
    )


def is_feature_window_valid(
    window_labels_gsr: list[str],
    window_labels_ppg: list[str],
    ok_frac_gsr: float,
    ok_frac_ppg: float,
) -> tuple[bool, bool]:
    gsr_ok_states = {GSR_OK, GSR_DRIFT_WARN}
    ppg_ok_states = {PPG_OK}

    if len(window_labels_gsr) == 0:
        gsr_valid = False
    else:
        gsr_ok = sum(1 for s in window_labels_gsr if s in gsr_ok_states) / len(window_labels_gsr)
        gsr_valid = gsr_ok >= ok_frac_gsr

    if len(window_labels_ppg) == 0:
        ppg_valid = False
    else:
        ppg_ok = sum(1 for s in window_labels_ppg if s in ppg_ok_states) / len(window_labels_ppg)
        ppg_valid = ppg_ok >= ok_frac_ppg

    return gsr_valid, ppg_valid
