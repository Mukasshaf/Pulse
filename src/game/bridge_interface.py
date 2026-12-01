"""Interface protocols and stub implementation for ESP32 sensor bridge."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass
class SensorSample:
    unix_ts_ms: int
    bvp: float
    gsr: int
    acc_x: float
    acc_y: float
    acc_z: float


@runtime_checkable
class BridgeInterface(Protocol):
    def get_latest_sample(self) -> SensorSample | None:
        ...

    def get_mpu_variance(self) -> float | None:
        ...

    def close(self) -> None:
        ...


class StubBridge:
    def get_latest_sample(self) -> SensorSample | None:
        return None

    def get_mpu_variance(self) -> float | None:
        return None

    def close(self) -> None:
        pass
