# Signal Processing, Quality Guardrails & Machine Learning

PULSE converts noisy wearable telemetry into standardized physiological features through zero-phase digital filtering, beat-interval cleaning, electrodermal decomposition, accelerometer motion gating, real-time channel diagnostics, and within-subject baseline normalization.

---

## Biosignal Preprocessing (`src/pipeline/preprocess.py`)

### PPG & Inter-Beat Interval (IBI) Cleaning
1. **Bandpass Filter:** A 4th-order zero-phase Butterworth bandpass filter (`0.5` to `5.0 Hz`, corresponding to `30`–`300 BPM`) implemented via `scipy.signal.sosfiltfilt` removes respiratory baseline wander and high-frequency electrical noise. Both `fs=64.0 Hz` (WESAD BVP) and `fs=66.67 Hz` (`HW_FS` on custom ESP32 captures) are passed explicitly.
2. **Peak Detection:** `neurokit2.ppg_process()` locates systolic peaks.
3. **Two-Stage IBI Filter:**
   * **Physiological plausibility:** Discards intervals outside `[300 ms, 2000 ms]` (`30`–`200 BPM`).
   * **5-beat local median outlier filter:** Finger contact drops or motion bumps can miss a beat and double an IBI interval, artificially inflating time-domain HRV (`RMSSD`). For each interval, any beat deviating by `>= 30%` from the local 5-beat median (`ratio < 0.30`) is dropped before computing HRV metrics.

### EDA / GSR Decomposition
* `neurokit2.eda_process()` decomposes raw skin conductance into slow **tonic Skin Conductance Level (`SCL`)** and rapid **phasic Skin Conductance Responses (`SCR`)**, extracting phasic peaks above adaptive thresholds.

### Accelerometer Motion Gating
* Three-axis acceleration is converted to de-meaned magnitude `sqrt(x^2 + y^2 + z^2) - mean` and segmented into **1-second epochs**.
* An epoch is flagged as motion-contaminated when its variance exceeds the scale-specific threshold:
  * **`ACC_THRESHOLD = 50.0`** for WESAD normalized acceleration (`32 Hz`).
  * **`ACC_THRESHOLD_HW = 8800.0`** for raw 16-bit signed `MPU6050` integers (`66.67 Hz`, derived as ~3x resting capture variance).

---

## Feature Engineering & Normalization

### The 9 Locked Features (`FEATURE_COLS`)
A tenth candidate (`scl_slope`) scored the lowest Gini importance across independent runs and was removed, locking in 9 features across cardiac and electrodermal modalities:

| Modalities | Features | Definitions |
|---|---|---|
| **PPG / HRV (4)** | `mean_hr`, `rmssd`, `sdnn`, `pnn50` | Mean heart rate, root-mean-square successive differences, NN standard deviation, fraction of successive IBIs differing by `> 50 ms` |
| **GSR Phasic (4)** | `scr_count`, `scr_max_amp`, `scr_energy`, `scr_epeak` | Phasic peak count, max peak amplitude, cumulative phasic signal power (`sum(SCR^2)`), energy per SCR peak |
| **GSR Tonic (1)** | `scl_mean` | Mean tonic skin conductance level (`37.2%` hardware Gini weight, dominant classifier predictor) |

### Windowing Modes
* **Classifier Training & Evaluation (`src/pipeline/features.py`):** Uses **60-second windows** with a **30-second stride** (`50%` overlap), requiring `>= 4` valid IBIs and excluding windows exceeding `artifact_threshold` (`0.20` default on WESAD; adaptive rescue `[0.20, 0.50, 0.80, 1.00]` in `extract_hw_features.py` when noisy hardware baselines would otherwise yield zero baseline windows).
* **Per-Subject Domain Profiling (`scripts/analysis/per_subject_features.py`):** Uses **30-second windows** with a **15-second stride** inside each active domain slice, excluding windows with `> 50%` motion artifact fraction (`MAX_ART_FRAC`) or insufficient live signal quality (`S1` rule). Domains with zero valid windows stay `NaN` rather than filling `0.0`.

### Within-Subject Z-Score Normalization & Guards
Raw amplitudes differ widely across subjects, so features are standardized against each participant's own resting baseline (`normalize.py` and `per_subject_features.py`):

$$z = \frac{x - \mu_{\text{baseline}}}{\sigma_{\text{baseline}}}$$

Two safeguards prevent distorted scores on noisy recordings:
1. **`MIN_BASELINE_WINDOWS = 4`:** If fewer than 4 clean baseline windows pass motion screening, z-score normalization is skipped (`normalized = False`), metrics are reported in unnormalized raw units, and cross-subject comparison is blocked.
2. **`SIGMA_MIN_FRAC = 0.01`:** Near-constant baseline channels can produce near-zero standard deviation (`sigma`), causing extreme division explosions. In `per_subject_features.py`, any feature whose baseline `sigma` falls below `1%` of `|mu|` is clamped to `NaN` for that session rather than amplified.

---

## Real-Time Signal Quality Guardrails & Verdicts

