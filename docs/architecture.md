# System Architecture

PULSE separates sensor capture, interactive stimulus delivery, and offline physiological modeling into decoupled processes synchronized through host wall-clock Unix timestamps (`unix_ts_ms`). This keeps high-frequency serial capture non-blocking during 60 FPS gameplay and makes every processing stage inspectable through CSV and JSON artifacts.

## End-to-End Data Flow

![Activity Diagram](<./Activity Diagram.jpeg>)

Live orchestration runs from a single entry point (`run_session.py`), which executes:
1. Subject ID guard.
2. Optional pre-session hardware check (`scripts/hardware_checks/pre_session_check.py`).
3. Concurrent launch of `serial_reader.py` (exclusive serial port owner) and `python -m src.game.main`.
4. Background live monitor thread evaluating 5 s sliding telemetry windows every 1 s and writing `quality_log.csv` every 5 s.
5. Automatic post-session alignment (`src/align_signals.py`), feature extraction (`scripts/analysis/per_subject_features.py`), verdict computation (`quality.json`), and Markdown/radar reporting.

---

## Hardware Stack & Wiring

Sensors mount on the participant's **non-dominant hand** while the dominant hand operates the keyboard:

| Component | MCU Pin / Bus | Configuration | Anatomical Placement |
|---|---|---|---|
| **Espressif ESP32-WROOM-32** | USB-UART (CP2102) | 64-bit timer interrupt (`15000 us` = **66.67 Hz**), `115200` baud `8-N-1` | Wrist / tabletop breadboard |
| **Analog Optical Pulse Sensor (525 nm)** | `GPIO35` (`ADC1_CH7`) | 12-bit ADC (`0`–`4095`), powered at `3.3 V` | Index fingertip |
| **Seeed Studio Grove GSR** | `GPIO34` (`ADC1_CH6`) | 12-bit ADC (`0`–`4095`), powered strictly at `3.3 V` (never `5 V`) | Middle & ring finger proximal phalanges |
| **TDK InvenSense MPU6050 IMU** | `GPIO21` (SDA), `GPIO22` (SCL) | Hardware I2C (`0x68`, `AD0 -> GND`), raw `int16` 3-axis acceleration | Dorsal surface of the sensor hand |

**Design notes:**
* Assigning both analog sensors to `ADC1` (`GPIO34`, `GPIO35`) avoids conflicts with the ESP32 Wi-Fi/Bluetooth controller (`ADC2`).
* An early I2C `MAX30102` pulse module was replaced with the analog optical Pulse Sensor after reverse polarity bring up damage.
* The Grove GSR voltage divider circuit lowers its raw ADC voltage as skin conductance rises.

---

## Transport, Bridge & Clock Synchronization

### Single-Port-Owner Transport
Serial ports only permit one open handle per process. To prevent port contention between the data recorder and the game's live Domain 7 biofeedback meter, ownership is strictly separated:
1. `src/hardware/serial_reader.py` opens the serial port exclusively, discards the first `2.0 s` of bootloader junk, validates 7-column integer rows and hardware bounds (`0`–`4095` for ADC, `int16` for accelerometer), stamps `unix_ts_ms`, flushes every `1 s` (`fsync` every `5 s`), and handles disconnects with automatic reconnect backoff up to `60 s`.
2. `serial_reader.py` forwards validated CSV lines over **localhost UDP** (`127.0.0.1:5087`).
3. The Pygame engine uses `BridgeInterface` (`src/game/bridge_interface.py`) implementations:
   * **`SerialBridge`** (`src/game/sensor_bridge.py`): Default live bridge reading the UDP feed (or direct serial port when `src.game.main` runs standalone).
   * **`ReplayBridge`** (`src/game/sensor_replay.py`): Replays or live-tails recorded sensor CSV files.
   * **`StubBridge`**: Safe no-telemetry fallback when running headless tests or without hardware.

### Host Clock Synchronization (`unix_ts_ms`)
The ESP32 firmware outputs relative device uptime (`millis()`), which drifts relative to host time. Instead of synchronizing clocks over serial, `serial_reader.py` attaches the host PC's Unix epoch millisecond clock (`unix_ts_ms`) on packet arrival, and `EventLogger` (`src/game/event_logger.py`) records behavioral events on that same clock (`int(time.time_ns() // 1_000_000)`). After a session ends, `src/align_signals.py` joins both files directly on `unix_ts_ms`.

---

## Data Formats & Schemas

### 1. Firmware Serial Output (7 columns)
```text
sample_idx,timestamp_ms,pulse_raw,gsr_raw,acc_x,acc_y,acc_z
```

### 2. Recorded Raw Telemetry (`outputs/raw/{subject}_raw_{ts}.csv`, 8 columns)
Adds PC-side arrival time (`unix_ts_ms`). Reconnects, rate warnings, and clock anomalies are written separately to `{subject}_stream_events.csv` so malformed lines never pollute telemetry.

