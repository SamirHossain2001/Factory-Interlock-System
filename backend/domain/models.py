"""Domain models and safety invariants for the factory traffic interlock."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Optional


YELLOW_CLEARANCE_SECONDS = 5.0
ALL_RED_CLEARANCE_SECONDS = 2.0
MIN_GREEN_SECONDS = 4.0


class Direction(str, Enum):
    NORTH = "NORTH"
    SOUTH = "SOUTH"
    EAST = "EAST"
    WEST = "WEST"

    @property
    def axis(self) -> "Axis":
        return Axis.NORTH_SOUTH if self in (Direction.NORTH, Direction.SOUTH) else Axis.EAST_WEST


class Axis(str, Enum):
    NORTH_SOUTH = "NORTH_SOUTH"
    EAST_WEST = "EAST_WEST"


class SignalPhase(str, Enum):
    ALL_RED = "ALL_RED"
    NS_GREEN = "NS_GREEN"
    NS_YELLOW = "NS_YELLOW"
    EW_GREEN = "EW_GREEN"
    EW_YELLOW = "EW_YELLOW"

    def to_signal_map(self) -> Dict[str, str]:
        if self == SignalPhase.NS_GREEN:
            return {"NORTH": "GREEN", "SOUTH": "GREEN", "EAST": "RED", "WEST": "RED"}
        if self == SignalPhase.NS_YELLOW:
            return {"NORTH": "YELLOW", "SOUTH": "YELLOW", "EAST": "RED", "WEST": "RED"}
        if self == SignalPhase.EW_GREEN:
            return {"NORTH": "RED", "SOUTH": "RED", "EAST": "GREEN", "WEST": "GREEN"}
        if self == SignalPhase.EW_YELLOW:
            return {"NORTH": "RED", "SOUTH": "RED", "EAST": "YELLOW", "WEST": "YELLOW"}
        return {"NORTH": "RED", "SOUTH": "RED", "EAST": "RED", "WEST": "RED"}

    @property
    def active_axis(self) -> Optional[Axis]:
        if self in (SignalPhase.NS_GREEN, SignalPhase.NS_YELLOW):
            return Axis.NORTH_SOUTH
        if self in (SignalPhase.EW_GREEN, SignalPhase.EW_YELLOW):
            return Axis.EAST_WEST
        return None

    @property
    def is_green(self) -> bool:
        return self in (SignalPhase.NS_GREEN, SignalPhase.EW_GREEN)

    @property
    def is_yellow(self) -> bool:
        return self in (SignalPhase.NS_YELLOW, SignalPhase.EW_YELLOW)


class VehicleType(str, Enum):
    EMERGENCY = "EMERGENCY"
    TRUCK = "TRUCK"
    FORKLIFT = "FORKLIFT"
    EMPLOYEE_VEHICLE = "EMPLOYEE_VEHICLE"

    @property
    def priority_weight(self) -> float:
        return {
            VehicleType.EMERGENCY: 1000.0,
            VehicleType.TRUCK: 30.0,
            VehicleType.FORKLIFT: 15.0,
            VehicleType.EMPLOYEE_VEHICLE: 5.0,
        }[self]


class JunctionMode(str, Enum):
    AUTOMATIC = "AUTOMATIC"
    MANUAL = "MANUAL"
    EMERGENCY = "EMERGENCY"
    DEGRADED = "DEGRADED"


class ControllerLinkStatus(str, Enum):
    ONLINE = "ONLINE"
    DELAYED = "DELAYED"
    OFFLINE = "OFFLINE"
    DIVERGED = "DIVERGED"


class TelemetryEventType(str, Enum):
    VEHICLE_ARRIVED = "VEHICLE_ARRIVED"
    VEHICLE_CLEARED = "VEHICLE_CLEARED"


class CommandType(str, Enum):
    MANUAL_GREEN_REQUEST = "MANUAL_GREEN_REQUEST"
    RETURN_TO_AUTOMATIC = "RETURN_TO_AUTOMATIC"
    RECOVER_FAILSAFE = "RECOVER_FAILSAFE"


@dataclass
class VehicleEntry:
    vehicle_id: str
    vehicle_type: VehicleType
    direction: Direction
    sequence_no: int
    arrived_at: float  # Server receipt time; used for deterministic wait-time scoring.
    source_timestamp: Optional[str] = None  # Original sensor timestamp, retained for audit/debugging.


@dataclass
class TelemetryEvent:
    event_id: str
    junction_id: str
    event_type: TelemetryEventType
    vehicle_id: str
    vehicle_type: VehicleType
    sequence_no: int
    timestamp: str
    direction: Optional[Direction] = None


@dataclass
class OperatorCommand:
    command_type: CommandType
    direction: Optional[Direction] = None
    axis: Optional[Axis] = None
    operator_id: str = "OPERATOR"
    duration_sec: float = 45.0


@dataclass
class AuditRecord:
    junction_id: str
    event_type: str
    direction: Optional[str]
    mode: str
    details: str
    timestamp: str


class SafetyInvariantViolation(RuntimeError):
    """Raised when a signal state would violate an interlock invariant."""


@dataclass
class JunctionState:
    junction_id: str
    name: str
    description: str = ""
    mode: JunctionMode = JunctionMode.AUTOMATIC
    desired_phase: SignalPhase = SignalPhase.ALL_RED
    actual_phase: SignalPhase = SignalPhase.ALL_RED
    # phase_started_at records when the desired command was requested.
    phase_started_at: float = 0.0
    # Safety dwell timers are based on the time an actual phase was ACKed.
    actual_phase_started_at: float = 0.0
    min_all_red_until: float = 0.0
    min_green_until: float = 0.0
    active_vehicles: Dict[str, VehicleEntry] = field(default_factory=dict)
    vehicle_seq_watermarks: Dict[str, int] = field(default_factory=dict)
    manual_target_axis: Optional[Axis] = None
    manual_expires_at: Optional[float] = None
    controller_status: ControllerLinkStatus = ControllerLinkStatus.ONLINE
    pending_command_id: Optional[str] = None
    pending_target_phase: Optional[SignalPhase] = None
    command_sent_at: Optional[float] = None
    command_timed_out: bool = False
    degraded_reason: Optional[str] = None
    last_ns_served_at: float = 0.0
    last_ew_served_at: float = 0.0

    def confirm_actual_phase(self, phase: SignalPhase, now: float) -> None:
        """Record a controller-confirmed phase and start its physical dwell timer."""
        self.actual_phase = phase
        self.actual_phase_started_at = now
        if phase == SignalPhase.ALL_RED:
            self.min_all_red_until = now + ALL_RED_CLEARANCE_SECONDS
        elif phase.is_green:
            self.min_green_until = now + MIN_GREEN_SECONDS

    def assert_safety_invariants(self) -> None:
        for label, phase in (("desired", self.desired_phase), ("actual", self.actual_phase)):
            signals = phase.to_signal_map()
            ns_green = signals["NORTH"] == "GREEN" or signals["SOUTH"] == "GREEN"
            ew_green = signals["EAST"] == "GREEN" or signals["WEST"] == "GREEN"
            if ns_green and ew_green:
                raise SafetyInvariantViolation(
                    f"CRITICAL INVARIANT BREACH ({label}): conflicting greens: {signals}"
                )

    def get_queue_counts(self) -> Dict[str, int]:
        counts = {direction.value: 0 for direction in Direction}
        for vehicle in self.active_vehicles.values():
            counts[vehicle.direction.value] += 1
        return counts
