"""Compatibility wrapper delegating per-subject domain analysis to per_subject_features.py."""
from __future__ import annotations

import sys
import os
import argparse
import numpy as np
import pandas as pd

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ROOT / "src" / "pipeline"))
sys.path.insert(0, str(_ROOT / "src"))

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

    win_samp   = int(WINDOW_S * fs)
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

        scr_max_amp = float(np.max(scr_w)) if n_peaks > 0 else 0.0
        scr_energy  = float(np.sum(scr_w ** 2))
        scr_epeak   = scr_energy / n_peaks if n_peaks > 0 else 0.0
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


def process_subject(aligned_csv: Path, subject_id: str) -> dict:
    print(f"\n[{subject_id}] Reading {aligned_csv.name}  ({aligned_csv.stat().st_size // 1024} KB)")
    df = pd.read_csv(aligned_csv)

    ts_sample = df["unix_ts_ms"].dropna().iloc[500]
    if ts_sample < 1e12:
        print(f"  WARNING: unix_ts_ms value {ts_sample:.0f} looks like relative time, not epoch ms.")

    all_domains = ["baseline"] + list(DOMAIN_IDS)
    raw_features: dict[str, pd.DataFrame] = {}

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
            continue

        valid = feat_df.dropna(subset=[PRIMARY_FEATURE, "mean_hr"])
        print(f"-> {len(valid)}/{len(feat_df)} valid windows  "
              f"(art_frac_mean={feat_df['art_frac'].mean():.1%})")

        if len(valid) >= MIN_VALID_WINDOWS:
            raw_features[domain] = valid

    if "baseline" not in raw_features:
        print(f"  [{subject_id}] ERROR — no valid baseline windows. Cannot normalize.")
        return {}

    n_base = len(raw_features["baseline"])
    base_df = raw_features["baseline"][FEATURE_COLS]
    baseline_mu = base_df.mean()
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
                "mean": feat_df.mean().to_dict(),
                "std":  feat_df.std(ddof=1).to_dict() if len(feat_df) > 1
                        else {f: 0.0 for f in FEATURE_COLS},
                "n":    len(feat_df),
                "normalized": False,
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

    results: dict = {}
    for domain in DOMAIN_IDS:
        if domain not in raw_features:
            results[domain] = None
            continue

        feat_df = raw_features[domain][FEATURE_COLS]
        normalized = (feat_df - baseline_mu) / safe_sigma

        results[domain] = {
            "mean": normalized.mean().to_dict(),
            "std":  normalized.std(ddof=1).to_dict() if len(normalized) > 1
                    else {f: 0.0 for f in FEATURE_COLS},
            "n":    len(normalized),
            "normalized": True,
        }

    return results


def plot_radar(all_results: dict, subjects: list[str], out_path: Path) -> None:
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
        f"N={n_subs} Pilot Feasibility — Domain Activation (scl_mean, z-score vs. resting baseline)\n"
        "Full pipeline: Butterworth BPF · EMD tonic/phasic · ACC_THRESHOLD_HW=8800 motion gate",
        fontsize=11, weight="bold", y=1.04
    )

    colors = ["#d62728", "#1f77b4", "#2ca02c"]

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
            baseline_ref = 0.0
        else:
            raw_vals = [v for v in values if not np.isnan(v)]
            y_min = min(raw_vals) * 0.9 if raw_vals else 0
            y_max = max(raw_vals) * 1.1 if raw_vals else 1
            y_label_suffix = " (raw)"
            baseline_ref = None

        color = colors[ax_idx % len(colors)]
        values_plot = [v if not np.isnan(v) else 0.0 for v in values] + \
                      [values[0] if not np.isnan(values[0]) else 0.0]

        ax.plot(angles, values_plot, linewidth=2.0, color=color)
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
    print(f"\n  Radar chart saved -> {out_path}")


def save_summary_csv(all_results: dict, subjects: list[str], out_path: Path) -> None:
    records = []
    for sid in subjects:
        if sid not in all_results:
            continue
        for domain in DOMAIN_IDS:
            res = all_results[sid].get(domain)
            if res is None:
                row = {"subject": sid, "domain": domain, "n_windows": 0}
                for c in FEATURE_COLS:
                    row[f"mean_{c}"] = np.nan
                    row[f"std_{c}"]  = np.nan
            else:
                row = {"subject": sid, "domain": domain, "n_windows": res["n"]}
                for c in FEATURE_COLS:
                    row[f"mean_{c}"] = res["mean"].get(c, np.nan)
                    row[f"std_{c}"]  = res["std"].get(c, np.nan)
            records.append(row)

    df = pd.DataFrame(records)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_path, index=False, float_format="%.4f")
    print(f"  Feature summary CSV saved -> {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Pulse domain activation map — full validated pipeline"
    )
    parser.add_argument("--subjects",     nargs="+", default=["S01", "S02", "S03"])
    parser.add_argument("--aligned-dir",  type=Path, default=Path("outputs/aligned"))
    parser.add_argument("--out",          type=Path, default=Path("outputs/domain_map.png"))
    parser.add_argument("--summary-csv",  type=Path, default=Path("outputs/domain_map_feature_summary.csv"))
    args = parser.parse_args()

    print("Pulse — Domain Activation Map (Full Validated Pipeline)")
    print("=" * 60)
    print(f"  ACC motion threshold : {ACC_THRESHOLD_HW:.0f}  (hardware ADC int16 scale)")
    print(f"  Sampling rate        : {HW_FS:.4f} Hz")
    print(f"  Window / Stride      : {WINDOW_S:.0f}s / {STRIDE_S:.0f}s")
    print(f"  Max artifact frac    : {MAX_ART_FRAC:.0%}")
    print(f"  Primary metric       : {PRIMARY_FEATURE}  (Gini rank #1 from WESAD RF)")
    print(f"  Normalization        : within-subject z-score vs. resting baseline")
    print(f"  Subjects             : {args.subjects}")

    all_results: dict = {}
    for sid in args.subjects:
        csv_path = args.aligned_dir / f"{sid}_aligned.csv"
        if not csv_path.exists():
            print(f"\n[{sid}] SKIP — {csv_path} not found")
            continue
        all_results[sid] = process_subject(csv_path, sid)

    plot_radar(all_results, args.subjects, args.out)
    save_summary_csv(all_results, args.subjects, args.summary_csv)

    print("\nDone.")


if __name__ == "__main__":
    main()
