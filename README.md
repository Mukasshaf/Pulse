# PULSE: Wearable Biosensing & Gamified Stress Activation Mapping

PULSE is a closed-loop physiological sensing and behavioral simulation platform built for participants aged 15–25 years. It synchronously samples fingertip photoplethysmography (PPG), galvanic skin response (GSR), and 3-axis hand motion (`MPU6050`) on an `ESP32-WROOM-32` at **66.67 Hz**, aligns telemetry on a shared host Unix millisecond clock (`unix_ts_ms`) with a keyboard-controlled 14-scenario **Pygame** simulation across **7 behavioral domains**, and generates quality-audited, within-subject autonomic activation reports without clinical diagnosis claims.

---

## How It Works

![Architectural Diagram ](<docs/Architecture_Diagram.png>)

1. **Single Port Owner Acquisition:** `serial_reader.py` exclusively owns the USB serial port, rejects malformed frames, attaches host `unix_ts_ms`, forwards samples to Pygame over localhost UDP (`127.0.0.1:5087`) and logs stream continuity.
2. **Time Locked Behavioral Simulation:** Pygame enforces a 180 s resting baseline, reading floors on scenario priming (`20 s`) and `40`–`45 s` commit and hold decision windows so quick key presses never break 60-second HRV window requirements.
3. **Preprocessing & Quality Guardrails:** Raw signals pass through a `0.5`–`5.0 Hz` Butterworth bandpass filter, 5-beat median IBI cleaning, NeuroKit2 tonic/phasic EDA decomposition, and an `MPU6050` variance motion gate (`ACC_THRESHOLD_HW = 8800.0`). Live quality checks (`signal_quality.py`) flag dead, saturated, or flat channels and assign each session a formal verdict (`ACCEPTED`, `ACCEPTED WITH LIMITS`, or `REJECTED`).
4. **Within Subject Profiling & Classification:** Features are z-scored against each participant's own resting baseline (falling back to raw units when fewer than 4 clean baseline windows survive) and evaluated with a Random Forest classifier under Leave-One-Subject-Out (LOSO) cross-validation.

---

## Key Validation Results

Evaluated strictly under **Leave-One-Subject-Out (LOSO)** cross-validation to prevent overlapping-window data leakage:

| Evaluation Stage | Dataset / Cohort | Accuracy | Macro F1 | ROC AUC |
|---|---|---|---|---|
| **WESAD Benchmark (Phase 1)** | 15 subjects (`807` windows) | `95.91%` | `0.9503` | `0.986` |
| **Hardware LOSO Calibration (M3 Gate)** | 4 subjects `HW01`–`HW04` (`42` windows) | `88.10%` | `0.8635 ± 0.2027` | `0.902` |


* **Hardware Reliability (`M2`):** `66.67 Hz` fixed sampling with `0.01%` frame drop over 5-minute (`20,000`-sample) continuous bench captures.
* **Margin Classifier Robustness:** Under cross-subject LOSO on WESAD, RBF-SVM collapsed to `0.083` stress sensitivity (`0.534` AUC), whereas Random Forest maintained generalized separation (`0.9004` sensitivity on full LOSO; `0.986` AUC).

![Classifier ROC Comparison](outputs/plots/roc_combined.png)

---

## Documentation

| Document | Contents |
|---|---|
| [System Architecture](docs/architecture.md) | Hardware wiring & pinout, firmware schema, single-port UDP/CSV transport, data formats, CLI reference, and codebase layout |
| [Behavioral Domains & Protocol](docs/behavioral-domains.md) | Session timing rules, sensory constraints, Domain 7 live IMU composure bar, and all 7 domains / 14 scenarios |
| [Signal Processing, Guardrails & ML](docs/signal-processing-and-ml.md) | Filtering, IBI cleaning, EDA decomposition, motion gating, 9 features, normalization guards, live channel verdicts, and LOSO modeling |
| [Validation & Empirical Results](docs/validation-and-results.md) | WESAD benchmark metrics, M2 bring-up checks, M3 hardware LOSO calibration, pilot/guardrail verification, and known limitations |

---

## Quickstart

### Prerequisites
* **Python 3.12+** (Python 3.13 recommended) and [`uv`](https://docs.astral.sh/uv/)
* **Hardware:** Espressif ESP32-WROOM-32 running `firmware/firmware.ino` with Analog Pulse Sensor (`GPIO35`), Grove GSR (`GPIO34` at `3.3 V`), and `MPU6050` (`GPIO21`/`GPIO22`, I2C `0x68`)

### Installation
```bash
uv sync
```

> **Windows Note:** Where Windows Application Control restricts compiled scientific DLLs (`numpy`, `scipy`, `scikit-learn`), run serial acquisition and Pygame on Windows and execute signal preprocessing, reporting and `pytest` inside WSL2 against the same repository directory or run everything inside WSL.

### Running Sessions & Offline Analysis
```bash
# Run a full session (pre-session sensor check + recording + game + alignment + report)
uv run python run_session.py --subject S01 --check

# Rehearsal session with shortened 10 s baseline in windowed mode
uv run python run_session.py --subject S01 --fast-baseline --no-fullscreen

# Run standalone pre-session hardware gate
uv run python scripts/hardware_checks/pre_session_check.py --subject S01

# Run multi-subject group radar report across completed domain feature CSVs
uv run python scripts/analysis/group_report.py

# Run automated test suite and static checks
uv run pytest -q
uv run mypy src/
uv run ruff check src/ tests/
```

---

## Repository Structure

```text
├── docs/                          # Project documentation (architecture, domains, signal/ML, results)
├── firmware/firmware.ino          # ESP32 66.67 Hz sampling sketch (PPG, GSR, MPU6050)
├── src/
│   ├── domains.py                 # Canonical definitions for the 7 behavioral domains
│   ├── align_signals.py           # Post-session join on host unix_ts_ms
│   ├── hardware/serial_reader.py  # Exclusive serial reader, CSV logger, and localhost UDP feed
│   ├── game/                      # 60 FPS Pygame engine, 14 scenario skins, bridges, event logger
│   └── pipeline/                  # Preprocessing, 9-feature extraction, quality guardrails, LOSO ML
├── scripts/
│   ├── analysis/                  # Per-subject reporting, group radar charts, ROC generation
│   ├── hardware_checks/           # Pre-session sensor gate and hardware go/no-go validation
│   └── training/                  # WESAD and hardware LOSO training and transfer checks
├── validation/                    # M2 firmware and signal verification scripts & reports
├── tests/                         # Pytest suite (game engine, signal pipeline, fault injection)
├── outputs/                       # Tracked benchmark plots, models, and metric summaries
├── pyproject.toml
└── run_session.py                 # End-to-end session CLI orchestrator
```
