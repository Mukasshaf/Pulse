# Validation & Empirical Results

PULSE was evaluated across four sequential stages: WESAD software benchmarking, custom ESP32 hardware bring-up, supervised hardware LOSO calibration, and gamified live sessions with automated quality verdicts.

---

## 1. WESAD Benchmark Validation (15 Subjects, 807 Windows)

Before deploying to custom sensors, the signal processing and classification pipeline was evaluated on subjects `S2`–`S11` and `S13`–`S17` from the WESAD dataset using **Leave-One-Subject-Out (LOSO)** cross-validation.

### Aggregate Classification Metrics
Tuned Random Forest configuration (`outputs/models/best_params_loso.json`: `n_estimators=75`, `max_leaf_nodes=9`, `min_samples_split=5`):

| Metric | Value | Notes |
|---|---|---|
| **Accuracy** | **0.9591** (`774 / 807`) | Confusion matrix: `557 TN`, `9 FP`, `24 FN`, `217 TP` |
| **Macro F1** | **0.9503** | Derived across all 15 held-out subjects (`outputs/results/loso_fold_results.csv`) |
| **Specificity** | **0.9841** (`557 / 566`) | Resting baseline recall |
| **Sensitivity** | **0.9004** (`217 / 241`) | Stress condition recall |
| **ROC AUC** | **0.986** | Evaluated across combined LOSO test predictions |

### Classifier Comparison
Under 5-fold pooled comparison (`outputs/results/model_comparison_loso.csv`) and LOSO ROC evaluation (`outputs/plots/roc_combined.png`), margin classifiers suffered severe cross-subject boundary collapse while Random Forest generalized consistently:

| Classifier | Pooled 5-Fold Accuracy | Pooled 5-Fold F1-Macro | Pooled Sensitivity | LOSO ROC AUC |
|---|---|---|---|---|
| **Random Forest** | **0.978** | **0.973** | **0.963** | **0.986** |
| **KNN (`k=5`)** | 0.983 | 0.979 | 0.946 | 0.963 |
| **SVM (RBF)** | 0.726 | 0.495 | **0.083** (collapse) | 0.534 |

### Layer 1 Real-Time Threshold Latency
Evaluated across the 15 WESAD subjects (`outputs/results/threshold_test_all.csv`) with a target onset latency of `<= 10 s`:
* **Heart rate (`+/-10%` 10 s rolling deviation):** Detected in `15/15` subjects; `14/15` within `<= 10 s` (`S13` at `17.08 s`).
* **Phasic SCR (`> mu + 2*sigma`):** Detected in `13/15` subjects; `11/15` within `<= 10 s` (flat EDA responders `S2` and `S3` did not trigger; `S14` triggered at `13.75 s` and `S17` at `26.75 s`).

![Preprocessing Validation](<../outputs/plots/preprocess_validation_S2.png>)

---

## 2. Embedded Hardware Bring-Up (`validation/reports/`)

Standalone captures evaluated signal continuity and filtering at the true `66.67 Hz` firmware loop (`SAMPLE_INTERVAL_US = 15000`):
* **Telemetry Drop Rate:** Continuous 300-second resting capture (`recorded_data_300s_2.csv`) logged `20,000` samples with only `2` missed samples (**`0.01%` drop rate**, zero manual tuning).
* **Beat Detection:** NeuroKit2 peak extraction at `66.67 Hz` achieved **`99.29%`–`100.0%` valid IBIs** (`400`–`1500 ms` range, resting mean `83.5`–`84.7 BPM`) across 120 s and 300 s captures.
* **Motion Isolation:** Using stationary-hand typing recordings (`moving1`–`7`, left hand types while right sensor hand rests) versus bilateral typing (`hand_typing1`–`2`), raw MPU6050 thresholding (`ACC_THRESHOLD_HW = 8800.0`) cleanly separated unilateral rest from actual sensor-limb movement.

---

## 3. Custom Hardware Validation & Zero-Shot Domain Gap

Four participants (`HW01`–`HW04`, `42` total windows: `13` baseline, `29` stress) completed an 8-minute calibration protocol (3-min baseline, mental arithmetic, color-word Stroop interference).

### Aggregate Hardware LOSO Results
Tuned Random Forest configuration (`outputs/results/hw_loso_results.json`: `n_estimators=50`, `max_leaf_nodes=9`, `min_samples_split=10`):

