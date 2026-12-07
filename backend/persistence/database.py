"""SQLite persistence with atomic state/event/audit commits and conservative restart recovery."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from domain.models import (
    ALL_RED_CLEARANCE_SECONDS,
    AuditRecord,
    Axis,
    ControllerLinkStatus,
    Direction,
    JunctionMode,
    JunctionState,
    SignalPhase,
    VehicleEntry,
    VehicleType,
)


class PersistenceStore:
    def __init__(self, db_path: str = "interlock.db") -> None:
        self.db_path = str(db_path)
        self._db_lock = threading.RLock()
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True) if self.db_path != ":memory:" else None
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=15000;")
        if self.db_path != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=FULL;")
        return conn

    def _init_schema(self) -> None:
        with self._db_lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS junctions (
                    junction_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS processed_events (
                    event_id TEXT PRIMARY KEY,
                    junction_id TEXT NOT NULL,
                    processed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    junction_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    direction TEXT,
                    mode TEXT NOT NULL,
                    details TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_audit_junction_time
                    ON audit_logs (junction_id, id DESC);
                CREATE INDEX IF NOT EXISTS idx_processed_junction
                    ON processed_events (junction_id, event_id);
                """
            )

    def _serialize_state(self, state: JunctionState) -> str:
        payload = {
            "junction_id": state.junction_id,
            "name": state.name,
            "description": state.description,
            "mode": state.mode.value,
            "desired_phase": state.desired_phase.value,
            "actual_phase": state.actual_phase.value,
            "phase_started_at": state.phase_started_at,
            "actual_phase_started_at": state.actual_phase_started_at,
            "min_all_red_until": state.min_all_red_until,
            "min_green_until": state.min_green_until,
            "active_vehicles": {
                vehicle_id: {
                    "vehicle_id": vehicle.vehicle_id,
                    "vehicle_type": vehicle.vehicle_type.value,
                    "direction": vehicle.direction.value,
                    "sequence_no": vehicle.sequence_no,
                    "arrived_at": vehicle.arrived_at,
                    "source_timestamp": vehicle.source_timestamp,
                }
                for vehicle_id, vehicle in state.active_vehicles.items()
            },
            "vehicle_seq_watermarks": state.vehicle_seq_watermarks,
            "manual_target_axis": state.manual_target_axis.value if state.manual_target_axis else None,
            "manual_expires_at": state.manual_expires_at,
            "controller_status": state.controller_status.value,
            "pending_command_id": state.pending_command_id,
            "pending_target_phase": state.pending_target_phase.value if state.pending_target_phase else None,
            "command_sent_at": state.command_sent_at,
            "command_timed_out": state.command_timed_out,
            "degraded_reason": state.degraded_reason,
            "last_ns_served_at": state.last_ns_served_at,
            "last_ew_served_at": state.last_ew_served_at,
        }
        return json.dumps(payload, separators=(",", ":"), sort_keys=True)

    def _deserialize_state(self, raw: str) -> JunctionState:
        data = json.loads(raw)
        vehicles = {
            vehicle_id: VehicleEntry(
                vehicle_id=item["vehicle_id"],
                vehicle_type=VehicleType(item["vehicle_type"]),
                direction=Direction(item["direction"]),
                sequence_no=int(item["sequence_no"]),
                arrived_at=float(item["arrived_at"]),
                source_timestamp=item.get("source_timestamp"),
            )
            for vehicle_id, item in data.get("active_vehicles", {}).items()
        }
        return JunctionState(
            junction_id=data["junction_id"],
            name=data["name"],
            description=data.get("description", ""),
            mode=JunctionMode(data.get("mode", JunctionMode.AUTOMATIC.value)),
            desired_phase=SignalPhase(data.get("desired_phase", SignalPhase.ALL_RED.value)),
            actual_phase=SignalPhase(data.get("actual_phase", SignalPhase.ALL_RED.value)),
            phase_started_at=float(data.get("phase_started_at", 0.0)),
            actual_phase_started_at=float(data.get("actual_phase_started_at", data.get("phase_started_at", 0.0))),
            min_all_red_until=float(data.get("min_all_red_until", 0.0)),
            min_green_until=float(data.get("min_green_until", 0.0)),
            active_vehicles=vehicles,
            vehicle_seq_watermarks={k: int(v) for k, v in data.get("vehicle_seq_watermarks", {}).items()},
            manual_target_axis=Axis(data["manual_target_axis"]) if data.get("manual_target_axis") else None,
            manual_expires_at=data.get("manual_expires_at"),
            controller_status=ControllerLinkStatus(data.get("controller_status", "ONLINE")),
            pending_command_id=data.get("pending_command_id"),
            pending_target_phase=(
                SignalPhase(data["pending_target_phase"])
                if data.get("pending_target_phase")
                else None
            ),
            command_sent_at=data.get("command_sent_at"),
            command_timed_out=bool(data.get("command_timed_out", False)),
            degraded_reason=data.get("degraded_reason"),
            last_ns_served_at=float(data.get("last_ns_served_at", 0.0)),
            last_ew_served_at=float(data.get("last_ew_served_at", 0.0)),
        )

    @staticmethod
    def _utc_now_iso(now: Optional[float] = None) -> str:
        stamp = time.time() if now is None else now
        return datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat()

    def load_all_junctions_with_crash_recovery(self) -> Dict[str, JunctionState]:
        """Load saved state, latch DEGRADED, and request safe clearance after every restart.

        The persisted actual phase is the last controller-confirmed phase, not a claim that
        the physical controller has been read back after restart. The simulated adapter
        can ACK the safe transition; a real PLC adapter must perform live readback.
        """
        now = time.time()
        now_iso = self._utc_now_iso(now)
        loaded: Dict[str, JunctionState] = {}

        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            rows = conn.execute("SELECT junction_id, state_json FROM junctions").fetchall()
            for row in rows:
                state = self._deserialize_state(row["state_json"])
                previous_mode = state.mode.value
                previous_desired = state.desired_phase.value
                previous_actual = state.actual_phase.value

                # Do not invent a new actual state. Use the last confirmed state and
                # force the controller through the next safe clearance sequence.
                state.mode = JunctionMode.DEGRADED
                state.degraded_reason = "Application restart: safe controller reconciliation required"
                state.manual_target_axis = None
                state.manual_expires_at = None
                state.pending_command_id = None
                state.pending_target_phase = None
                state.command_sent_at = None
                state.command_timed_out = False
                state.controller_status = ControllerLinkStatus.ONLINE  # simulated PLC is available
                state.desired_phase = self._safe_phase_for_recovery(state.actual_phase)
                state.phase_started_at = now
                if state.actual_phase.is_yellow:
                    # Restart the full clearance dwell conservatively after process recovery.
                    state.actual_phase_started_at = now
                elif state.actual_phase == SignalPhase.ALL_RED:
                    state.actual_phase_started_at = now
                    state.min_all_red_until = now + ALL_RED_CLEARANCE_SECONDS

                conn.execute(
                    """INSERT INTO audit_logs
                       (junction_id, event_type, direction, mode, details, timestamp)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        state.junction_id,
                        "CRASH_RECOVERY_SAFE_BOOT",
                        None,
                        state.mode.value,
                        "Restart recovery: "
                        f"previous_mode={previous_mode}, previous_desired={previous_desired}, "
                        f"last_confirmed_actual={previous_actual}; requested_safe_desired="
                        f"{state.desired_phase.value}. Actual state was not fabricated.",
                        now_iso,
                    ),
                )
                conn.execute(
                    "UPDATE junctions SET state_json=?, updated_at=? WHERE junction_id=?",
                    (self._serialize_state(state), now_iso, state.junction_id),
                )
                loaded[state.junction_id] = state
            conn.commit()
        return loaded

    @staticmethod
    def _safe_phase_for_recovery(actual: SignalPhase) -> SignalPhase:
        if actual == SignalPhase.NS_GREEN:
            return SignalPhase.NS_YELLOW
        if actual == SignalPhase.EW_GREEN:
            return SignalPhase.EW_YELLOW
        if actual.is_yellow:
            return actual
        return SignalPhase.ALL_RED

    def is_event_processed(self, event_id: str) -> bool:
        with self._db_lock, self._connect() as conn:
            return conn.execute(
                "SELECT 1 FROM processed_events WHERE event_id=?", (event_id,)
            ).fetchone() is not None

    def commit_transition(
        self,
        state: JunctionState,
        audits: List[AuditRecord],
        processed_event_id: Optional[str] = None,
    ) -> bool:
        """Atomically persist state, an optional idempotency key, and audit entries.

        Returns False without writing anything when processed_event_id already exists.
        """
        now_iso = self._utc_now_iso()
        serialized = self._serialize_state(state)
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if processed_event_id:
                    cursor = conn.execute(
                        "INSERT OR IGNORE INTO processed_events(event_id,junction_id,processed_at) VALUES(?,?,?)",
                        (processed_event_id, state.junction_id, now_iso),
                    )
                    if cursor.rowcount == 0:
                        conn.rollback()
                        return False

                conn.execute(
                    """INSERT INTO junctions(junction_id,name,description,state_json,updated_at)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(junction_id) DO UPDATE SET
                         name=excluded.name,
                         description=excluded.description,
                         state_json=excluded.state_json,
                         updated_at=excluded.updated_at""",
                    (state.junction_id, state.name, state.description, serialized, now_iso),
                )
                for audit in audits:
                    conn.execute(
                        """INSERT INTO audit_logs
                           (junction_id,event_type,direction,mode,details,timestamp)
                           VALUES(?,?,?,?,?,?)""",
                        (
                            audit.junction_id,
                            audit.event_type,
                            audit.direction,
                            audit.mode,
                            audit.details,
                            audit.timestamp,
                        ),
                    )
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise

    def query_audit_logs(
        self,
        junction_id: str,
        event_type: Optional[str] = None,
        direction: Optional[str] = None,
        mode: Optional[str] = None,
        limit: int = 100,
    ) -> List[dict]:
        query = (
            "SELECT id,junction_id,event_type,direction,mode,details,timestamp "
            "FROM audit_logs WHERE junction_id=?"
        )
        params: list = [junction_id]
        if event_type:
            query += " AND event_type=?"
            params.append(event_type)
        if direction:
            query += " AND direction=?"
            params.append(direction)
        if mode:
            query += " AND mode=?"
            params.append(mode)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(min(max(1, int(limit)), 500))
        with self._db_lock, self._connect() as conn:
            return [dict(row) for row in conn.execute(query, params).fetchall()]
