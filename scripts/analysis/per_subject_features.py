"""Per-subject domain physiological feature extraction and session report generator."""
from __future__ import annotations

import sys
import os
from pathlib import Path

import numpy as np
import pandas as pd

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ROOT / "src" / "pipeline"))
sys.path.insert(0, str(_ROOT / "src"))

from signal_quality_config import S1_WINDOW_OK_FRAC_GSR, S1_WINDOW_OK_FRAC_PPG

from preprocess import (
    clean_bvp,
    detect_peaks,
    decompose_eda,
    flag_motion_artifacts,
    ACC_THRESHOLD_HW,
)
from domains import DOMAIN_IDS

HW_FS: float = 1000.0 / 15.0
WINDOW_S: float = 30.0
STRIDE_S: float = 15.0
MIN_VALID_WINDOWS: int = 1
MAX_ART_FRAC: float = 0.50

MIN_BASELINE_WINDOWS: int = 4
SIGMA_MIN_FRAC: float = 0.01

FEATURE_COLS = [
    "mean_hr", "rmssd", "sdnn", "pnn50",
    "scr_count", "scr_max_amp", "scr_energy",
    "scr_epeak", "scl_mean",
]
PRIMARY_FEATURE = "scl_mean"
SECONDARY_FEATURE = "scr_epeak"


def extract_slice_features(
    bvp: np.ndarray,
    gsr: np.ndarray,
    acc: np.ndarray,
    fs: float = HW_FS,
) -> pd.DataFrame:
    n_samples = len(bvp)
    duration_s = n_samples / fs

    if duration_s < WINDOW_S:
        return pd.DataFrame(columns=FEATURE_COLS)

    bvp_clean = clean_bvp(bvp, fs=fs)
    peaks = detect_peaks(bvp_clean, fs=fs)
    eda_results = decompose_eda(gsr, fs=fs)

    artifact_mask_1s = flag_motion_artifacts(acc, fs=fs, threshold=ACC_THRESHOLD_HW)

    ibi_ms  = peaks["ibi_ms"]
    ibi_idx = peaks["ibi_idx"]
    scr     = eda_results["scr"]
    scl     = eda_results["scl"]
    scr_peaks = eda_results["scr_peaks"]

    win_samp    = int(WINDOW_S * fs)
    stride_samp = int(STRIDE_S * fs)

    records = []
    bvp_start = 0

    while bvp_start + win_samp <= n_samples:
        bvp_end = bvp_start + win_samp

        sec_start = int(bvp_start / fs)
        sec_end   = min(int(bvp_end / fs), len(artifact_mask_1s))
        art_frac  = float(np.mean(artifact_mask_1s[sec_start:sec_end])) \
                    if sec_end > sec_start else 1.0

        if art_frac > MAX_ART_FRAC:
            bvp_start += stride_samp
            continue

        mask   = (ibi_idx >= bvp_start) & (ibi_idx < bvp_end)
        ibi_w  = ibi_ms[mask]

        if len(ibi_w) >= 4:
            mean_hr = float(60_000.0 / np.mean(ibi_w))
            sdnn    = float(np.std(ibi_w, ddof=1))
            succ    = np.diff(ibi_w)
            rmssd   = float(np.sqrt(np.mean(succ ** 2)))
            pnn50   = float(np.sum(np.abs(succ) > 50) / len(succ))
        else:
            mean_hr = sdnn = rmssd = pnn50 = np.nan

        eda_start = bvp_start
        eda_end   = bvp_end

        scr_w   = scr[eda_start:eda_end]
        scl_w   = scl[eda_start:eda_end]
        peaks_w = scr_peaks[(scr_peaks >= eda_start) & (scr_peaks < eda_end)]
        n_peaks = len(peaks_w)

        scr_max_amp = float(np.max(scr_w)) if n_peaks > 0 else np.nan
        scr_energy  = float(np.sum(scr_w ** 2))
        scr_epeak   = scr_energy / n_peaks if n_peaks > 0 else np.nan
        scl_mean    = float(np.mean(scl_w))

        records.append({
            "win_start_s": bvp_start / fs,
            "win_end_s":   bvp_end / fs,
            "art_frac":    art_frac,
            "mean_hr":     mean_hr,
            "rmssd":       rmssd,
            "sdnn":        sdnn,
            "pnn50":       pnn50,
            "scr_count":   float(n_peaks),
            "scr_max_amp": scr_max_amp,
            "scr_energy":  scr_energy,
            "scr_epeak":   scr_epeak,
            "scl_mean":    scl_mean,
        })

        bvp_start += stride_samp

    return pd.DataFrame(records)


