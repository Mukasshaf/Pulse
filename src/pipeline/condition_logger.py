"""Log Phase 3.1 protocol condition transition timestamps using the shared Unix clock."""
import csv
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from condition_labels import CONDITION_DURATION_S, CONDITION_LABELS


def run_session(subject_id: str, output_path: str) -> None:
    rows: list[tuple[str, str | int, str | int]] = [("condition", "start_unix_ms", "end_unix_ms")]
    t_ms = int(time.time() * 1000)

    print(f"\n[condition_logger] Subject: {subject_id}")
    print(f"[condition_logger] Total session: "
          f"{sum(CONDITION_DURATION_S.values())}s "
          f"({sum(CONDITION_DURATION_S.values())//60} min)\n")

    for condition in CONDITION_LABELS:
        duration_s = CONDITION_DURATION_S[condition]
        end_ms = t_ms + duration_s * 1000

        print(f">>> [{condition.upper()}] — starts NOW. "
              f"Duration: {duration_s}s ({duration_s//60}m {duration_s%60}s). "
              f"Cue the participant.")

        rows.append((condition, t_ms, end_ms))

        target = time.time() + duration_s
        while time.time() < target:
            remaining = target - time.time()
            if remaining % 30 < 0.1 and remaining > 5:
                print(f"    [{condition}] {int(remaining)}s remaining ...")
            time.sleep(0.05)

        t_ms = end_ms
        print(f"    [{condition}] DONE.\n")

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, "w", newline="") as f:
        csv.writer(f).writerows(rows)

    print("[condition_logger] Session complete.")
    print(f"[condition_logger] Condition log written -> {output_path}")


if __name__ == "__main__":
    subject_id  = sys.argv[1] if len(sys.argv) > 1 else "HW01"
    out_dir     = sys.argv[2] if len(sys.argv) > 2 else "outputs/condition_logs"
    output_path = os.path.join(out_dir, f"condition_log_{subject_id}.csv")
    run_session(subject_id, output_path)
