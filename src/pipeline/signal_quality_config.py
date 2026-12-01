"""Centralized signal-quality and session-gate thresholds for hardware validation."""

T2_STARTUP_DISCARD_S: float = 2.0

T3_STALL_WARN_S: float = 5.0

T4_STALL_LOST_S: float = 60.0

T5_RECONNECT_WAIT_S: float = 1.0
T5_RECONNECT_RETRY_S: float = 2.0
T5_RECONNECT_TIMEOUT_S: float = 60.0

T6_FLUSH_INTERVAL_S: float = 1.0
T6_FSYNC_INTERVAL_S: float = 5.0

T7_BRIDGE_NO_DATA_S: float = 3.0

T8_RATE_WARN_LOW_HZ: float = 60.0
T8_RATE_WARN_HIGH_HZ: float = 75.0
T8_RATE_STALL_LOW_HZ: float = 30.0
T8_RATE_WINDOW_S: float = 5.0

T9_CLOCK_ANOMALY_MS: float = 100.0


G1_RAIL_FRAC: float = 0.01

G2_DEAD_MEDIAN: float = 20.0

G3_FLAT_SD_WINDOW_S: float = 15.0
G3_FLAT_SD_MIN: float = 2.0

G4_STEP_WINDOW_LAST_S: float = 1.0
G4_STEP_WINDOW_PREV_S: float = 3.0
G4_STEP_THRESHOLD_FRAC: float = 0.25
G4_STEP_EXCLUDE_S: float = 5.0

G5_DRIFT_WINDOW_S: float = 30.0
G5_DRIFT_THRESHOLD_FRAC: float = 0.30

G6_CONTACT_DROP_MIN: float = 0.30
G6_CONTACT_ON_S: float = 10.0
G6_CONTACT_AIR_S: float = 10.0

FORBIDDEN_REPORT_WORDS: tuple[str, ...] = (
    "stressed",
    "relaxed",
    "calm",
    "aroused",
    "more stress",
    "less stress",
    "higher stress",
    "lower stress",
)


P1_SAT_FRAC: float = 0.01

P2_AMP_MIN: float = 15.0
P2_AMP_WINDOW_S: float = 5.0
P2_AMP_MEDIAN_WINDOWS: int = 3

P3_HR_GATE_LOW_BPM: float = 50.0
P3_HR_GATE_HIGH_BPM: float = 120.0
P3_HR_SESSION_LOW_BPM: float = 40.0
P3_HR_SESSION_HIGH_BPM: float = 160.0
P3_HR_WINDOW_S: float = 15.0

P4_IBI_SURVIVAL_MIN: float = 0.70

P5_NO_PULSE_BANNER_S: float = 10.0


ACC_RAIL_VALUE: int = 32767
ACC_RAIL_VALUE_NEG: int = -32768

ACC_FLAT_SPREAD_MIN: float = 5.0

ACC_MOTION_ART_FRAC_MAX: float = 0.50

IMU_GRAVITY_MIN: float = 1000.0


S1_WINDOW_OK_FRAC_GSR: float = 0.80
S1_WINDOW_OK_FRAC_PPG: float = 0.80


QUALITY_LOG_INTERVAL_S: float = 5.0

VERDICT_ACCEPT_PPG_OK_FRAC: float = 0.80
VERDICT_ACCEPT_DOMAINS_MIN: int = 6
VERDICT_ACCEPT_BASELINE_MIN: int = 4

VERDICT_LIMITS_PPG_OK_FRAC: float = 0.60
VERDICT_LIMITS_DOMAINS_MIN: int = 4

VERDICT_REJECT_STREAM_LOST_S: float = 60.0

RESERVED_ID_RANGE_START: int = 90
RESERVED_ID_RANGE_END: int = 99
RETIRED_IDS: tuple[str, ...] = ("S09",)