def _load_quality_index(quality_log_csv: Path | None) -> pd.DataFrame | None:
    if quality_log_csv is None or not Path(quality_log_csv).exists():
        return None
    try:
        qdf = pd.read_csv(quality_log_csv)
        required = {"window_start_s", "window_end_s", "gsr_state", "ppg_state"}
        if not required.issubset(qdf.columns):
            print(f"  [quality_log] WARNING — missing columns {required - set(qdf.columns)}; "
                  "S1 window quality gating disabled.")
            return None
        return qdf
    except Exception as exc:
        print(f"  [quality_log] WARNING — could not read {quality_log_csv}: {exc}; "
              "S1 window quality gating disabled.")
        return None


def _quality_gate_window(
    win_start_s: float,
    win_end_s: float,
    qdf: pd.DataFrame | None,
) -> bool:
    if qdf is None:
        return True

    overlap = qdf[
        (qdf["window_end_s"] > win_start_s) & (qdf["window_start_s"] < win_end_s)
    ]
    if overlap.empty:
        return True

    n_rows = len(overlap)

    gsr_ok_frac = (overlap["gsr_state"].isin({"OK", "DRIFT_WARN"})).sum() / n_rows
    if gsr_ok_frac < S1_WINDOW_OK_FRAC_GSR:
        return False

    ppg_ok_frac = (overlap["ppg_state"] == "OK").sum() / n_rows
    if ppg_ok_frac < S1_WINDOW_OK_FRAC_PPG:
        return False

    return True


def extract_domain_features(
    subject_id: str,
    aligned_csv_path: Path,
    quality_log_csv: Path | None = None,
) -> dict:
    print(f"\n[{subject_id}] Reading {aligned_csv_path.name}  ({aligned_csv_path.stat().st_size // 1024} KB)")
    df = pd.read_csv(aligned_csv_path)

    qdf = _load_quality_index(quality_log_csv)
    if qdf is not None:
        print(f"  [S1] Quality log loaded: {len(qdf)} quality rows from {quality_log_csv.name}")
    else:
        print("  [S1] No quality log — all windows included (backward-compatible mode)")

    ts_sample = df["unix_ts_ms"].dropna().iloc[min(500, len(df) - 1)]
    if ts_sample < 1e12:
        print(f"  WARNING: unix_ts_ms value {ts_sample:.0f} looks like relative time, not epoch ms.")

    all_domains = ["baseline"] + list(DOMAIN_IDS)
    raw_features: dict[str, pd.DataFrame] = {}
    domain_art_fracs: dict[str, float] = {}

    for domain in all_domains:
        slice_df = df[df["active_domain"] == domain].copy()
        if len(slice_df) == 0:
            print(f"  [{domain:30s}] SKIP — no rows")
            continue

        dur_s = len(slice_df) / HW_FS
        print(f"  [{domain:30s}] {len(slice_df):6d} rows ({dur_s:5.0f}s)", end="  ")

        bvp = slice_df["pulse_raw"].values.astype(float)
        gsr = slice_df["gsr_raw"].values.astype(float)
        acc = slice_df[["acc_x", "acc_y", "acc_z"]].values.astype(float)

        feat_df = extract_slice_features(bvp, gsr, acc, fs=HW_FS)

        if feat_df.empty:
            print("-> SKIP (too short or fully artifact-flagged)")
            domain_art_fracs[domain] = 1.0
            continue

        valid = feat_df.dropna(subset=[PRIMARY_FEATURE, "mean_hr"])
        art_mean = feat_df["art_frac"].mean()

        if qdf is not None and not valid.empty:
            slice_t0_ms = slice_df["unix_ts_ms"].iloc[0]
            slice_t0_s  = slice_t0_ms / 1000.0

            q_indices = []
            for idx, row in valid.iterrows():
                abs_start = slice_t0_s + row["win_start_s"]
                abs_end   = slice_t0_s + row["win_end_s"]
                if not _quality_gate_window(abs_start, abs_end, qdf):
                    q_indices.append(idx)

            if q_indices:
                valid = valid.copy()
                valid.loc[q_indices, FEATURE_COLS] = np.nan
                print(f"  [S1] {len(q_indices)}/{len(valid)} windows NaN'd (quality gate)", end="  ")

        print(f"-> {len(valid)}/{len(feat_df)} windows  (art_frac_mean={art_mean:.1%})")

        domain_art_fracs[domain] = float(art_mean)

        if len(valid) >= MIN_VALID_WINDOWS:
            raw_features[domain] = valid

    if "baseline" not in raw_features:
        print(f"  [{subject_id}] ERROR — no valid baseline windows. Cannot normalize.")
        return {}

    n_base = len(raw_features["baseline"])
    base_df = raw_features["baseline"][FEATURE_COLS]
    baseline_mu    = base_df.mean()
    baseline_sigma = base_df.std(ddof=1)

    print(f"\n  Baseline  n_windows={n_base}  mu(scl_mean)={baseline_mu['scl_mean']:.4f}  "
          f"sigma(scl_mean)={baseline_sigma['scl_mean']:.4f}")

    if n_base < MIN_BASELINE_WINDOWS:
        print(f"  [{subject_id}] WARNING — only {n_base} valid baseline windows "
              f"(need >= {MIN_BASELINE_WINDOWS}). Z-score normalization SKIPPED. "
              f"Raw feature values will be reported. Do not compare directly with normalized subjects.")
        results: dict = {}
        for domain in DOMAIN_IDS:
            if domain not in raw_features:
                results[domain] = None
                continue
            feat_df = raw_features[domain][FEATURE_COLS]
            results[domain] = {
                "mean":         feat_df.mean().to_dict(),
                "std":          feat_df.std(ddof=1).to_dict() if len(feat_df) > 1
                                else {f: 0.0 for f in FEATURE_COLS},
                "n":            len(feat_df),
                "normalized":   False,
                "art_frac_mean": domain_art_fracs.get(domain, np.nan),
            }
        return results

    safe_sigma = baseline_sigma.copy()
    flagged_features = []
    for feat in FEATURE_COLS:
        mu_abs = abs(baseline_mu[feat])
        sig = baseline_sigma[feat]
        min_safe_sig = SIGMA_MIN_FRAC * mu_abs if mu_abs > 0 else 1e-3
        if sig < min_safe_sig or sig == 0.0:
            safe_sigma[feat] = np.nan
            flagged_features.append(f"{feat}(sigma={sig:.4f})")

    if flagged_features:
        print(f"  [{subject_id}] WARNING — near-zero sigma on: {flagged_features}. "
              f"Those feature columns will be NaN in output.")

    results = {}
    for domain in DOMAIN_IDS:
        if domain not in raw_features:
            results[domain] = None
            continue

        feat_df    = raw_features[domain][FEATURE_COLS]
        normalized = (feat_df - baseline_mu) / safe_sigma

        results[domain] = {
            "mean":         normalized.mean().to_dict(),
            "std":          normalized.std(ddof=1).to_dict() if len(normalized) > 1
                            else {f: 0.0 for f in FEATURE_COLS},
            "n":            len(normalized),
            "normalized":   True,
            "art_frac_mean": domain_art_fracs.get(domain, np.nan),
        }

    return results


