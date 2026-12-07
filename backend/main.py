"""FastAPI transport layer and single-process per-junction coordinator.

Run with: uvicorn main:app --host 0.0.0.0 --port 8000
The asyncio locks are process-local; deploy one worker unless shared DB locking/actors are added.
"""
from __future__ import annotations

import asyncio
import copy
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from adapter.controller import ControllerAdapter, SimBehavior
from domain.engine import InterlockDomainEngine, utc_iso
from domain.models import (
    AuditRecord,
    Axis,
    CommandType,
    ControllerLinkStatus,
    Direction,
    JunctionMode,
    JunctionState,
    OperatorCommand,
    SignalPhase,
    TelemetryEvent,
    TelemetryEventType,
    VehicleType,
)
from persistence.database import PersistenceStore


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TelemetryEventRequest(StrictRequest):
    event_id: str = Field(..., min_length=1, max_length=128)
    junction_id: str = Field(default="JUNC-A", min_length=1, max_length=64, pattern="^[A-Za-z0-9_-]+$")
    event_type: TelemetryEventType
    direction: Optional[Direction] = None
    vehicle_id: str = Field(..., min_length=1, max_length=64)
    vehicle_type: VehicleType
    sequence_no: int = Field(..., ge=0)
    timestamp: str = Field(..., min_length=1, max_length=64)

    @field_validator("event_id", "junction_id", "vehicle_id")
    @classmethod
    def trim_nonblank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must not be blank")
        return value

    @field_validator("timestamp")
    @classmethod
    def validate_iso_timestamp(cls, value: str) -> str:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("timestamp must be a valid ISO-8601 string") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("timestamp must include a timezone, e.g. Z or +06:00")
        return value

    @model_validator(mode="after")
    def validate_event_fields(self) -> "TelemetryEventRequest":
        if self.event_type == TelemetryEventType.VEHICLE_ARRIVED and self.direction is None:
            raise ValueError("direction is required for VEHICLE_ARRIVED events")
        return self


class CommandRequest(StrictRequest):
    command_type: CommandType
    direction: Optional[Direction] = None
    axis: Optional[Axis] = None
    operator_id: str = Field(default="OP-CONSOLE", min_length=1, max_length=64)
    duration_sec: float = Field(default=45.0, ge=5.0, le=120.0)

    @field_validator("operator_id")
    @classmethod
    def trim_operator_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("operator_id must not be blank")
        return value

    @model_validator(mode="after")
    def validate_manual_target(self) -> "CommandRequest":
        if self.command_type == CommandType.MANUAL_GREEN_REQUEST:
            if self.axis is None and self.direction is None:
                raise ValueError("MANUAL_GREEN_REQUEST requires direction or axis")
            if self.axis is not None and self.direction is not None:
                if self.axis != self.direction.axis:
                    raise ValueError("direction does not belong to the selected axis")
        elif self.direction is not None or self.axis is not None:
            raise ValueError("direction/axis are only valid for MANUAL_GREEN_REQUEST")
        return self


class ControllerAckRequest(StrictRequest):
    junction_id: str = Field(default="JUNC-A", min_length=1, max_length=64, pattern="^[A-Za-z0-9_-]+$")
    status: str = Field(..., pattern="^(ACK|NACK|OFFLINE|DELAYED_ACK|MANUAL_ACK)$")
    command_id: Optional[str] = Field(default=None, min_length=1, max_length=80)
    delay_ms: int = Field(default=4000, ge=0, le=30000)
    reason: Optional[str] = Field(default=None, max_length=300)


