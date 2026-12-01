"""Audio controller for tension drone synthesis and playback in Pulse."""
from __future__ import annotations

from pathlib import Path

import pygame

from src.game.constants import (
    DRONE_FADE_IN_MS,
    DRONE_FADE_OUT_MS,
    DRONE_VOLUME,
    AudioLoadError,
)


class AudioController:
    def __init__(self, drone_path: Path) -> None:
        self.drone_path: Path = drone_path
        self._sound: pygame.mixer.Sound | None = None
        self._channel: pygame.mixer.Channel | None = None
        self._is_playing: bool = False

        if not self.drone_path.is_file():
            raise AudioLoadError(str(self.drone_path))

        try:
            if not pygame.mixer.get_init():
                pygame.mixer.init()
            self._sound = pygame.mixer.Sound(str(self.drone_path))
            self._sound.set_volume(DRONE_VOLUME)
        except (pygame.error, OSError) as exc:
            raise AudioLoadError(f"{self.drone_path} ({exc})") from exc

    def start_drone(self, fade_in_ms: int = DRONE_FADE_IN_MS) -> None:
        if self._is_playing or self._sound is None:
            return

        try:
            self._channel = self._sound.play(loops=-1, fade_ms=fade_in_ms)
            self._is_playing = True
        except pygame.error:
            self._channel = None
            self._is_playing = False

    def stop_drone(self, fade_out_ms: int = DRONE_FADE_OUT_MS) -> None:
        if not self._is_playing:
            return

        try:
            if self._sound is not None:
                self._sound.fadeout(fade_out_ms)
        except pygame.error:
            pass
        finally:
            self._is_playing = False
            self._channel = None

    def pause(self) -> None:
        if self._is_playing and self._channel is not None:
            self._channel.pause()

    def resume(self) -> None:
        if self._is_playing and self._channel is not None:
            self._channel.unpause()

    def is_playing(self) -> bool:
        return self._is_playing
