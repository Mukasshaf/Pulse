"""Live ESP32 USB serial CSV logger and UDP stream publisher with fault diagnostics."""
import csv
import logging
import os
import socket
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import serial
except ImportError:
    serial = None

_HERE = Path(__file__).resolve().parent
_PIPELINE = _HERE.parent / "pipeline"
sys.path.insert(0, str(_PIPELINE))

try:
    from signal_quality_config import (
        T2_STARTUP_DISCARD_S,
        T5_RECONNECT_WAIT_S,
        T5_RECONNECT_RETRY_S,
        T5_RECONNECT_TIMEOUT_S,
        T6_FLUSH_INTERVAL_S,
        T6_FSYNC_INTERVAL_S,
        T9_CLOCK_ANOMALY_MS,
    )
except ImportError:
    T2_STARTUP_DISCARD_S    = 2.0
    T5_RECONNECT_WAIT_S     = 1.0
    T5_RECONNECT_RETRY_S    = 2.0
    T5_RECONNECT_TIMEOUT_S  = 60.0
    T6_FLUSH_INTERVAL_S     = 1.0
    T6_FSYNC_INTERVAL_S     = 5.0
    T9_CLOCK_ANOMALY_MS     = 100.0

DEFAULT_PORT     = "/dev/ttyUSB0" if sys.platform.startswith("linux") else "COM9"
DEFAULT_BAUD     = 115200
DEFAULT_TIMEOUT  = 1.0
DEFAULT_OUT_DIR  = "raw"
DEFAULT_UDP_HOST = "127.0.0.1"
DEFAULT_UDP_PORT = 5087

FIELD_NAMES = [
    "sample_idx", "timestamp_ms",
    "pulse_raw", "gsr_raw",
    "acc_x", "acc_y", "acc_z",
]
FIELD_TYPES = {
    "sample_idx":   int,
    "timestamp_ms": int,
    "pulse_raw":    int,
    "gsr_raw":      int,
    "acc_x":        int,
    "acc_y":        int,
    "acc_z":        int,
}
N_FIELDS = len(FIELD_NAMES)

_RANGE_CHECKS = {
    "pulse_raw": (0, 4095),
    "gsr_raw":   (0, 4095),
    "acc_x":     (-32768, 32767),
    "acc_y":     (-32768, 32767),
    "acc_z":     (-32768, 32767),
}

logger = logging.getLogger(__name__)

OUTPUT_FIELDNAMES = [
    "sample_idx", "timestamp_ms", "unix_ts_ms",
    "pulse_raw", "gsr_raw", "acc_x", "acc_y", "acc_z",
]

EVENTS_FIELDNAMES = ["event_type", "unix_ts_ms", "detail"]


def _setup_logging(out_dir: Path) -> None:
    log_path = out_dir / f"serial_reader_{datetime.now().astimezone().strftime('%Y%m%d_%H%M%S')}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)s  %(message)s",
        handlers=[
            logging.FileHandler(log_path),
            logging.StreamHandler(sys.stdout),
        ],
    )


def _validate_row(raw_line: str) -> dict[str, int] | None:
    parts = raw_line.strip().split(",")
    if len(parts) != N_FIELDS:
        return None

    try:
        row = {name: FIELD_TYPES[name](val)
               for name, val in zip(FIELD_NAMES, parts)}
    except (ValueError, TypeError):
        return None

    for field, (lo, hi) in _RANGE_CHECKS.items():
        if not (lo <= row[field] <= hi):
            return None

    return row


def _write_stream_event(events_writer, events_fh, event_type: str, detail: str = "") -> None:
    try:
        unix_ms = int(time.time() * 1000)
        events_writer.writerow({
            "event_type": event_type,
            "unix_ts_ms": unix_ms,
            "detail": detail,
        })
        events_fh.flush()
    except Exception:
        pass


def _startup_discard(ser) -> int:
    if hasattr(ser, "reset_input_buffer"):
        ser.reset_input_buffer()

    time.sleep(T2_STARTUP_DISCARD_S)

    if hasattr(ser, "reset_input_buffer"):
        ser.reset_input_buffer()

    junk_count = 0
    for _ in range(5):
        try:
            line = ser.readline()
            if line:
                junk_count += 1
            else:
                break
        except Exception:
            break

    logger.info(
        f"T2 startup discard complete: {junk_count} lines discarded in {T2_STARTUP_DISCARD_S:.1f}s"
    )
    return junk_count