### 3. Game Event Log (`outputs/game_logs/{subject}_{ts}/events.csv`, 9 columns)
| Column | Type | Description |
|---|---|---|
| `unix_ts_ms` | `int` | Host Unix epoch milliseconds (alignment join key) |
| `event_type` | `str` | State / action marker (`SYNC_PULSE`, `BASELINE_START`, `SCENARIO_PRIMING`, `DECISION_PRESENTED`, `OPTION_SELECTED`, `TIMEOUT_NO_RESPONSE`, `MATH_ANSWER`, `BART_*`, `REWARD_*`, `DECEPTION_TRIGGER`, `FOCUS_*`, `CLOCK_ANOMALY`, etc.) |
| `domain` | `str` | Canonical ID from `src/domains.py` (or empty on session-level rows) |
| `scenario_id` | `str` | Scenario identifier (e.g., `academic_pressure_a`) |
| `choice_data` | `str` | JSON choice payload (`{}` when absent) |
| `key_pressed` | `int` | Keyboard key (`1`–`4`) |
| `option_index` | `int` | 0-based selected option index |
| `response_time_ms` | `int` | Monotonic reaction latency in milliseconds |
| `metadata` | `str` | JSON object holding per-item latencies, BART hazard curves, or bridge info |

A companion `domain_order.json` logs the randomized seed and domain presentation sequence.

### 4. Aligned Session Table (`outputs/aligned/{subject}_aligned.csv`)
Combines the 8 sensor columns with `active_domain`, `active_scenario`, and `last_event_type` derived chronologically from `events.csv`.

### 5. Per-Session Outputs
* `outputs/quality/{subject}_quality_log.csv`: 5-second rolling channel health log (`gsr`, `ppg`, `acc`, `stream` states).
* `outputs/quality/{subject}_quality.json`: Session verdict, contact status, channel OK percentages, overrides, and stream gaps.
* `outputs/features/domain/{subject}_domain_features.csv`: Domain-level mean and standard deviation across the 9 physiological features.
* `outputs/reports/{subject}/{subject}_radar.png` & `{subject}_summary.md`: Dual-panel report (PPG + GSR) with verdict, exclusions, and radar plot.

---

## Codebase Layout

```text
├── firmware/firmware.ino                  # ESP32 66.67 Hz sampling sketch (ADC + I2C)
├── run_session.py                         # Main session orchestrator & watchdog
├── src/
│   ├── domains.py                         # Single source of truth for the 7 behavioral domains
│   ├── align_signals.py                   # Post-session join on unix_ts_ms
│   ├── hardware/serial_reader.py          # Single-port serial logger + UDP broadcaster
│   ├── game/
│   │   ├── main.py                        # Standalone Pygame entry point
│   │   ├── engine*.py                     # 10-state engine, timer floors, input routing
│   │   ├── scenarios.py, scenario_logic.py# 14 scenarios & MIST/BART/Delay/Reward runners
│   │   ├── ui*.py, skins/*, audio.py      # 1280x720 renderer, 14 domain skins, 70 Hz drone
│   │   ├── sensor_*.py, bridge_interface.py # UDP/serial, replay, and stub sensor bridges
│   │   ├── constants.py, event_logger.py  # Timing constants, color tokens, 9-column CSV logger
│   └── pipeline/
│       ├── preprocess.py, features.py     # Butterworth BPF, median IBI, EDA EMD, 9 features
│       ├── normalize.py, classifier.py    # Baseline z-score & Random Forest LOSO training
│       ├── threshold_detector.py          # Real-time SCR (mu + 2*sigma) & HR (+/-10%) flags
│       ├── signal_quality*.py             # Live channel diagnostics & frozen threshold config
│       └── wesad_loader.py, hardware_loader.py, run_pipeline.py
├── scripts/
│   ├── analysis/                          # per_subject_features.py, group_report.py, ROC plots
│   ├── hardware_checks/                   # pre_session_check.py, extract_hw_features.py, go/no-go
│   └── training/                          # WESAD and hardware LOSO training & zero-shot eval
├── validation/                            # Standalone M2 firmware/signal verification suite
└── tests/
    ├── game/                              # 14 test modules (122 unit & UI integration tests)
    └── pipeline/                          # 5 test modules (35 preprocessing & fault-injection tests)
```

---

## Operating Environment & CLI Reference

### Platform Split (Windows & WSL2)
On Windows workstations restricted by Application Control policies that block native scientific C-extension DLLs (`numpy`, `scipy`, `scikit-learn`), serial acquisition and Pygame execute in Windows Python while preprocessing, analysis, and ML training run in WSL2 Ubuntu against the same repository tree (using `usbipd-win` when streaming `/dev/ttyUSB0` directly inside WSL2).

### Common Commands
```bash
# Run full supervised participant session (pre-check gate + capture + game + report)
uv run python run_session.py --subject S01 --check

# Rehearsal session with shortened 10 s baseline and windowed display
uv run python run_session.py --subject S01 --fast-baseline --no-fullscreen

# Run standalone pre-session hardware verification gate
uv run python scripts/hardware_checks/pre_session_check.py --subject S01

# Run offline post-session alignment and domain mapping
uv run python src/align_signals.py --sensor-csv outputs/raw/S01_raw.csv --events-csv outputs/game_logs/S01_12345/events.csv --output-csv outputs/aligned/S01_aligned.csv
uv run python scripts/analysis/domain_activation_map.py --subjects S01 S02 S03

# Generate multi-subject group radar chart & CSV summary
uv run python scripts/analysis/group_report.py

# Run standalone game in decoupled headless/stub or single-domain mode
uv run python -m src.game.main --subject S01 --bridge stub --fast-baseline --domain social_evaluation

# Run test suite and type/lint checks (WSL2 or unlocked Python environment)
uv run pytest -q
uv run mypy src/
uv run ruff check src/ tests/
```
