"""State machine for managing application states."""

import enum
import logging
from typing import Callable, List

logger = logging.getLogger(__name__)


class AppState(enum.Enum):
    IDLE = "idle"
    RECORDING = "recording"
    PROCESSING = "processing"
    ERROR = "error"


LEGAL_TRANSITIONS = {
    AppState.IDLE: {AppState.RECORDING, AppState.PROCESSING, AppState.ERROR},
    AppState.RECORDING: {AppState.IDLE, AppState.PROCESSING, AppState.ERROR},
    AppState.PROCESSING: {AppState.IDLE, AppState.RECORDING, AppState.ERROR},
    AppState.ERROR: {AppState.IDLE, AppState.RECORDING},
}


class StateManager:
    def __init__(self) -> None:
        self._state = AppState.IDLE
        self._callbacks: List[Callable[[AppState, AppState], None]] = []

    @property
    def state(self) -> AppState:
        return self._state

    def add_callback(self, callback: Callable[[AppState, AppState], None]) -> None:
        self._callbacks.append(callback)

    def transition(self, new_state: AppState) -> bool:
        if new_state == self._state:
            return True

        allowed = LEGAL_TRANSITIONS.get(self._state, set())
        if new_state not in allowed:
            logger.warning(
                "Illegal state transition: %s -> %s (allowed: %s)",
                self._state.value,
                new_state.value,
                [s.value for s in allowed],
            )
            return False

        old_state = self._state
        self._state = new_state
        logger.info("State: %s -> %s", old_state.value, new_state.value)

        for callback in self._callbacks:
            try:
                callback(old_state, new_state)
            except Exception:
                logger.exception("Error in state callback")

        return True