def save_domain_features_csv(
    results: dict,
    subject_id: str,
    out_path: Path,
) -> None:
    records = []
    for domain in DOMAIN_IDS:
        res = results.get(domain)
        if res is None:
            row = {
                "subject": subject_id,
                "domain": domain,
                "n_windows": 0,
                "normalized": False,
                "art_frac_mean": np.nan,
            }
            for c in FEATURE_COLS:
                row[f"mean_{c}"] = np.nan
                row[f"std_{c}"]  = np.nan
        else:
            row = {
                "subject": subject_id,
                "domain": domain,
                "n_windows": res["n"],
                "normalized": res["normalized"],
                "art_frac_mean": res.get("art_frac_mean", np.nan),
            }
            for c in FEATURE_COLS:
                row[f"mean_{c}"] = res["mean"].get(c, np.nan)
                row[f"std_{c}"]  = res["std"].get(c, np.nan)
        records.append(row)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(records).to_csv(out_path, index=False, float_format="%.4f")
    print(f"  Domain features CSV saved -> {out_path}")


def plot_subject_radar(
    subject_id: str,
    results: dict,
    out_path: Path,
    color: str = "#d62728",
    quality_data: dict | None = None,
) -> None:
    domains   = list(DOMAIN_IDS)
    n_domains = len(domains)
    angles    = np.linspace(0, 2 * np.pi, n_domains, endpoint=False).tolist()
    angles   += angles[:1]

    domain_labels = [
        d.replace("_", " ").replace("impulsivity gratification", "Impulsivity /\nGratif.").title()
        for d in domains
    ]

    values = []
    errs   = []
    ns     = []
    for domain in domains:
        d_res = results.get(domain)
        if d_res:
            val = d_res["mean"].get(PRIMARY_FEATURE, np.nan)
            values.append(val if val is not None else np.nan)
            errs.append(d_res["std"].get(PRIMARY_FEATURE, 0.0) or 0.0)
            ns.append(d_res["n"])
        else:
            values.append(np.nan)
            errs.append(0.0)
            ns.append(0)

    is_normalized = any(
        v is not None and v.get("normalized", True)
        for v in results.values()
    )

    if is_normalized:
        raw_vals = [v for v in values if not np.isnan(v)]
        flat = []
        for m, s in zip(values, errs):
            if not np.isnan(m):
                flat.extend([m - s, m + s])
        y_min = (min(flat) - 0.4) if flat else -2.0
        y_max = (max(flat) + 0.4) if flat else  2.0
        y_min = min(y_min, -0.8)
        y_max = max(y_max,  1.0)
        y_label_suffix = "σ"
        baseline_ref   = 0.0
        title_suffix   = ""
    else:
        raw_vals = [v for v in values if not np.isnan(v)]
        y_min = min(raw_vals) * 0.9 if raw_vals else 0
        y_max = max(raw_vals) * 1.1 if raw_vals else 1
        y_label_suffix = " (raw)"
        baseline_ref   = None
        title_suffix   = "\n[RAW UNITS — baseline n<4]"

    fig, ax = plt.subplots(figsize=(6, 6.5), subplot_kw=dict(polar=True))
    fig.suptitle(
        f"Subject {subject_id}{title_suffix}\n"
        f"Domain Activation ({PRIMARY_FEATURE}, {'z-score' if is_normalized else 'raw units'})",
        fontsize=11, weight="bold", y=1.03,
    )

    values_plot = values + [values[0]]
    ax.plot(angles, values_plot, linewidth=2.0, color=color)

    if not np.isnan(values).any():
        ax.fill(angles, values_plot, color=color, alpha=0.18)

    if baseline_ref is not None:
        ax.plot(angles, [baseline_ref] * len(angles), "k--", linewidth=1.0, alpha=0.45)

    for angle, val, err, n in zip(angles[:-1], values, errs, ns):
        if np.isnan(val) or n <= 1:
            continue
        ax.plot([angle, angle], [val - err, val + err],
                color=color, linewidth=1.8, alpha=0.55, solid_capstyle="round")

    span = y_max - y_min
    for angle, val, err, n in zip(angles[:-1], values, errs, ns):
        if np.isnan(val) or n == 0:
            ax.annotate("n=0", xy=(angle, y_min + span * 0.1),
                        ha="center", va="center", fontsize=7.5, color="#cc0000", weight="bold")
            continue
        r_label = val + err + span * 0.07
        label_color = "#aaaaaa" if n == 1 else "#444444"
        label_text  = f"n={n}*" if n == 1 else f"n={n}"
        ax.annotate(label_text, xy=(angle, r_label),
                    ha="center", va="center", fontsize=6.5, color=label_color)

    ax.set_xticks(angles[:-1])
    ax.set_xticklabels(domain_labels, size=8)
    ax.set_ylim(y_min, y_max)

    y_ticks = np.round(np.linspace(y_min, y_max, 5), 1)
    ax.set_yticks(y_ticks)
    ax.set_yticklabels([f"{v:.1f}{y_label_suffix}" for v in y_ticks], size=7)
    ax.grid(True, alpha=0.25)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    plt.tight_layout()
    plt.savefig(out_path, dpi=200, bbox_inches="tight")
    plt.close()
    print(f"  Radar chart saved -> {out_path}")


