"""Phase 3.1 protocol condition labels mapped to WESAD binary label integers."""

CONDITION_LABELS = ["baseline", "mental_arithmetic", "stroop"]

CONDITION_TO_LABEL = {
    "baseline":           1,
    "mental_arithmetic":  2,
    "stroop":             2,
}

LABEL_TO_NAME = {
    1: "baseline",
    2: "stress",
}

CONDITION_DURATION_S = {
    "baseline":           180,
    "mental_arithmetic":  180,
    "stroop":             120,
}

TOTAL_SESSION_S = sum(CONDITION_DURATION_S.values())