class CreateJunctionRequest(StrictRequest):
    junction_id: str = Field(..., min_length=1, max_length=64, pattern="^[A-Za-z0-9_-]+$")
    name: str = Field(..., min_length=1, max_length=120)
    description: str = Field(default="", max_length=300)

    @field_validator("junction_id", "name")
    @classmethod
    def trim_required(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must not be blank")
        return value


class InterlockCoordinator:
    def __init__(self, db_path: str = "interlock.db") -> None:
        self.engine = InterlockDomainEngine()
        self.controller = ControllerAdapter()
        self.store = PersistenceStore(db_path=db_path)
        self.junctions: Dict[str, JunctionState] = {}
        self.locks: Dict[str, asyncio.Lock] = {}
        self._ticker_task: Optional[asyncio.Task] = None
        self._started = False

    def get_lock(self, junction_id: str) -> asyncio.Lock:
        if junction_id not in self.locks:
            self.locks[junction_id] = asyncio.Lock()
        return self.locks[junction_id]

    @staticmethod
    def _new_audit(
        junction_id: str,
        event_type: str,
        mode: str,
        details: str,
        now: float,
        direction: Optional[str] = None,
    ) -> AuditRecord:
        return AuditRecord(
            junction_id=junction_id,
            event_type=event_type,
            direction=direction,
            mode=mode,
            details=details,
            timestamp=utc_iso(now),
        )

    async def startup(self) -> None:
        if self._started:
            return
        self.junctions = self.store.load_all_junctions_with_crash_recovery()
        now = time.time()
        if "JUNC-A" not in self.junctions:
            state = JunctionState(
                junction_id="JUNC-A",
                name="Junction A — Main Assembly & Loading Bay",
                description="Primary AGV, forklift, and delivery truck intersection.",
                phase_started_at=now,
                actual_phase_started_at=now,
                min_all_red_until=now + self.engine.ALL_RED_DURATION_SEC,
            )
            audit = self._new_audit(
                state.junction_id,
                "JUNCTION_INITIALIZED",
                state.mode.value,
                "Default Junction A initialized safely in ALL_RED with a 2-second initial dwell.",
                now,
            )
            self.junctions[state.junction_id] = state
            self.store.commit_transition(state, [audit])

        for junction_id, state in self.junctions.items():
            self.get_lock(junction_id)
            # On restart, persisted states are latched DEGRADED by the store. The
            # simulated PLC is configured AUTO_ACK; a real adapter must read back.
            if state.mode == JunctionMode.DEGRADED and state.desired_phase != state.actual_phase:
                audit_list: List[AuditRecord] = []
                await self._dispatch_if_needed(state, True, now, audit_list)
                if audit_list:
                    self.store.commit_transition(state, audit_list)

        self._ticker_task = asyncio.create_task(self._background_ticker())
        self._started = True

    async def shutdown(self) -> None:
        if self._ticker_task is not None:
            self._ticker_task.cancel()
            try:
                await self._ticker_task
            except asyncio.CancelledError:
                pass
            self._ticker_task = None
        self.controller.shutdown()
        self._started = False

    async def _on_delayed_plc_ack(self, junction_id: str, command_id: str) -> None:
        state = self.junctions.get(junction_id)
        if state is None:
            return
        async with self.get_lock(junction_id):
            now = time.time()
            was_timed_out = state.command_timed_out
            accepted = self.controller.acknowledge_pending(state, command_id, now)
            if not accepted:
                audit = self._new_audit(
                    junction_id,
                    "STALE_CONTROLLER_ACK_IGNORED",
                    state.mode.value,
                    f"Ignored stale delayed ACK for command {command_id}; it is not the pending command.",
                    now,
                )
                self.store.commit_transition(state, [audit])
                return

            event_type = "CONTROLLER_LATE_ACK_RECEIVED" if was_timed_out else "CONTROLLER_DELAYED_ACK_RECEIVED"
            audits = [
                self._new_audit(
                    junction_id,
                    event_type,
                    state.mode.value,
                    f"Controller ACK confirmed {state.actual_phase.value} for command {command_id}. "
                    f"DEGRADED latch remains active until explicit recovery if already set.",
                    now,
                )
            ]
            tick_audits, phase_changed = self.engine.tick(state, now)
            audits.extend(tick_audits)
            await self._dispatch_if_needed(state, phase_changed, now, audits)
            self.store.commit_transition(state, audits)

    async def _dispatch_if_needed(
        self,
        state: JunctionState,
        phase_changed: bool,
        now: float,
        audits: List[AuditRecord],
    ) -> None:
        if not phase_changed and state.desired_phase == state.actual_phase:
            return
        if state.pending_command_id is not None:
            return
        # Once a failed link is latched, do not hammer a NACK/OFFLINE controller
        # on every scheduler tick. An explicit ACK/reconnect action restores ONLINE.
        if state.mode == JunctionMode.DEGRADED and state.controller_status in (
            ControllerLinkStatus.OFFLINE,
            ControllerLinkStatus.DIVERGED,
        ):
            return
        if state.mode == JunctionMode.DEGRADED and not phase_changed:
            return

        result = self.controller.dispatch_desired_phase(
            state,
            now,
            on_delayed_ack_callback=self._on_delayed_plc_ack,
        )
        if result == "NACK_IMMEDIATE":
            audits.append(
                self._new_audit(
                    state.junction_id,
                    "CONTROLLER_NACK",
                    state.mode.value,
                    f"PLC rejected command for desired phase {state.desired_phase.value}.",
                    now,
                )
            )
            degraded_audits, _ = self.engine.enter_degraded(
                state,
                now,
                reason="PLC Controller returned NACK on signal command",
                link_status=ControllerLinkStatus.DIVERGED,
            )
            audits.extend(degraded_audits)
        elif result == "DROPPED_OFFLINE":
            audits.append(
                self._new_audit(
                    state.junction_id,
                    "CONTROLLER_COMMAND_DROPPED",
                    state.mode.value,
                    f"PLC was OFFLINE; command {state.pending_command_id} awaits timeout or late ACK.",
                    now,
                )
            )
        elif result.startswith("PENDING"):
            audits.append(
                self._new_audit(
                    state.junction_id,
                    "CONTROLLER_COMMAND_PENDING",
                    state.mode.value,
                    f"Command {state.pending_command_id} for {state.pending_target_phase.value if state.pending_target_phase else 'UNKNOWN'} is pending ({result}).",
                    now,
                )
            )
        elif result == "ACK_IMMEDIATE":
            audits.append(
                self._new_audit(
                    state.junction_id,
                    "CONTROLLER_ACK",
                    state.mode.value,
                    f"Simulated PLC immediately confirmed actual_phase={state.actual_phase.value}.",
                    now,
                )
            )

    async def _background_ticker(self) -> None:
        while True:
            try:
                await asyncio.sleep(0.2)
                for junction_id in list(self.junctions.keys()):
                    async with self.get_lock(junction_id):
                        state = self.junctions[junction_id]
                        now = time.time()
                        audits, phase_changed = self.engine.tick(state, now)
                        await self._dispatch_if_needed(state, phase_changed, now, audits)
                        if audits or phase_changed:
                            self.store.commit_transition(state, audits)
            except asyncio.CancelledError:
                break
            except Exception as exc:  # Keep the ticker alive; operational logs expose the failure.
                print(f"[Ticker Error] {type(exc).__name__}: {exc}")

    def serialize_junction(self, state: JunctionState) -> dict:
        now = time.time()
        scores = self.engine.calculate_phase_scores(state, now)
        phase_remaining = 0.0
        # Report the dwell remaining for the controller-confirmed ACTUAL phase,
        # even when desired and actual are temporarily different.
        if state.actual_phase.is_yellow:
            phase_remaining = max(
                0.0,
                self.engine.YELLOW_DURATION_SEC - (now - state.actual_phase_started_at),
            )
        elif state.actual_phase == SignalPhase.ALL_RED:
            phase_remaining = max(0.0, state.min_all_red_until - now)
        elif state.actual_phase.is_green:
            phase_remaining = max(0.0, state.min_green_until - now)

        manual_remaining = 0.0
        if state.mode == JunctionMode.MANUAL and state.manual_expires_at is not None:
            manual_remaining = max(0.0, state.manual_expires_at - now)

        active_vehicles = sorted(
            [
                {
                    "vehicle_id": vehicle.vehicle_id,
                    "vehicle_type": vehicle.vehicle_type.value,
                    "direction": vehicle.direction.value,
                    "sequence_no": vehicle.sequence_no,
                    "wait_sec": round(max(0.0, now - vehicle.arrived_at), 1),
                    "source_timestamp": vehicle.source_timestamp,
                }
                for vehicle in state.active_vehicles.values()
            ],
            key=lambda item: item["wait_sec"],
            reverse=True,
        )
        return {
            "junction_id": state.junction_id,
            "name": state.name,
            "description": state.description,
            "mode": state.mode.value,
            "desired_phase": state.desired_phase.value,
            "actual_phase": state.actual_phase.value,
            "desired_signals": state.desired_phase.to_signal_map(),
            "actual_signals": state.actual_phase.to_signal_map(),
            "states_synchronized": state.desired_phase == state.actual_phase,
            "phase_remaining_sec": round(phase_remaining, 1),
            "actual_phase_started_at": state.actual_phase_started_at,
            "manual_target_axis": state.manual_target_axis.value if state.manual_target_axis else None,
            "manual_remaining_sec": round(manual_remaining, 1),
            "controller_status": state.controller_status.value,
            "controller_sim_behavior": self.controller.get_behavior(state.junction_id).value,
            "pending_command_id": state.pending_command_id,
            "pending_target_phase": state.pending_target_phase.value if state.pending_target_phase else None,
            "command_timed_out": state.command_timed_out,
            "degraded_reason": state.degraded_reason,
            "queues": state.get_queue_counts(),
            "active_vehicles": active_vehicles,
            "scores": scores,
        }



def create_app(db_path: Optional[str] = None) -> FastAPI:
    selected_db = db_path or os.getenv("INTERLOCK_DB_PATH", "interlock.db")
    app_coordinator = InterlockCoordinator(selected_db)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await app_coordinator.startup()
        yield
        await app_coordinator.shutdown()

    application = FastAPI(
        title="CSI Smart Tech — Factory Floor Traffic & Bay Interlock System",
        version="3.1.0",
        lifespan=lifespan,
    )
    application.state.coordinator = app_coordinator

    allowed_origins = [
        origin.strip()
        for origin in os.getenv(
            "CORS_ORIGINS",
            "http://localhost:5173"
        ).split(",")
        if origin.strip()
    ]

    application.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

    @application.get("/api/health")
    async def health():
        return {"status": "ok", "junction_count": len(app_coordinator.junctions)}

    @application.get("/api/junctions")
    async def list_junctions():
        result = []
        for junction_id in list(app_coordinator.junctions):
            async with app_coordinator.get_lock(junction_id):
                result.append(app_coordinator.serialize_junction(app_coordinator.junctions[junction_id]))
        return result

    @application.post("/api/junctions", status_code=201)
    async def create_junction(req: CreateJunctionRequest):
        junction_id = req.junction_id.upper()
        async with app_coordinator.get_lock(junction_id):
            if junction_id in app_coordinator.junctions:
                raise HTTPException(status_code=409, detail=f"Junction {junction_id} already exists")
            now = time.time()
            state = JunctionState(
                junction_id=junction_id,
                name=req.name,
                description=req.description,
                phase_started_at=now,
                actual_phase_started_at=now,
                min_all_red_until=now + app_coordinator.engine.ALL_RED_DURATION_SEC,
            )
            audit = app_coordinator._new_audit(
                junction_id,
                "JUNCTION_CREATED",
                state.mode.value,
                f"Junction {junction_id} ({req.name}) configured dynamically in ALL_RED.",
                now,
            )
            app_coordinator.store.commit_transition(state, [audit])
            app_coordinator.junctions[junction_id] = state
            return app_coordinator.serialize_junction(state)

    @application.get("/api/junctions/{junction_id}")
    async def get_junction(junction_id: str):
        jid = junction_id.upper()
        if jid not in app_coordinator.junctions:
            raise HTTPException(status_code=404, detail=f"Junction {jid} not found")
        async with app_coordinator.get_lock(jid):
            return app_coordinator.serialize_junction(app_coordinator.junctions[jid])

    @application.post("/api/telemetry/events")
    async def ingest_telemetry_event(req: TelemetryEventRequest):
        jid = req.junction_id.upper()
        if jid not in app_coordinator.junctions:
            raise HTTPException(status_code=404, detail=f"Junction {jid} not found")

        async with app_coordinator.get_lock(jid):
            state = app_coordinator.junctions[jid]
            snapshot = copy.deepcopy(state)
            now = time.time()
            already_processed = app_coordinator.store.is_event_processed(req.event_id)
            domain_event = TelemetryEvent(
                event_id=req.event_id,
                junction_id=jid,
                event_type=req.event_type,
                vehicle_id=req.vehicle_id,
                vehicle_type=req.vehicle_type,
                sequence_no=req.sequence_no,
                timestamp=req.timestamp,
                direction=req.direction,
            )
            accepted, message, audits, phase_changed = app_coordinator.engine.ingest_telemetry(
                state,
                domain_event,
                is_duplicate=already_processed,
                now=now,
            )
            if not accepted:
                app_coordinator.junctions[jid] = snapshot
                raise HTTPException(status_code=422, detail=message)

            if already_processed:
                app_coordinator.store.commit_transition(state, audits)
                return {
                    "accepted": True,
                    "duplicate": True,
                    "message": message,
                    "junction": app_coordinator.serialize_junction(state),
                }

            try:
                committed = app_coordinator.store.commit_transition(
                    state,
                    audits,
                    processed_event_id=req.event_id,
                )
            except Exception:
                app_coordinator.junctions[jid] = snapshot
                raise
            if not committed:
                # Another request/process won the atomic idempotency insert.
                app_coordinator.junctions[jid] = snapshot
                duplicate_audit = app_coordinator._new_audit(
                    jid,
                    "DUPLICATE_EVENT_IGNORED",
                    snapshot.mode.value,
                    f"Concurrent duplicate event_id={req.event_id} ignored.",
                    now,
                )
                app_coordinator.store.commit_transition(snapshot, [duplicate_audit])
                return {
                    "accepted": True,
                    "duplicate": True,
                    "message": "Duplicate event_id ignored (idempotent)",
                    "junction": app_coordinator.serialize_junction(snapshot),
                }

            dispatch_audits: List[AuditRecord] = []
            await app_coordinator._dispatch_if_needed(state, phase_changed, now, dispatch_audits)
            if dispatch_audits:
                app_coordinator.store.commit_transition(state, dispatch_audits)
            return {
                "accepted": True,
                "duplicate": False,
                "message": message,
                "junction": app_coordinator.serialize_junction(state),
            }

    @application.post("/api/junctions/{junction_id}/commands")
    async def post_junction_command(junction_id: str, req: CommandRequest):
        jid = junction_id.upper()
        if jid not in app_coordinator.junctions:
            raise HTTPException(status_code=404, detail=f"Junction {jid} not found")

        async with app_coordinator.get_lock(jid):
            state = app_coordinator.junctions[jid]
            now = time.time()
            command = OperatorCommand(
                command_type=req.command_type,
                direction=req.direction,
                axis=req.axis,
                operator_id=req.operator_id,
                duration_sec=req.duration_sec,
            )
            accepted, message, audits, phase_changed = app_coordinator.engine.apply_command(
                state, command, now
            )
            if accepted:
                await app_coordinator._dispatch_if_needed(state, phase_changed, now, audits)
            else:
                if not any(record.event_type == "COMMAND_REJECTED" for record in audits):
                    audits.append(
                        app_coordinator._new_audit(
                            jid,
                            "COMMAND_REJECTED",
                            state.mode.value,
                            f"Operator command rejected: {message}",
                            now,
                            req.direction.value if req.direction else None,
                        )
                    )
            app_coordinator.store.commit_transition(state, audits)
            if not accepted:
                raise HTTPException(status_code=409, detail=message)
            return {
                "accepted": True,
                "message": message,
                "junction": app_coordinator.serialize_junction(state),
            }

    @application.post("/api/controller/ack")
    async def controller_ack_simulation(req: ControllerAckRequest):
        jid = req.junction_id.upper()
        if jid not in app_coordinator.junctions:
            raise HTTPException(status_code=404, detail=f"Junction {jid} not found")

        async with app_coordinator.get_lock(jid):
            state = app_coordinator.junctions[jid]
            now = time.time()
            audits: List[AuditRecord] = []

            if req.status == "ACK":
                if state.pending_command_id is not None:
                    if not req.command_id:
                        raise HTTPException(status_code=422, detail="command_id is required for a pending ACK")
                    if req.command_id != state.pending_command_id:
                        raise HTTPException(status_code=409, detail="Stale or mismatched controller command_id")
                # An ACK restores the simulated link to AUTO_ACK for subsequent commands.
                # A matching pending ACK still applies only its recorded target phase.
                app_coordinator.controller.set_behavior(jid, SimBehavior.AUTO_ACK)
                if state.pending_command_id is not None:
                    accepted_ack = app_coordinator.controller.acknowledge_pending(
                        state, req.command_id, now
                    )
                    if not accepted_ack:
                        raise HTTPException(status_code=409, detail="No matching pending controller command")
                    audits.append(
                        app_coordinator._new_audit(
                            jid,
                            "CONTROLLER_ACK",
                            state.mode.value,
                            f"PLC ACK accepted for command {req.command_id}; actual_phase={state.actual_phase.value}.",
                            now,
                        )
                    )
                else:
                    # An explicit ACK can restore the simulated link after NACK/OFFLINE.
                    # It is not treated as an ACK of an old command: a fresh desired
                    # command is dispatched and AUTO_ACK confirms that new command.
                    state.controller_status = ControllerLinkStatus.ONLINE
                    if state.desired_phase != state.actual_phase:
                        await app_coordinator._dispatch_if_needed(state, True, now, audits)
                    else:
                        audits.append(
                            app_coordinator._new_audit(
                                jid,
                                "CONTROLLER_LINK_RESTORED",
                                state.mode.value,
                                "Simulated controller link marked ONLINE; no pending phase command existed.",
                                now,
                            )
                        )
                # A late ACK may reveal that a previously requested GREEN executed
                # after timeout. Recompute fail-safe target from the newly confirmed phase.
                tick_audits, changed = app_coordinator.engine.tick(state, now)
                audits.extend(tick_audits)
                await app_coordinator._dispatch_if_needed(state, changed, now, audits)

            elif req.status == "NACK":
                if state.pending_command_id is not None:
                    if not req.command_id:
                        raise HTTPException(status_code=422, detail="command_id is required to NACK a pending command")
                    if req.command_id != state.pending_command_id:
                        raise HTTPException(status_code=409, detail="Stale or mismatched controller command_id")
                app_coordinator.controller.set_behavior(jid, SimBehavior.NACK)
                if state.pending_command_id is not None:
                    if not app_coordinator.controller.reject_pending(state, req.command_id):
                        raise HTTPException(status_code=409, detail="Stale or mismatched controller command_id")
                else:
                    state.controller_status = ControllerLinkStatus.DIVERGED
                reason = req.reason or "Simulated PLC NACK fault"
                audits.append(
                    app_coordinator._new_audit(
                        jid, "CONTROLLER_NACK", state.mode.value, reason, now
                    )
                )
                degraded_audits, phase_changed = app_coordinator.engine.enter_degraded(
                    state, now, reason=reason, link_status=ControllerLinkStatus.DIVERGED
                )
                audits.extend(degraded_audits)
                if phase_changed:
                    await app_coordinator._dispatch_if_needed(state, True, now, audits)

            elif req.status == "OFFLINE":
                app_coordinator.controller.set_behavior(jid, SimBehavior.OFFLINE)
                reason = req.reason or "Simulated PLC communication loss (OFFLINE)"
                audits.append(
                    app_coordinator._new_audit(
                        jid, "CONTROLLER_OFFLINE", state.mode.value, reason, now
                    )
                )
                degraded_audits, phase_changed = app_coordinator.engine.enter_degraded(
                    state, now, reason=reason, link_status=ControllerLinkStatus.OFFLINE
                )
                audits.extend(degraded_audits)
                if phase_changed:
                    await app_coordinator._dispatch_if_needed(state, True, now, audits)

            elif req.status == "DELAYED_ACK":
                app_coordinator.controller.set_behavior(
                    jid, SimBehavior.DELAYED_ACK, delay_ms=req.delay_ms
                )
                if state.pending_command_id is not None:
                    app_coordinator.controller.schedule_existing_pending(
                        state,
                        app_coordinator._on_delayed_plc_ack,
                        delay_ms=req.delay_ms,
                    )
                audits.append(
                    app_coordinator._new_audit(
                        jid,
                        "CONTROLLER_SIM_DELAYED",
                        state.mode.value,
                        f"PLC simulator configured for DELAYED_ACK ({req.delay_ms}ms).",
                        now,
                    )
                )

            elif req.status == "MANUAL_ACK":
                app_coordinator.controller.set_behavior(jid, SimBehavior.MANUAL_ACK)
                if state.pending_command_id is not None:
                    state.controller_status = ControllerLinkStatus.DELAYED
                audits.append(
                    app_coordinator._new_audit(
                        jid,
                        "CONTROLLER_SIM_MANUAL_ACK",
                        state.mode.value,
                        "PLC simulator configured to wait for an explicit ACK API call.",
                        now,
                    )
                )

            app_coordinator.store.commit_transition(state, audits)
            return {
                "status": req.status,
                "junction": app_coordinator.serialize_junction(state),
            }

    @application.get("/api/junctions/{junction_id}/history")
    async def get_junction_history(
        junction_id: str,
        event_type: Optional[str] = Query(default=None, min_length=1, max_length=80),
        direction: Optional[str] = Query(default=None, pattern="^(NORTH|SOUTH|EAST|WEST|NORTH_SOUTH|EAST_WEST)$"),
        mode: Optional[str] = Query(default=None, pattern="^(AUTOMATIC|MANUAL|EMERGENCY|DEGRADED)$"),
        limit: int = Query(default=100, ge=1, le=500),
    ):
        jid = junction_id.upper()
        if jid not in app_coordinator.junctions:
            raise HTTPException(status_code=404, detail=f"Junction {jid} not found")
        return app_coordinator.store.query_audit_logs(
            junction_id=jid,
            event_type=event_type,
            direction=direction,
            mode=mode,
            limit=limit,
        )

    return application


app = create_app()
coordinator = app.state.coordinator
