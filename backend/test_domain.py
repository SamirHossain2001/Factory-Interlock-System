"""
Unit Tests for Framework-Agnostic Domain Engine
Verifies safety invariants, clearance timing, idempotency, sequence handling,
emergency preemption, phase scoring, and fail-safe watchdogs without HTTP or a browser.
"""
import os
import sys

# Ensure 'backend/' is on sys.path whether invoked via `pytest` or `python -m pytest`
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

from domain.engine import InterlockDomainEngine
from domain.models import (
    Axis,
    CommandType,
    Direction,
    JunctionMode,
    JunctionState,
    OperatorCommand,
    SignalPhase,
    TelemetryEvent,
    TelemetryEventType,
    VehicleType,
)


def make_state() -> JunctionState:
    return JunctionState(junction_id="JUNC-TEST", name="Test Junction", phase_started_at=100.0)


def test_mandatory_clearance_sequence_no_direct_green_to_green():
    engine = InterlockDomainEngine()
    state = make_state()

    # 1. Truck arrives NORTH -> ALL_RED transitions to NS_GREEN
    ev1 = TelemetryEvent(
        event_id="e1",
        junction_id="JUNC-TEST",
        event_type=TelemetryEventType.VEHICLE_ARRIVED,
        direction=Direction.NORTH,
        vehicle_id="T1",
        vehicle_type=VehicleType.TRUCK,
        sequence_no=1,
        timestamp="2026-12-07T00:00:00Z",
    )
    engine.ingest_telemetry(state, ev1, is_duplicate=False, now=100.0)
    engine.tick(state, now=100.1)
    assert state.desired_phase == SignalPhase.NS_GREEN

    # 2. Emergency arrives EAST -> must go NS_YELLOW (5s) -> ALL_RED (2s) -> EW_GREEN
    ev2 = TelemetryEvent(
        event_id="e2",
        junction_id="JUNC-TEST",
        event_type=TelemetryEventType.VEHICLE_ARRIVED,
        direction=Direction.EAST,
        vehicle_id="AMB1",
        vehicle_type=VehicleType.EMERGENCY,
        sequence_no=1,
        timestamp="2026-12-07T00:00:01Z",
    )
    engine.ingest_telemetry(state, ev2, is_duplicate=False, now=101.0)
    assert state.mode == JunctionMode.EMERGENCY
    assert state.desired_phase == SignalPhase.NS_YELLOW

    # At +4.9s still YELLOW (forbidden to jump early)
    engine.tick(state, now=105.9)
    assert state.desired_phase == SignalPhase.NS_YELLOW

    # At +5.0s transitions to ALL_RED
    engine.tick(state, now=106.0)
    assert state.desired_phase == SignalPhase.ALL_RED

    # At +6.9s still ALL_RED (mandatory 2s clearance)
    engine.tick(state, now=107.9)
    assert state.desired_phase == SignalPhase.ALL_RED

    # At +7.0s transitions safely to EW_GREEN
    engine.tick(state, now=108.0)
    assert state.desired_phase == SignalPhase.EW_GREEN