| Fold / Aggregate | Windows | Accuracy | F1-Macro | Specificity | Sensitivity | ROC AUC |
|---|---|---|---|---|---|---|
| `HW01` | `13` | `0.769` | `0.764` | `1.000` | `0.667` | `0.861` |
| `HW02` *(motion outlier)* | `7` | `0.857` | `0.462` | `0.000` | `1.000` | `0.500` |
| `HW03` | `12` | `0.917` | `0.899` | `0.750` | `1.000` | `0.969` |
| `HW04` | `10` | `1.000` | `1.000` | `1.000` | `1.000` | `1.000` |
| **Aggregate Hardware LOSO** | **`42`** | **`0.8810`** | **`0.8635 ± 0.2027`** | **`0.8462`** | **`0.8966`** | **`0.902`** |

* Cleared the `M3` validation gate (`F1-macro >= 0.65`) and saved the calibrated model to `outputs/models/hw_classifier.pkl`.
* **Zero-Shot Transfer Gap:** Evaluating the WESAD wrist-trained classifier directly on custom finger hardware without retraining dropped performance to **`0.4643` F1-macro** (`0.4857` accuracy, `0.22` stress recall), confirming that chest/wrist clinical sensors and finger voltage-divider circuits require domain-specific training.
* **Gini Feature Importance (Hardware LOSO):** Electrodermal metrics carry the majority of classification weight: `scl_mean` (**`37.16%`**), `scr_energy` (`14.88%`), `scr_epeak` (`13.40%`), `scr_count` (`8.29%`), `sdnn` (`7.23%`), `scr_max_amp` (`5.86%`), `rmssd` (`5.27%`), `pnn50` (`4.40%`), and `mean_hr` (`3.52%`).

![Combined ROC Curves](<../outputs/plots/roc_combined.png>)

---

## 4. Gamified Pilot & Quality-Audited Runs

Integrated gameplay and live capture sessions validated alignment, normalization safety, and channel guardrails:
* **N=3 Feasibility Pilot (`S01`–`S03`, `outputs/domain_map.png`):** Verified end-to-end `unix_ts_ms` alignment and per-subject domain profiling. Motion artifacts during `S02`'s baseline left only `2/8` clean windows, motivating the `MIN_BASELINE_WINDOWS = 4` raw-unit fallback and `SIGMA_MIN_FRAC = 0.01` zero-division guard.
* **Expanded Pilot & Quality Gate Verification:** Subsequent sessions (`S04`–`S07`) and guardrailed runs verified automatic exclusions and session verdicts, including `S08` (`ACCEPTED WITH LIMITS`, `100%` PPG `OK`, `7/7` valid domains, GSR watermarked `UNVERIFIED`) and `S16` (`REJECTED`, `56.5%` PPG `OK`, `28.4%` GSR `OK`, `4/7` valid domains).

![Pilot Domain Activation Radar](<../outputs/domain_map.png>)

---

## Automated Software & Guardrail Verification

The `tests/` suite covers unit, protocol, integration, and synthetic fault-injection checks:
* **Game Engine (`tests/game/`, 14 modules / 122 tests):** State transitions, exposure floors, keyboard input isolation, MIST/BART/Delay/Reward runners, bridge fallback/replay behavior, palette compliance, and CSV logger flushing.
* **Pipeline & Signal Quality (`tests/pipeline/`, 5 modules / 35 tests):** Feature shapes, preprocessing stability, single-source threshold checks, synthetic fault-injection tests covering `F01`–`F15` (dead/flat/railed GSR, missing pulse, saturated PPG, serial port disconnect/reconnect, junk startup lines, and `60 s` stream loss session rejection), and report forbidden-word linting.

---

## Known Limitations

1. **Unconfirmed GSR Polarity Convention:** The Grove GSR voltage-divider output drops when skin conductance increases, and `decompose_eda` sign handling relative to final z-score direction requires a controlled bench test before making directional physiological claims ("higher" vs. "lower" arousal). Session reports therefore present `scl_mean` z-scores neutrally.
2. **Domain 7 Composure vs. Motion Gate Conflict:** The `social_evaluation` domain monitors hand tremor via accelerometer variance, while the offline pipeline uses `ACC_THRESHOLD_HW = 8800.0` to reject movement-contaminated epochs. Heavy participant tremor during `social_evaluation` (seen in `S03`) can trigger offline window exclusion unless domain-specific motion handling is applied.
3. **Intermittent Low-Contrast GSR Hardware Contact:** Across later bench checks, the GSR electrodes occasionally produced small contact-vs-air shifts (`9%`–`16%` drop vs. earlier `59%`–`81%`), which is why the pre-session gate flags `GSR UNVERIFIED` and separates PPG and GSR report panels instead of silently mixing unverified EDA metrics.
4. **WESAD Wrist Motion Inversion:** On WESAD wrist BVP recordings, spoken-speech arm movements during TSST introduced extra beat detections that raised stress `RMSSD` relative to rest; the hardware-calibrated fingertip setup eliminates speaking-gesture wrist sway, though any Domain 7 tremor still warrants independent verification.