def read_serial(
    port:       str   = DEFAULT_PORT,
    baud:       int   = DEFAULT_BAUD,
    out_dir:    str   = DEFAULT_OUT_DIR,
    duration:   float | None = None,
    udp_host:   str   = DEFAULT_UDP_HOST,
    udp_port:   int   = DEFAULT_UDP_PORT,
    subject_id: str   = "",
) -> Path:
    if serial is None:
        raise RuntimeError("pyserial is not installed -- run: uv add pyserial")

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    _setup_logging(out_path)

    session_ts  = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")
    prefix      = f"{subject_id}_" if subject_id else ""
    csv_path    = out_path / f"{prefix}raw_{session_ts}.csv"
    events_path = out_path / f"{prefix}stream_events.csv"

    logger.info(f"Opening {port} at {baud} baud (UDP feed -> {udp_host}:{udp_port})")
    logger.info(f"Output -> {csv_path}")
    logger.info(f"Stream events -> {events_path}")

    udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    total_rows    = 0
    rejected_rows = 0
    gap_events    = 0
    last_idx      = None
    last_ts_ms    = None
    start_time    = time.monotonic()

    reconnect_deadline: float | None = None
    reconnect_attempts = 0

    with open(csv_path, "w", newline="", encoding="utf-8") as fh, \
         open(events_path, "w", newline="", encoding="utf-8") as events_fh:
        writer        = csv.DictWriter(fh, fieldnames=OUTPUT_FIELDNAMES)
        events_writer = csv.DictWriter(events_fh, fieldnames=EVENTS_FIELDNAMES)
        writer.writeheader()
        events_writer.writeheader()
        events_fh.flush()

        last_flush_time  = time.monotonic()
        last_fsync_time  = time.monotonic()

        def _maybe_flush_fsync():
            nonlocal last_flush_time, last_fsync_time
            now = time.monotonic()
            if now - last_flush_time >= T6_FLUSH_INTERVAL_S:
                fh.flush()
                last_flush_time = now
            if now - last_fsync_time >= T6_FSYNC_INTERVAL_S:
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
                last_fsync_time = now

        while True:
            try:
                with serial.Serial(port, baud, timeout=DEFAULT_TIMEOUT) as ser:
                    logger.info(f"Serial port {port} opened (attempt {reconnect_attempts + 1})")
                    reconnect_deadline = None
                    if reconnect_attempts > 0:
                        _write_stream_event(
                            events_writer, events_fh, "RECONNECT_SUCCESS",
                            f"reconnected after {reconnect_attempts} attempt(s)"
                        )

                    _startup_discard(ser)

                    logger.info("Recording started -- Ctrl+C to stop")

                    try:
                        while True:
                            if duration is not None and time.monotonic() - start_time >= duration:
                                return csv_path

                            raw = ser.readline()
                            if not raw:
                                _maybe_flush_fsync()
                                continue

                            unix_ts_ms = int(time.time() * 1000)

                            line = raw.decode("utf-8", errors="replace").strip()
                            if not line or line.startswith("#"):
                                continue

                            row = _validate_row(line)
                            if row is None:
                                rejected_rows += 1
                                logger.debug(f"REJECTED malformed row [{rejected_rows}]: {line!r}")
                                continue

                            if last_idx is not None:
                                diff = row["sample_idx"] - last_idx
                                if diff != 1:
                                    gap_events += 1
                                    missed = diff - 1 if diff > 1 else "?"
                                    logger.warning(
                                        f"GAP: sample_idx jumped {last_idx}->{row['sample_idx']} "
                                        f"(gap_event #{gap_events}, ~{missed} missed sample(s))"
                                    )
                                    _write_stream_event(
                                        events_writer, events_fh, "SAMPLE_GAP",
                                        f"idx {last_idx}->{row['sample_idx']}, ~{missed} missed"
                                    )
                            last_idx = row["sample_idx"]

                            if last_ts_ms is not None:
                                backwards_ms = last_ts_ms - unix_ts_ms
                                if backwards_ms > T9_CLOCK_ANOMALY_MS:
                                    logger.warning(
                                        f"CLOCK_ANOMALY: unix_ts_ms went back {backwards_ms:.0f}ms"
                                    )
                                    _write_stream_event(
                                        events_writer, events_fh, "CLOCK_ANOMALY",
                                        f"unix_ts_ms went back {backwards_ms:.0f}ms"
                                    )
                            last_ts_ms = unix_ts_ms

                            out_row = dict(row)
                            out_row["unix_ts_ms"] = unix_ts_ms
                            writer.writerow(out_row)
                            total_rows += 1

                            _maybe_flush_fsync()

                            udp_line = (
                                f"{row['sample_idx']},{row['timestamp_ms']},{unix_ts_ms},"
                                f"{row['pulse_raw']},{row['gsr_raw']},"
                                f"{row['acc_x']},{row['acc_y']},{row['acc_z']}\n"
                            )
                            try:
                                udp_sock.sendto(udp_line.encode("utf-8"), (udp_host, udp_port))
                            except OSError as exc:
                                if total_rows <= 1:
                                    logger.warning(f"UDP sendto error: {exc}")

                            if total_rows % 1000 == 0:
                                elapsed = time.monotonic() - start_time
                                logger.info(
                                    f"{total_rows} rows  |  {elapsed:.1f}s  |  "
                                    f"{rejected_rows} rejected  |  {gap_events} gap events"
                                )

                    except KeyboardInterrupt:
                        logger.info("Recording stopped by user")
                        return csv_path

            except (serial.SerialException, OSError) as exc:
                reconnect_attempts += 1
                now = time.monotonic()
                logger.error(f"SerialException (attempt {reconnect_attempts}): {exc}")
                _write_stream_event(
                    events_writer, events_fh, "RECONNECT_START",
                    f"SerialException: {exc}"
                )

                if reconnect_deadline is None:
                    reconnect_deadline = now + T5_RECONNECT_TIMEOUT_S

                if now > reconnect_deadline:
                    logger.error(f"T5: Reconnect timeout after {T5_RECONNECT_TIMEOUT_S:.0f}s — stopping recorder")
                    _write_stream_event(events_writer, events_fh, "STREAM_LOST", "reconnect timeout")
                    break

                wait = T5_RECONNECT_WAIT_S if reconnect_attempts == 1 else T5_RECONNECT_RETRY_S
                logger.info(f"Retrying in {wait:.1f}s ...")
                time.sleep(wait)
                continue

            except KeyboardInterrupt:
                logger.info("Recording stopped by user")
                break

            break

    try:
        udp_sock.close()
    except OSError:
        pass

    elapsed = time.monotonic() - start_time
    logger.info(
        f"\nSession complete: {total_rows} rows, {elapsed:.1f}s, "
        f"{rejected_rows} rejected, {gap_events} gap events"
    )
    logger.info(f"Saved -> {csv_path}")
    return csv_path


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Pulse ESP32 serial reader")
    parser.add_argument("--port",       default=DEFAULT_PORT,  help="Serial port (default: COM9 or /dev/ttyUSB0)")
    parser.add_argument("--baud",       default=DEFAULT_BAUD,  type=int)
    parser.add_argument("--out-dir",    default=DEFAULT_OUT_DIR)
    parser.add_argument("--duration",   default=None, type=float,
                        help="Recording duration in seconds (omit for manual stop)")
    parser.add_argument("--udp-host",   default=DEFAULT_UDP_HOST,
                        help="UDP host for localhost game feed (default: 127.0.0.1)")
    parser.add_argument("--udp-port",   default=DEFAULT_UDP_PORT, type=int,
                        help="UDP port for localhost game feed (default: 5087)")
    parser.add_argument("--subject-id", default="", help="Subject ID prefix for output files")
    args = parser.parse_args()

    read_serial(
        port=args.port,
        baud=args.baud,
        out_dir=args.out_dir,
        duration=args.duration,
        udp_host=args.udp_host,
        udp_port=args.udp_port,
        subject_id=args.subject_id,
    )
