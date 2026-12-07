"""Simulated PLC adapter. Actual state changes only after an exact command ACK."""
from __future__ import annotations

import asyncio
import uuid
from enum import Enum
from typing import Awaitable, Callable, Dict, Optional

from domain.models import ControllerLinkStatus, JunctionState, SignalPhase


class SimBehavior(str, Enum):
    AUTO_ACK = "AUTO_ACK"
    MANUAL_ACK = "MANUAL_ACK"
    DELAYED_ACK = "DELAYED_ACK"
    NACK = "NACK"
    OFFLINE = "OFFLINE"


DelayedAckCallback = Callable[[str, str], Awaitable[None]]


class ControllerAdapter:
    def __init__(self) -> None:
        self._behaviors: Dict[str, SimBehavior] = {}
        self._delays_ms: Dict[str, int] = {}
        self._delayed_tasks: Dict[str, asyncio.Task] = {}

    def get_behavior(self, junction_id: str) -> SimBehavior:
        return self._behaviors.get(junction_id, SimBehavior.AUTO_ACK)

    def _cancel_task(self, junction_id: str) -> None:
        task = self._delayed_tasks.pop(junction_id, None)
        current = asyncio.current_task() if _has_running_loop() else None
        if task and task is not current and not task.done():
            task.cancel()

    def set_behavior(
        self,
        junction_id: str,
        behavior: SimBehavior,
        delay_ms: int = 0,
    ) -> None:
        self._behaviors[junction_id] = behavior
        self._delays_ms[junction_id] = max(0, int(delay_ms))
        if behavior != SimBehavior.DELAYED_ACK:
            self._cancel_task(junction_id)

    def dispatch_desired_phase(
        self,
        state: JunctionState,
        now: float,
        on_delayed_ack_callback: Optional[DelayedAckCallback] = None,
    ) -> str:
        """Dispatch the desired phase without assuming it was physically applied."""
        if state.desired_phase == state.actual_phase and state.pending_command_id is None:
            return "NO_COMMAND_REQUIRED"

        if state.pending_command_id is not None:
            if state.pending_target_phase == state.desired_phase:
                return "PENDING_EXISTING"
            return "PENDING_CONFLICT"

        command_id = f"plc-{uuid.uuid4().hex}"
        state.pending_command_id = command_id
        state.pending_target_phase = state.desired_phase
        state.command_sent_at = now
        state.command_timed_out = False

        behavior = self.get_behavior(state.junction_id)
        if behavior == SimBehavior.AUTO_ACK:
            self._apply_ack(state, command_id, now)
            return "ACK_IMMEDIATE"

        if behavior == SimBehavior.NACK:
            self._clear_pending(state)
            state.controller_status = ControllerLinkStatus.DIVERGED
            return "NACK_IMMEDIATE"

        if behavior == SimBehavior.OFFLINE:
            state.controller_status = ControllerLinkStatus.OFFLINE
            # Keep the pending command so that a genuine late ACK can still be matched.
            return "DROPPED_OFFLINE"

        if behavior == SimBehavior.DELAYED_ACK:
            state.controller_status = ControllerLinkStatus.DELAYED
            if on_delayed_ack_callback is not None:
                self._schedule_delayed_ack(
                    state.junction_id,
                    command_id,
                    self._delays_ms.get(state.junction_id, 4000),
                    on_delayed_ack_callback,
                )
            return "PENDING_DELAYED_ACK"

        state.controller_status = ControllerLinkStatus.DELAYED
        return "PENDING_MANUAL_ACK"

    def _schedule_delayed_ack(
        self,
        junction_id: str,
        command_id: str,
        delay_ms: int,
        callback: DelayedAckCallback,
    ) -> None:
        self._cancel_task(junction_id)
        self._delayed_tasks[junction_id] = asyncio.create_task(
            self._delayed_ack_worker(junction_id, command_id, max(0, delay_ms) / 1000.0, callback)
        )

    async def _delayed_ack_worker(
        self,
        junction_id: str,
        command_id: str,
        delay_sec: float,
        callback: DelayedAckCallback,
    ) -> None:
        try:
            await asyncio.sleep(delay_sec)
            await callback(junction_id, command_id)
        except asyncio.CancelledError:
            return
        finally:
            task = self._delayed_tasks.get(junction_id)
            if task is asyncio.current_task():
                self._delayed_tasks.pop(junction_id, None)

    def schedule_existing_pending(
        self,
        state: JunctionState,
        callback: DelayedAckCallback,
        delay_ms: Optional[int] = None,
    ) -> bool:
        if state.pending_command_id is None or state.pending_target_phase is None:
            return False
        self._schedule_delayed_ack(
            state.junction_id,
            state.pending_command_id,
            self._delays_ms.get(state.junction_id, 4000) if delay_ms is None else delay_ms,
            callback,
        )
        state.controller_status = ControllerLinkStatus.DELAYED
        return True

    def _clear_pending(self, state: JunctionState) -> None:
        state.pending_command_id = None
        state.pending_target_phase = None
        state.command_sent_at = None
        state.command_timed_out = False

    def _apply_ack(self, state: JunctionState, command_id: str, now: float) -> bool:
        if state.pending_command_id != command_id or state.pending_target_phase is None:
            return False
        target = state.pending_target_phase
        self._cancel_task(state.junction_id)
        self._clear_pending(state)
        state.confirm_actual_phase(target, now)
        state.controller_status = ControllerLinkStatus.ONLINE
        return True

    def acknowledge_pending(
        self,
        state: JunctionState,
        command_id: Optional[str],
        now: float,
    ) -> bool:
        """Accept only the exact currently pending command ID."""
        if not command_id or not state.pending_command_id:
            return False
        if command_id != state.pending_command_id:
            return False
        return self._apply_ack(state, command_id, now)

    def reject_pending(self, state: JunctionState, command_id: Optional[str] = None) -> bool:
        if state.pending_command_id is None:
            state.controller_status = ControllerLinkStatus.DIVERGED
            return True
        if command_id is not None and command_id != state.pending_command_id:
            return False
        self._cancel_task(state.junction_id)
        self._clear_pending(state)
        state.controller_status = ControllerLinkStatus.DIVERGED
        return True

    def shutdown(self) -> None:
        for junction_id in list(self._delayed_tasks):
            self._cancel_task(junction_id)


def _has_running_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False
