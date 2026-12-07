"""Framework-independent scheduling and traffic-interlock state machine."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .models import (
    ALL_RED_CLEARANCE_SECONDS,
    MIN_GREEN_SECONDS,
    YELLOW_CLEARANCE_SECONDS,
    AuditRecord,
    Axis,
    CommandType,
    ControllerLinkStatus,
    JunctionMode,
    JunctionState,
    OperatorCommand,
    SignalPhase,
    TelemetryEvent,
    TelemetryEventType,
    VehicleEntry,
    VehicleType,
)


def utc_iso(now_ts: float) -> str:
    return datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()


class InterlockDomainEngine:
    """Deterministic state machine. It never sleeps and never performs HTTP/DB work."""

    YELLOW_DURATION_SEC = YELLOW_CLEARANCE_SECONDS
    ALL_RED_DURATION_SEC = ALL_RED_CLEARANCE_SECONDS
    MIN_GREEN_DURATION_SEC = MIN_GREEN_SECONDS
    QUEUE_WEIGHT = 10.0
    WAIT_TIME_WEIGHT = 1.5
    STARVATION_THRESHOLD_SEC = 25.0
    STARVATION_BONUS = 500.0
    CONTROLLER_ACK_TIMEOUT_SEC = 3.0
    MAX_MANUAL_DURATION_SEC = 120.0

    def _audit(
        self,
        state: JunctionState,
        now: float,
        event_type: str,
        details: str,
        direction: Optional[str] = None,
    ) -> AuditRecord:
        return AuditRecord(
            junction_id=state.junction_id,
            event_type=event_type,
            direction=direction,
            mode=state.mode.value,
            details=details,
            timestamp=utc_iso(now),
        )

    def calculate_phase_scores(self, state: JunctionState, now: float) -> Dict[str, dict]:
        by_axis: Dict[Axis, List[VehicleEntry]] = {
            Axis.NORTH_SOUTH: [],
            Axis.EAST_WEST: [],
        }
        for vehicle in state.active_vehicles.values():
            by_axis[vehicle.direction.axis].append(vehicle)

        result: Dict[str, dict] = {}
        for axis in (Axis.NORTH_SOUTH, Axis.EAST_WEST):
            vehicles = by_axis[axis]
            queue_size = len(vehicles)
            if not vehicles:
                result[axis.value] = {
                    "score": 0.0,
                    "queue_size": 0,
                    "priority_sum": 0.0,
                    "max_wait_sec": 0.0,
                    "starvation_bonus": 0.0,
                }
                continue

            priority_sum = sum(v.vehicle_type.priority_weight for v in vehicles)
            max_wait = max(0.0, now - min(v.arrived_at for v in vehicles))
            starvation_bonus = (
                self.STARVATION_BONUS if max_wait >= self.STARVATION_THRESHOLD_SEC else 0.0
            )
            score = (
                queue_size * self.QUEUE_WEIGHT
                + priority_sum
                + max_wait * self.WAIT_TIME_WEIGHT
                + starvation_bonus
            )
            result[axis.value] = {
                "score": round(score, 2),
                "queue_size": queue_size,
                "priority_sum": priority_sum,
                "max_wait_sec": round(max_wait, 2),
                "starvation_bonus": starvation_bonus,
            }
        return result

    def _get_emergency_axis(self, state: JunctionState) -> Optional[Axis]:
        emergencies = [
            vehicle
            for vehicle in state.active_vehicles.values()
            if vehicle.vehicle_type == VehicleType.EMERGENCY
        ]
        if not emergencies:
            return None
        # Stable tie-breaker: earliest server receipt, then vehicle ID.
        emergencies.sort(key=lambda v: (v.arrived_at, v.vehicle_id))
        return emergencies[0].direction.axis

    def _request_phase(
        self,
        state: JunctionState,
        phase: SignalPhase,
        now: float,
        audits: List[AuditRecord],
        reason: str,
        event_type: str = "SIGNAL_TRANSITION",
    ) -> bool:
        if state.desired_phase == phase:
            return False
        old = state.desired_phase
        state.desired_phase = phase
        state.phase_started_at = now
        audits.append(
            self._audit(
                state,
                now,
                event_type,
                f"{old.value} -> {phase.value}. Reason: {reason}",
                phase.active_axis.value if phase.active_axis else None,
            )
        )
        state.assert_safety_invariants()
        return True

    def _begin_transition_to(
        self,
        state: JunctionState,
        target_axis: Axis,
        now: float,
        audits: List[AuditRecord],
        reason: str,
    ) -> bool:
        """Request the next safe phase using the *confirmed actual* controller phase."""
        if state.pending_command_id is not None or state.desired_phase != state.actual_phase:
            return False

        target_green = (
            SignalPhase.NS_GREEN
            if target_axis == Axis.NORTH_SOUTH
            else SignalPhase.EW_GREEN
        )
        if state.actual_phase == target_green:
            return False

        if state.actual_phase == SignalPhase.NS_GREEN:
            if target_axis == Axis.EAST_WEST:
                return self._request_phase(
                    state, SignalPhase.NS_YELLOW, now, audits, reason
                )
            return False

        if state.actual_phase == SignalPhase.EW_GREEN:
            if target_axis == Axis.NORTH_SOUTH:
                return self._request_phase(
                    state, SignalPhase.EW_YELLOW, now, audits, reason
                )
            return False

        # When already in yellow, the mandatory five-second actual dwell must finish.
        if state.actual_phase.is_yellow:
            return False

        if state.actual_phase == SignalPhase.ALL_RED and now >= state.min_all_red_until:
            changed = self._request_phase(state, target_green, now, audits, reason)
            if changed:
                if target_axis == Axis.NORTH_SOUTH:
                    state.last_ns_served_at = now
                else:
                    state.last_ew_served_at = now
            return changed
        return False

    def _safe_target_from_actual(self, state: JunctionState, now: float) -> SignalPhase:
        actual = state.actual_phase
        if actual == SignalPhase.NS_GREEN:
            return SignalPhase.NS_YELLOW
        if actual == SignalPhase.EW_GREEN:
            return SignalPhase.EW_YELLOW
        if actual.is_yellow:
            if now - state.actual_phase_started_at >= self.YELLOW_DURATION_SEC:
                return SignalPhase.ALL_RED
            return actual
        return SignalPhase.ALL_RED

    def enter_degraded(
        self,
        state: JunctionState,
        now: float,
        reason: str,
        link_status: ControllerLinkStatus,
    ) -> Tuple[List[AuditRecord], bool]:
        audits: List[AuditRecord] = []
        already_degraded = state.mode == JunctionMode.DEGRADED
        state.mode = JunctionMode.DEGRADED
        state.controller_status = link_status
        state.degraded_reason = reason
        state.manual_target_axis = None
        state.manual_expires_at = None

        if not already_degraded:
            audits.append(
                self._audit(
                    state,
                    now,
                    "ENTERED_DEGRADED",
                    f"FAIL_SAFE latched ({link_status.value}): {reason}",
                )
            )

        # Never claim a physical phase change. If a command is still in flight,
        # preserve a pending YELLOW/ALL_RED target; it may be the next safe step.
        # A pending GREEN is not a safe final target, so desired state is reset to
        # the next clearance phase based on the last controller-confirmed actual.
        if state.pending_command_id is not None and state.pending_target_phase in (
            SignalPhase.NS_YELLOW,
            SignalPhase.EW_YELLOW,
            SignalPhase.ALL_RED,
        ):
            safe_target = state.pending_target_phase
        else:
            safe_target = self._safe_target_from_actual(state, now)
        changed = self._request_phase(
            state,
            safe_target,
            now,
            audits,
            reason="Degraded fail-safe clearance",
            event_type="FAILSAFE_CLEARANCE",
        )
        state.assert_safety_invariants()
        return audits, changed

    def ingest_telemetry(
        self,
        state: JunctionState,
        event: TelemetryEvent,
        is_duplicate: bool,
        now: float,
    ) -> Tuple[bool, str, List[AuditRecord], bool]:
        audits: List[AuditRecord] = []
        if event.junction_id != state.junction_id:
            return False, "Event junction_id does not match target junction", audits, False
        if not event.event_id or not event.vehicle_id or event.sequence_no < 0:
            return False, "Malformed telemetry event", audits, False
        if event.event_type == TelemetryEventType.VEHICLE_ARRIVED and event.direction is None:
            return False, "VEHICLE_ARRIVED requires direction", audits, False

        known_vehicle = state.active_vehicles.get(event.vehicle_id)
        resolved_direction = event.direction or (known_vehicle.direction if known_vehicle else None)
        direction_text = resolved_direction.value if resolved_direction else None

        if is_duplicate:
            audits.append(
                self._audit(
                    state,
                    now,
                    "DUPLICATE_EVENT_IGNORED",
                    f"Duplicate event_id={event.event_id} for {event.vehicle_id} ignored.",
                    direction_text,
                )
            )
            return True, "Duplicate event_id ignored (idempotent)", audits, False

        last_sequence = state.vehicle_seq_watermarks.get(event.vehicle_id, -1)
        if event.sequence_no <= last_sequence:
            audits.append(
                self._audit(
                    state,
                    now,
                    "OUT_OF_ORDER_IGNORED",
                    f"Stale sequence_no={event.sequence_no} <= watermark={last_sequence} "
                    f"for vehicle {event.vehicle_id}; event ignored.",
                    direction_text,
                )
            )
            return True, "Out-of-order event ignored", audits, False

        # Validate active-vehicle consistency before moving the sequence watermark.
        if event.event_type == TelemetryEventType.VEHICLE_ARRIVED and known_vehicle is not None:
            if (
                known_vehicle.direction != event.direction
                or known_vehicle.vehicle_type != event.vehicle_type
            ):
                return False, "Vehicle is already active with different type/direction", audits, False

        if event.event_type == TelemetryEventType.VEHICLE_CLEARED and known_vehicle is not None:
            if event.vehicle_type != known_vehicle.vehicle_type:
                return False, "VEHICLE_CLEARED vehicle_type does not match the active vehicle", audits, False
            if event.direction is not None and event.direction != known_vehicle.direction:
                return False, "VEHICLE_CLEARED direction does not match the active vehicle", audits, False

        state.vehicle_seq_watermarks[event.vehicle_id] = event.sequence_no
        phase_changed = False

        if event.event_type == TelemetryEventType.VEHICLE_ARRIVED:
            assert event.direction is not None  # Validated above.
            if known_vehicle is None:
                state.active_vehicles[event.vehicle_id] = VehicleEntry(
                    vehicle_id=event.vehicle_id,
                    vehicle_type=event.vehicle_type,
                    direction=event.direction,
                    sequence_no=event.sequence_no,
                    arrived_at=now,
                    source_timestamp=event.timestamp,
                )
                audits.append(
                    self._audit(
                        state,
                        now,
                        "VEHICLE_ARRIVED",
                        f"{event.vehicle_type.value} {event.vehicle_id} arrived on "
                        f"{event.direction.value} (seq={event.sequence_no}, event_id={event.event_id}).",
                        event.direction.value,
                    )
                )
            else:
                known_vehicle.sequence_no = event.sequence_no
                audits.append(
                    self._audit(
                        state,
                        now,
                        "VEHICLE_ALREADY_ACTIVE",
                        f"New arrival event for already-active vehicle {event.vehicle_id}; queue not incremented.",
                        event.direction.value,
                    )
                )

            if event.vehicle_type == VehicleType.EMERGENCY and state.mode != JunctionMode.DEGRADED:
                previous_mode = state.mode
                state.mode = JunctionMode.EMERGENCY
                state.manual_target_axis = None
                state.manual_expires_at = None
                emergency_axis = self._get_emergency_axis(state)
                if previous_mode != JunctionMode.EMERGENCY:
                    audits.append(
                        self._audit(
                            state,
                            now,
                            "EMERGENCY_PREEMPTION",
                            f"Emergency {event.vehicle_id} preempted {previous_mode.value} mode. "
                            "Active emergencies are arbitrated by earliest arrival.",
                            emergency_axis.value if emergency_axis else event.direction.value,
                        )
                    )
                else:
                    audits.append(
                        self._audit(
                            state,
                            now,
                            "EMERGENCY_PRIORITY_UPDATED",
                            f"Emergency {event.vehicle_id} registered while emergency mode was active; "
                            f"selected priority axis={emergency_axis.value if emergency_axis else 'NONE'}.",
                            emergency_axis.value if emergency_axis else event.direction.value,
                        )
                    )
                if emergency_axis is not None:
                    phase_changed = self._begin_transition_to(
                        state,
                        emergency_axis,
                        now,
                        audits,
                        reason="Emergency priority active",
                    )

        elif event.event_type == TelemetryEventType.VEHICLE_CLEARED:
            removed = state.active_vehicles.pop(event.vehicle_id, None)
            if removed is None:
                audits.append(
                    self._audit(
                        state,
                        now,
                        "VEHICLE_CLEARED_NOOP",
                        f"Clear for unknown/inactive vehicle {event.vehicle_id}; queue floor 0 preserved.",
                        direction_text,
                    )
                )
            else:
                audits.append(
                    self._audit(
                        state,
                        now,
                        "VEHICLE_CLEARED",
                        f"{removed.vehicle_type.value} {event.vehicle_id} cleared "
                        f"{removed.direction.value} (seq={event.sequence_no}).",
                        removed.direction.value,
                    )
                )

            if state.mode == JunctionMode.EMERGENCY and self._get_emergency_axis(state) is None:
                state.mode = JunctionMode.AUTOMATIC
                audits.append(
                    self._audit(
                        state,
                        now,
                        "EMERGENCY_RESOLVED",
                        "All emergency vehicles cleared; automatic scheduling resumes after any active clearance sequence.",
                        removed.direction.value if removed else direction_text,
                    )
                )

        state.assert_safety_invariants()
        return True, "Event processed", audits, phase_changed

    def apply_command(
        self,
        state: JunctionState,
        cmd: OperatorCommand,
        now: float,
    ) -> Tuple[bool, str, List[AuditRecord], bool]:
        audits: List[AuditRecord] = []
        phase_changed = False

        if cmd.command_type == CommandType.RECOVER_FAILSAFE:
            if state.mode != JunctionMode.DEGRADED:
                return False, "Junction is not in DEGRADED mode", audits, False
            if state.pending_command_id is not None:
                return False, "Cannot recover while a controller command is pending", audits, False
            if state.desired_phase != SignalPhase.ALL_RED or state.actual_phase != SignalPhase.ALL_RED:
                return False, "Recovery requires controller-confirmed ALL_RED", audits, False
            if state.controller_status != ControllerLinkStatus.ONLINE:
                return False, "Controller link must be ONLINE before recovery", audits, False
            if now < state.min_all_red_until:
                return False, "Recovery requires the full 2-second ALL_RED dwell", audits, False

            state.degraded_reason = None
            if self._get_emergency_axis(state) is not None:
                state.mode = JunctionMode.EMERGENCY
            else:
                state.mode = JunctionMode.AUTOMATIC
            audits.append(
                self._audit(
                    state,
                    now,
                    "FAILSAFE_RECOVERED",
                    f"Operator {cmd.operator_id} cleared DEGRADED latch -> {state.mode.value}; actual state was already confirmed ALL_RED.",
                )
            )
            state.assert_safety_invariants()
            return True, f"Recovered to {state.mode.value}", audits, False

        if state.mode == JunctionMode.DEGRADED:
            audits.append(
                self._audit(
                    state,
                    now,
                    "COMMAND_REJECTED",
                    f"Rejected {cmd.command_type.value}: junction is in DEGRADED / FAIL_SAFE mode.",
                    cmd.direction.value if cmd.direction else None,
                )
            )
            return False, "Command rejected: junction is in DEGRADED / FAIL_SAFE mode", audits, False

        if cmd.command_type == CommandType.RETURN_TO_AUTOMATIC:
            if state.mode == JunctionMode.EMERGENCY:
                return False, "Cannot exit EMERGENCY mode while emergency vehicles are active", audits, False
            state.mode = JunctionMode.AUTOMATIC
            state.manual_target_axis = None
            state.manual_expires_at = None
            audits.append(
                self._audit(
                    state,
                    now,
                    "RETURN_TO_AUTOMATIC",
                    f"Operator {cmd.operator_id} returned junction to AUTOMATIC mode.",
                )
            )
            return True, "Returned to AUTOMATIC mode", audits, False

        if cmd.command_type == CommandType.MANUAL_GREEN_REQUEST:
            if state.mode == JunctionMode.EMERGENCY:
                audits.append(
                    self._audit(
                        state,
                        now,
                        "COMMAND_REJECTED",
                        "Rejected MANUAL_GREEN_REQUEST: active EMERGENCY preemption has priority.",
                        cmd.direction.value if cmd.direction else None,
                    )
                )
                return False, "Rejected: active EMERGENCY preemption overrides manual control", audits, False

            if cmd.axis is not None and cmd.direction is not None and cmd.axis != cmd.direction.axis:
                return False, "Direction does not belong to the selected axis", audits, False
            target_axis = cmd.axis or (cmd.direction.axis if cmd.direction else None)
            if target_axis is None:
                return False, "MANUAL_GREEN_REQUEST requires direction or axis", audits, False

            ttl = max(5.0, min(float(cmd.duration_sec), self.MAX_MANUAL_DURATION_SEC))
            state.mode = JunctionMode.MANUAL
            state.manual_target_axis = target_axis
            state.manual_expires_at = now + ttl
            audits.append(
                self._audit(
                    state,
                    now,
                    "MANUAL_OVERRIDE_SET",
                    f"Operator {cmd.operator_id} requested {target_axis.value} GREEN (TTL={int(ttl)}s).",
                    target_axis.value,
                )
            )
            phase_changed = self._begin_transition_to(
                state,
                target_axis,
                now,
                audits,
                reason=f"Manual override by {cmd.operator_id}",
            )
            state.assert_safety_invariants()
            return True, f"Manual override active for {target_axis.value} ({int(ttl)}s)", audits, phase_changed

        return False, "Unsupported command type", audits, False

    def _choose_automatic_axis(self, state: JunctionState, now: float) -> Optional[Axis]:
        scores = self.calculate_phase_scores(state, now)
        ns = scores[Axis.NORTH_SOUTH.value]
        ew = scores[Axis.EAST_WEST.value]
        if ns["queue_size"] == 0 and ew["queue_size"] == 0:
            return None
        if ns["score"] > ew["score"]:
            return Axis.NORTH_SOUTH
        if ew["score"] > ns["score"]:
            return Axis.EAST_WEST
        return (
            Axis.NORTH_SOUTH
            if state.last_ns_served_at <= state.last_ew_served_at
            else Axis.EAST_WEST
        )

    def _tick_degraded(
        self,
        state: JunctionState,
        now: float,
        audits: List[AuditRecord],
    ) -> bool:
        # While a command is unresolved, do not issue another possibly conflicting command.
        if state.pending_command_id is not None:
            return False
        safe_target = self._safe_target_from_actual(state, now)
        if state.desired_phase != safe_target:
            return self._request_phase(
                state,
                safe_target,
                now,
                audits,
                reason=state.degraded_reason or "DEGRADED fail-safe",
                event_type="FAILSAFE_CLEARANCE",
            )
        if state.actual_phase.is_yellow:
            if now - state.actual_phase_started_at >= self.YELLOW_DURATION_SEC:
                return self._request_phase(
                    state,
                    SignalPhase.ALL_RED,
                    now,
                    audits,
                    reason="Five seconds of controller-confirmed YELLOW completed",
                    event_type="FAILSAFE_CLEARANCE",
                )
        return False

    def tick(self, state: JunctionState, now: float) -> Tuple[List[AuditRecord], bool]:
        audits: List[AuditRecord] = []
        phase_changed = False

        if (
            state.pending_command_id is not None
            and state.command_sent_at is not None
            and not state.command_timed_out
            and now - state.command_sent_at >= self.CONTROLLER_ACK_TIMEOUT_SEC
        ):
            state.command_timed_out = True
            deg_audits, changed = self.enter_degraded(
                state,
                now,
                reason=(
                    f"Controller ACK timeout (>{self.CONTROLLER_ACK_TIMEOUT_SEC}s): "
                    f"target={state.pending_target_phase.value if state.pending_target_phase else 'UNKNOWN'}, "
                    f"actual={state.actual_phase.value}; awaiting late ACK or operator intervention"
                ),
                link_status=ControllerLinkStatus.DIVERGED,
            )
            audits.extend(deg_audits)
            phase_changed = phase_changed or changed
            # Keep the pending ID: a late ACK may reveal that the physical command executed.
            state.assert_safety_invariants()
            return audits, phase_changed

        if (
            state.mode == JunctionMode.MANUAL
            and state.manual_expires_at is not None
            and now >= state.manual_expires_at
        ):
            state.mode = JunctionMode.AUTOMATIC
            state.manual_target_axis = None
            state.manual_expires_at = None
            audits.append(
                self._audit(
                    state,
                    now,
                    "MANUAL_OVERRIDE_EXPIRED",
                    "Manual override TTL expired; reverted to AUTOMATIC mode.",
                )
            )

        if state.mode == JunctionMode.DEGRADED:
            changed = self._tick_degraded(state, now, audits)
            state.assert_safety_invariants()
            return audits, phase_changed or changed

        # Never advance timers from a requested phase. Wait until it is controller-confirmed.
        if state.pending_command_id is not None or state.desired_phase != state.actual_phase:
            state.assert_safety_invariants()
            return audits, phase_changed

        if state.actual_phase.is_yellow:
            if now - state.actual_phase_started_at >= self.YELLOW_DURATION_SEC:
                changed = self._request_phase(
                    state,
                    SignalPhase.ALL_RED,
                    now,
                    audits,
                    reason="Five seconds of controller-confirmed YELLOW completed",
                )
                state.assert_safety_invariants()
                return audits, phase_changed or changed
            state.assert_safety_invariants()
            return audits, phase_changed

        if state.mode == JunctionMode.EMERGENCY:
            target_axis = self._get_emergency_axis(state)
            if target_axis is None:
                state.mode = JunctionMode.AUTOMATIC
            else:
                changed = self._begin_transition_to(
                    state,
                    target_axis,
                    now,
                    audits,
                    reason="Emergency priority active",
                )
                state.assert_safety_invariants()
                return audits, phase_changed or changed

        if state.actual_phase == SignalPhase.ALL_RED:
            if now < state.min_all_red_until:
                return audits, phase_changed
            if state.mode == JunctionMode.MANUAL and state.manual_target_axis is not None:
                target = state.manual_target_axis
                reason = "Manual override active"
            else:
                target = self._choose_automatic_axis(state, now)
                reason = "Automatic weighted scheduler"
            if target is not None:
                changed = self._begin_transition_to(state, target, now, audits, reason)
                phase_changed = phase_changed or changed
            state.assert_safety_invariants()
            return audits, phase_changed

        if state.actual_phase.is_green:
            if state.mode == JunctionMode.MANUAL and state.manual_target_axis is not None:
                target_axis = state.manual_target_axis
                if target_axis != state.actual_phase.active_axis:
                    changed = self._begin_transition_to(
                        state, target_axis, now, audits, reason="Manual override active"
                    )
                    phase_changed = phase_changed or changed
                return audits, phase_changed

            if now < state.min_green_until:
                return audits, phase_changed

            current_axis = state.actual_phase.active_axis
            other_axis = (
                Axis.EAST_WEST if current_axis == Axis.NORTH_SOUTH else Axis.NORTH_SOUTH
            )
            scores = self.calculate_phase_scores(state, now)
            current_score = scores[current_axis.value]
            other_score = scores[other_axis.value]
            if other_score["queue_size"] > 0 and (
                current_score["queue_size"] == 0
                or other_score["score"] > current_score["score"]
            ):
                changed = self._begin_transition_to(
                    state,
                    other_axis,
                    now,
                    audits,
                    reason=(
                        f"Scheduler: {other_axis.value} score={other_score['score']} "
                        f"exceeds/currently needs service over {current_axis.value} "
                        f"score={current_score['score']}"
                    ),
                )
                phase_changed = phase_changed or changed

        state.assert_safety_invariants()
        return audits, phase_changed