def test_idempotency_and_out_of_order_never_negative():
    engine = InterlockDomainEngine()
    state = make_state()

    arr = TelemetryEvent(
        event_id="e-10",
        junction_id="JUNC-TEST",
        event_type=TelemetryEventType.VEHICLE_ARRIVED,
        direction=Direction.SOUTH,
        vehicle_id="FK1",
        vehicle_type=VehicleType.FORKLIFT,
        sequence_no=1,
        timestamp="2026-12-07T00:00:00Z",
    )
    engine.ingest_telemetry(state, arr, is_duplicate=False, now=100.0)
    # Duplicate arrival
    engine.ingest_telemetry(state, arr, is_duplicate=True, now=100.5)
    assert state.get_queue_counts()["SOUTH"] == 1

    # Valid clear (seq=2) without direction field (tests auto-inference)
    clr = TelemetryEvent(
        event_id="e-11",
        junction_id="JUNC-TEST",
        event_type=TelemetryEventType.VEHICLE_CLEARED,
        vehicle_id="FK1",
        vehicle_type=VehicleType.FORKLIFT,
        sequence_no=2,
        timestamp="2026-12-07T00:00:02Z",
    )
    engine.ingest_telemetry(state, clr, is_duplicate=False, now=102.0)
    assert state.get_queue_counts()["SOUTH"] == 0

    # Out-of-order delayed arrival (seq=1 <= watermark 2) must be ignored
    stale_arr = TelemetryEvent(
        event_id="e-12",
        junction_id="JUNC-TEST",
        event_type=TelemetryEventType.VEHICLE_ARRIVED,
        direction=Direction.SOUTH,
        vehicle_id="FK1",
        vehicle_type=VehicleType.FORKLIFT,
        sequence_no=1,
        timestamp="2026-12-07T00:00:01Z",
    )
    engine.ingest_telemetry(state, stale_arr, is_duplicate=False, now=103.0)
    assert state.get_queue_counts()["SOUTH"] == 0

    # Extra clear for unknown vehicle must never drop queue below 0
    extra_clr = TelemetryEvent(
        event_id="e-13",
        junction_id="JUNC-TEST",
        event_type=TelemetryEventType.VEHICLE_CLEARED,
        direction=Direction.SOUTH,
        vehicle_id="FK99",
        vehicle_type=VehicleType.FORKLIFT,
        sequence_no=1,
        timestamp="2026-12-07T00:00:04Z",
    )
    engine.ingest_telemetry(state, extra_clr, is_duplicate=False, now=104.0)
    assert state.get_queue_counts()["SOUTH"] == 0


def test_emergency_preempts_manual_override():
    engine = InterlockDomainEngine()
    state = make_state()

    cmd = OperatorCommand(
        command_type=CommandType.MANUAL_GREEN_REQUEST,
        axis=Axis.NORTH_SOUTH,
        duration_sec=30.0,
    )
    ok, _, _, _ = engine.apply_command(state, cmd, now=100.0)
    assert ok is True
    assert state.mode == JunctionMode.MANUAL
    assert state.desired_phase == SignalPhase.NS_GREEN

    # Emergency arrives on WEST -> preempts MANUAL
    em = TelemetryEvent(
        event_id="e-99",
        junction_id="JUNC-TEST",
        event_type=TelemetryEventType.VEHICLE_ARRIVED,
        direction=Direction.WEST,
        vehicle_id="EM-1",
        vehicle_type=VehicleType.EMERGENCY,
        sequence_no=1,
        timestamp="2026-12-07T00:00:05Z",
    )
    engine.ingest_telemetry(state, em, is_duplicate=False, now=105.0)
    assert state.mode == JunctionMode.EMERGENCY
    assert state.desired_phase == SignalPhase.NS_YELLOW


def test_starvation_protection_bonus():
    engine = InterlockDomainEngine()
    state = make_state()

    emp = TelemetryEvent(
        event_id="e-emp",
        junction_id="JUNC-TEST",
        event_type=TelemetryEventType.VEHICLE_ARRIVED,
        direction=Direction.EAST,
        vehicle_id="EMP-1",
        vehicle_type=VehicleType.EMPLOYEE_VEHICLE,
        sequence_no=1,
        timestamp="2026-12-07T00:00:00Z",
    )
    engine.ingest_telemetry(state, emp, is_duplicate=False, now=100.0)

    # At 10s wait (<25s threshold), no starvation bonus
    scores_early = engine.calculate_phase_scores(state, now=110.0)
    assert scores_early["EAST_WEST"]["starvation_bonus"] == 0.0

    # At 25s wait (>=25s threshold), +500 starvation bonus activates
    scores_starved = engine.calculate_phase_scores(state, now=125.0)
    assert scores_starved["EAST_WEST"]["starvation_bonus"] == 500.0
    assert scores_starved["EAST_WEST"]["score"] > 500.0


def test_controller_ack_timeout_triggers_degraded_failsafe():
    engine = InterlockDomainEngine()
    state = make_state()

    # Simulate unacknowledged command sent at t=100.0
    state.desired_phase = SignalPhase.NS_GREEN
    state.actual_phase = SignalPhase.ALL_RED
    state.command_sent_at = 100.0

    # After 3.5s (> 3.0s timeout), tick must force DEGRADED / FAIL_SAFE
    engine.tick(state, now=103.5)
    assert state.mode == JunctionMode.DEGRADED
    assert state.desired_phase == SignalPhase.ALL_RED