To prevent corrupted electrodes or silent serial drops from entering analysis, `src/pipeline/signal_quality.py` and `src/pipeline/signal_quality_config.py` enforce continuous quality checks during acquisition (`run_session.py`) and pre-session setup (`scripts/hardware_checks/pre_session_check.py`). All thresholds live in `signal_quality_config.py`.

### Pre-Session Hardware Gate (`--check`)
Before launching a timed recording, the 60-second check evaluates:
1. **Stream (`5 s`):** Packet rate within `60`–`75 Hz` (`T8`) and non-railed ADC readings.
2. **IMU (`5 s`):** Non-railed (`-32768` / `32767`), non-flat (`>= 5` count spread), and gravity vector `>= 1000` on at least one axis.
3. **PPG (`15 s`):** Filtered 5th–95th percentile pulse amplitude `>= 15` counts (`P2`, averaged across 3 rolling windows so single motion spikes do not pass), saturation `< 1%`, and resting HR within `50`–`120 BPM`. Peak count alone is explicitly rejected as a presence check (`P6`).
4. **GSR Contact (`25 s`):** Compares `10 s` fingers-on median against `10 s` electrodes-in-air median, requiring at least a **`30%` relative count drop** (`G6`). If GSR fails or stays unverified, the operator may retry, abort, or proceed degraded with a logged reason (`override_reason`).

### Live Channel States (`5 s` windows logged every `5 s`)
* **GSR:** `OK`, `DRIFT_WARN` (`30 s` trend `> 30%`, usable), `INVALID_RAIL` (`>= 1%` at `0`/`4095`), `INVALID_DEAD` (median `< 20`), `INVALID_FLAT` (`15 s` SD `< 2.0`), `INVALID_STEP` (`>= 25%` jump across `1 s` vs `3 s`), `NO_DATA`.
* **PPG:** `OK`, `INVALID_SAT` (`>= 1%` at `0`/`4095`), `INVALID_NO_PULSE` (`p5`–`p95` amplitude `< 15`), `INVALID_HR` (session HR outside `40`–`160 BPM`), `NO_DATA`. If `< 70%` of IBIs survive filtering (`P4`), HRV metrics become `NaN` while `mean_hr` is retained.
* **ACC:** `OK`, `INVALID_RAIL`, `INVALID_FLAT`, `MOTION`.
* **Stream:** `OK`, `RATE_WARN` (`< 60` or `> 75 Hz`), `STALL` (`>= 5 s` no new data or `< 30 Hz`), `LOST` (`>= 60 s`).

### Session Verdicts (`outputs/quality/{subject}_quality.json`)
| Verdict | Criteria |
|---|---|
| **`ACCEPTED`** | GSR contact `VERIFIED`, `>= 80%` PPG windows `OK`, `>= 6/7` valid domains, `>= 4` baseline windows, and full baseline duration (`not fast_baseline`). |
| **`ACCEPTED WITH LIMITS`** | Between accepted and rejected bounds (e.g., `gsr_contact` is `UNVERIFIED`, `< 80%` PPG `OK`, `4`–`5` valid domains, or `--fast-baseline` rehearsal). |
| **`REJECTED`** | Fewer than `4/7` valid domains, `< 60%` PPG `OK` windows, or stream lost `> 60 s`. |

For `per_subject_features.py`, a 30-second domain window requires `>= 80%` overlapping quality rows in `OK` (or `OK`/`DRIFT_WARN` for GSR) when `quality_log.csv` is present, and radar charts are omitted whenever `< 4/7` domains are valid. Automated unit checks also enforce `FORBIDDEN_REPORT_WORDS` so reports never output unverified directional clinical claims (`stressed`, `relaxed`, `aroused`) while GSR polarity remains unconfirmed.

---

## Classification & Inference Layers

1. **Layer 1: Deterministic Onset Detector (`src/pipeline/threshold_detector.py`):** Flags acute arousal samples exceeding `mu_baseline + 2 * sigma_baseline` on phasic `SCR` (`> mu + 2*sigma`) or a `+/-10%` heart-rate deviation in rolling 10-second windows.
2. **Layer 2: Random Forest Classifier (`src/pipeline/classifier.py`):** Binary classifier (`baseline` vs. `stress`) tuned with `GridSearchCV` (`n_estimators` in `[50, 75, 100]`, `max_leaf_nodes` in `[9, 15, None]`, `min_samples_split` in `[5, 10]`).
   * **Leakage Prevention:** Evaluates strictly via **Leave-One-Subject-Out (LOSO)** cross-validation. Because 60-second windows overlap by 50%, random k-fold splits leak adjacent time windows across train and test sets and mask overfitting. Under LOSO, margin classifiers such as RBF-SVM collapsed (`0.083` sensitivity), making Random Forest the production choice.
   * **Target-Domain Calibration:** Due to electrical scale and placement differences between WESAD chest/wrist telemetry and custom finger hardware, models trained on WESAD are saved separately (`rf_loso.pkl`) from hardware-calibrated models (`hw_classifier.pkl`).