def plot_group_radar(
    all_results: dict,
    subjects: list[str],
    out_path: Path,
) -> None:
    domains   = list(DOMAIN_IDS)
    n_domains = len(domains)
    angles    = np.linspace(0, 2 * np.pi, n_domains, endpoint=False).tolist()
    angles   += angles[:1]

    domain_labels = [
        d.replace("_", " ").replace("impulsivity gratification", "Impulsivity /\nGratif.").title()
        for d in domains
    ]

    all_vals_flat = []
    normalized_sids = []
    raw_sids = []

    for sid in subjects:
        if sid not in all_results or not all_results[sid]:
            continue
        is_norm = any(
            v is not None and v.get("normalized", True)
            for v in all_results[sid].values()
        )
        if is_norm:
            normalized_sids.append(sid)
            for domain in domains:
                res = all_results[sid].get(domain)
                if res and not np.isnan(res["mean"].get(PRIMARY_FEATURE, np.nan)):
                    m = res["mean"][PRIMARY_FEATURE]
                    s = res["std"][PRIMARY_FEATURE]
                    if not np.isnan(m):
                        all_vals_flat.extend([m - s, m + s])
        else:
            raw_sids.append(sid)

    if raw_sids:
        print(f"\n  NOTE: {raw_sids} excluded from shared y-axis (insufficient baseline windows — "
              f"raw units reported, not z-score). Their subplot will use an independent axis.")

    if not all_vals_flat and not raw_sids:
        print("ERROR: No plottable data after pipeline. Check aligned CSVs.")
        return

    if all_vals_flat:
        y_min_norm = min(all_vals_flat) - 0.4
        y_max_norm = max(all_vals_flat) + 0.4
        y_min_norm = min(y_min_norm, -0.8)
        y_max_norm = max(y_max_norm, 1.0)
    else:
        y_min_norm, y_max_norm = -2.0, 2.0

    n_subs = len(subjects)
    fig, axes = plt.subplots(1, n_subs, figsize=(5.5 * n_subs, 6.5),
                             subplot_kw=dict(polar=True))
    if n_subs == 1:
        axes = [axes]

    fig.suptitle(
        f"N={n_subs} — Domain Activation (scl_mean, z-score vs. resting baseline)\n"
        "Full pipeline: Butterworth BPF · EMD tonic/phasic · ACC_THRESHOLD_HW=8800 motion gate",
        fontsize=11, weight="bold", y=1.04,
    )

    colors = ["#d62728", "#1f77b4", "#2ca02c", "#ff7f0e", "#9467bd"]

    for ax_idx, sid in enumerate(subjects):
        ax = axes[ax_idx]

        if sid not in all_results or not all_results[sid]:
            ax.set_title(f"{sid}\n(Pipeline failed)", size=11)
            continue

        res = all_results[sid]
        is_normalized = any(
            v is not None and v.get("normalized", True)
            for v in res.values()
        )

        values = []
        errs   = []
        ns     = []

        for domain in domains:
            d_res = res.get(domain)
            if d_res:
                val = d_res["mean"].get(PRIMARY_FEATURE, np.nan)
                values.append(val if val is not None else np.nan)
                errs.append(d_res["std"].get(PRIMARY_FEATURE, 0.0) or 0.0)
                ns.append(d_res["n"])
            else:
                values.append(np.nan)
                errs.append(0.0)
                ns.append(0)

        if is_normalized:
            y_min, y_max = y_min_norm, y_max_norm
            y_label_suffix = "σ"
            baseline_ref   = 0.0
        else:
            raw_vals = [v for v in values if not np.isnan(v)]
            y_min = min(raw_vals) * 0.9 if raw_vals else 0
            y_max = max(raw_vals) * 1.1 if raw_vals else 1
            y_label_suffix = " (raw)"
            baseline_ref   = None

        color = colors[ax_idx % len(colors)]
        values_plot = values + [values[0]]

        ax.plot(angles, values_plot, linewidth=2.0, color=color)

        if not np.isnan(values).any():
            ax.fill(angles, values_plot, color=color, alpha=0.18)

        if baseline_ref is not None:
            ax.plot(angles, [baseline_ref] * len(angles), "k--", linewidth=1.0, alpha=0.45)

        span = y_max - y_min
        for angle, val, err, n in zip(angles[:-1], values, errs, ns):
            if np.isnan(val) or n <= 1:
                continue
            ax.plot([angle, angle], [val - err, val + err],
                    color=color, linewidth=1.8, alpha=0.55, solid_capstyle="round")

        for angle, val, err, n in zip(angles[:-1], values, errs, ns):
            if np.isnan(val) or n == 0:
                ax.annotate("n=0", xy=(angle, y_min + span * 0.1),
                            ha="center", va="center", fontsize=6.5, color="#cc0000")
                continue
            r_label = val + err + span * 0.07
            label_color = "#aaaaaa" if n == 1 else "#444444"
            label_text  = f"n={n}*" if n == 1 else f"n={n}"
            ax.annotate(label_text, xy=(angle, r_label),
                        ha="center", va="center", fontsize=6.5, color=label_color)

        ax.set_xticks(angles[:-1])
        ax.set_xticklabels(domain_labels, size=8)
        ax.set_ylim(y_min, y_max)

        y_ticks = np.round(np.linspace(y_min, y_max, 5), 1)
        ax.set_yticks(y_ticks)
        ax.set_yticklabels([f"{v:.1f}{y_label_suffix}" for v in y_ticks], size=7)

        title_suffix = "\n[RAW UNITS - baseline n<4]" if not is_normalized else ""
        ax.set_title(f"Subject {sid}{title_suffix}", size=11, weight="bold", pad=20)
        ax.grid(True, alpha=0.25)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    plt.tight_layout()
    plt.savefig(out_path, dpi=200, bbox_inches="tight")
    plt.close()
    print(f"\n  Group radar chart saved -> {out_path}")
