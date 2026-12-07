from domain.engine import InterlockDomainEngine
from domain.models import (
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
    VehicleEntry,
)


def make_state(**overrides):
    values = dict(
        junction_id="JUNC-TEST",
        name="Test Junction",
        desired_phase=SignalPhase.ALL_RED,
        actual_phase=SignalPhase.ALL_RED,
        phase_started_at=100.0,
        actual_phase_started_at=100.0,
        min_all_red_until=102.0,
    )
    values.update(overrides)
    return JunctionState(**values)


def make_event(
    event_id,
    event_type,
    vehicle_id,
    sequence_no,
    vehicle_type=VehicleType.TRUCK,
    direction=Direction.NORTH,
):
    return TelemetryEvent(
        event_id=event_id,
        junction_id="JUNC-TEST",
        event_type=event_type,
        vehicle_id=vehicle_id,
        vehicle_type=vehicle_type,
        sequence_no=sequence_no,
        timestamp="2026-12-07T00:00:00Z",
        direction=direction,
    )


def test_clearance_timers_start_after_actual_ack_not_desired_request():
    engine = InterlockDomainEngine()
    state = make_state(
        mode=JunctionMode.EMERGENCY,
        desired_phase=SignalPhase.NS_YELLOW,
        actual_phase=SignalPhase.NS_GREEN,
        phase_started_at=100.0,
        actual_phase_started_at=90.0,
        min_green_until=94.0,
    )
    state.active_vehicles["EM-EAST"] = VehicleEntry(
        vehicle_id="EM-EAST",
        vehicle_type=VehicleType.EMERGENCY,
        direction=Direction.EAST,
        sequence_no=1,
        arrived_at=95.0,
    )

    # Desired has been yellow for >5 seconds, but the PLC still reports green.
    audits, changed = engine.tick(state, now=106.0)
    assert state.desired_phase == SignalPhase.NS_YELLOW
    assert state.actual_phase == SignalPhase.NS_GREEN
    assert changed is False

    # The PLC ACKs yellow at 106. The 5-second dwell starts at this ACK.
    state.confirm_actual_phase(SignalPhase.NS_YELLOW, 106.0)
    engine.tick(state, now=110.9)
    assert state.desired_phase == SignalPhase.NS_YELLOW

    engine.tick(state, now=111.0)
    assert state.desired_phase == SignalPhase.ALL_RED
    assert state.actual_phase == SignalPhase.NS_YELLOW

    # The PLC then ACKs all-red; the mandatory 2-second dwell starts now.
    state.confirm_actual_phase(SignalPhase.ALL_RED, 111.0)
    state.desired_phase = SignalPhase.ALL_RED
    engine.tick(state, now=112.9)
    assert state.desired_phase == SignalPhase.ALL_RED

    engine.tick(state, now=113.0)
    assert state.desired_phase == SignalPhase.EW_GREEN
    assert state.actual_phase == SignalPhase.ALL_RED  # Green is only desired until PLC ACKs.


def test_oldest_active_emergency_wins_direction_arbitration():
    engine = InterlockDomainEngine()
    state = make_state(
        desired_phase=SignalPhase.NS_GREEN,
        actual_phase=SignalPhase.NS_GREEN,
        actual_phase_started_at=100.0,
        min_green_until=104.0,
    )
    state.active_vehicles["EM-EAST"] = VehicleEntry(
        vehicle_id="EM-EAST",
        vehicle_type=VehicleType.EMERGENCY,
        direction=Direction.EAST,
        sequence_no=1,
        arrived_at=101.0,
    )
    state.mode = JunctionMode.EMERGENCY

    # A newer emergency on NORTH must not replace the older EAST emergency target.
    event = make_event(
        "em-north", TelemetryEventType.VEHICLE_ARRIVED, "EM-NORTH", 1,
        VehicleType.EMERGENCY, Direction.NORTH
    )
    accepted, _, _, changed = engine.ingest_telemetry(state, event, False, now=102.0)
    assert accepted
    assert state.mode == JunctionMode.EMERGENCY
    # Current green is NS, so oldest emergency is EAST and NS must go yellow.
    assert state.desired_phase == SignalPhase.NS_YELLOW
    assert changed


def test_idempotency_sequence_order_and_queue_floor():
    engine = InterlockDomainEngine()
    state = make_state()

    arrival = make_event(
        "e-1", TelemetryEventType.VEHICLE_ARRIVED, "FK1", 1,
        VehicleType.FORKLIFT, Direction.SOUTH
    )
    accepted, _, _, _ = engine.ingest_telemetry(state, arrival, False, now=100.0)
    assert accepted
    engine.ingest_telemetry(state, arrival, True, now=100.5)
    assert state.get_queue_counts()["SOUTH"] == 1

    clear = make_event(
        "e-2", TelemetryEventType.VEHICLE_CLEARED, "FK1", 2,
        VehicleType.FORKLIFT, Direction.SOUTH
    )
    engine.ingest_telemetry(state, clear, False, now=102.0)
    assert state.get_queue_counts()["SOUTH"] == 0

    stale_arrival = make_event(
        "e-3", TelemetryEventType.VEHICLE_ARRIVED, "FK1", 1,
        VehicleType.FORKLIFT, Direction.SOUTH
    )
    accepted, message, _, _ = engine.ingest_telemetry(state, stale_arrival, False, now=103.0)
    assert accepted and "Out-of-order" in message
    assert state.get_queue_counts()["SOUTH"] == 0

    unknown_clear = make_event(
        "e-4", TelemetryEventType.VEHICLE_CLEARED, "UNKNOWN", 1,
        VehicleType.FORKLIFT, Direction.SOUTH
    )
    engine.ingest_telemetry(state, unknown_clear, False, now=104.0)
    assert state.get_queue_counts()["SOUTH"] == 0


def test_emergency_preempts_manual_override():
    engine = InterlockDomainEngine()
    state = make_state(
        mode=JunctionMode.AUTOMATIC,
        desired_phase=SignalPhase.NS_GREEN,
        actual_phase=SignalPhase.NS_GREEN,
        actual_phase_started_at=100.0,
    )
    manual = OperatorCommand(
        command_type=CommandType.MANUAL_GREEN_REQUEST,
        axis=Axis.EAST_WEST,
        duration_sec=60.0,
    )
    accepted, _, _, changed = engine.apply_command(state, manual, now=101.0)
    assert accepted and changed
    assert state.mode == JunctionMode.MANUAL
    assert state.manual_target_axis == Axis.EAST_WEST
    assert state.desired_phase == SignalPhase.NS_YELLOW

    emergency = make_event(
        "em-preempt", TelemetryEventType.VEHICLE_ARRIVED, "AMB-1", 1,
        VehicleType.EMERGENCY, Direction.EAST
    )
    accepted, _, _, _ = engine.ingest_telemetry(state, emergency, False, now=102.0)
    assert accepted
    assert state.mode == JunctionMode.EMERGENCY
    assert state.manual_target_axis is None
    assert state.manual_expires_at is None
    assert state.desired_phase == SignalPhase.NS_YELLOW


def test_manual_direction_axis_conflict_rejected():
    engine = InterlockDomainEngine()
    state = make_state()
    command = OperatorCommand(
        command_type=CommandType.MANUAL_GREEN_REQUEST,
        axis=Axis.NORTH_SOUTH,
        direction=Direction.EAST,
    )
    accepted, message, _, _ = engine.apply_command(state, command, now=100.0)
    assert not accepted
    assert "does not belong" in message
    assert state.mode == JunctionMode.AUTOMATIC


def test_failsafe_recovery_never_fabricates_actual_phase():
    engine = InterlockDomainEngine()
    state = make_state(
        mode=JunctionMode.DEGRADED,
        desired_phase=SignalPhase.NS_YELLOW,
        actual_phase=SignalPhase.NS_GREEN,
        controller_status=ControllerLinkStatus.ONLINE,
    )
    command = OperatorCommand(command_type=CommandType.RECOVER_FAILSAFE, operator_id="TEST")
    accepted, _, _, _ = engine.apply_command(state, command, now=200.0)
    assert not accepted
    assert state.actual_phase == SignalPhase.NS_GREEN
    assert state.mode == JunctionMode.DEGRADED


def test_failsafe_recovery_requires_confirmed_all_red_and_two_seconds():
    engine = InterlockDomainEngine()
    state = make_state(
        mode=JunctionMode.DEGRADED,
        desired_phase=SignalPhase.ALL_RED,
        actual_phase=SignalPhase.ALL_RED,
        actual_phase_started_at=200.0,
        min_all_red_until=202.0,
        controller_status=ControllerLinkStatus.ONLINE,
    )
    command = OperatorCommand(command_type=CommandType.RECOVER_FAILSAFE, operator_id="TEST")

    accepted, _, _, _ = engine.apply_command(state, command, now=201.9)
    assert not accepted
    assert state.mode == JunctionMode.DEGRADED

    accepted, _, _, _ = engine.apply_command(state, command, now=202.0)
    assert accepted
    assert state.mode == JunctionMode.AUTOMATIC
    assert state.actual_phase == SignalPhase.ALL_RED


def test_clear_event_must_match_active_vehicle_metadata():
    engine = InterlockDomainEngine()
    state = make_state()
    arrival = make_event(
        "arrive-1", TelemetryEventType.VEHICLE_ARRIVED, "TR-1", 1,
        VehicleType.TRUCK, Direction.NORTH
    )
    engine.ingest_telemetry(state, arrival, False, now=100.0)

    invalid_clear = make_event(
        "clear-2", TelemetryEventType.VEHICLE_CLEARED, "TR-1", 2,
        VehicleType.FORKLIFT, Direction.NORTH
    )
    accepted, message, _, _ = engine.ingest_telemetry(state, invalid_clear, False, now=101.0)
    assert not accepted
    assert "vehicle_type" in message
    assert state.get_queue_counts()["NORTH"] == 1
    assert state.vehicle_seq_watermarks["TR-1"] == 1


def test_timeout_latches_degraded_and_keeps_pending_for_late_ack():
    engine = InterlockDomainEngine()
    state = make_state(
        desired_phase=SignalPhase.NS_YELLOW,
        actual_phase=SignalPhase.NS_GREEN,
        pending_command_id="cmd-1",
        pending_target_phase=SignalPhase.NS_YELLOW,
        command_sent_at=100.0,
    )
    audits, changed = engine.tick(state, now=103.1)
    assert state.mode == JunctionMode.DEGRADED
    assert state.command_timed_out is True
    assert state.pending_command_id == "cmd-1"
    assert state.actual_phase == SignalPhase.NS_GREEN


def test_timeout_of_all_red_command_does_not_rewind_desired_to_yellow():
    engine = InterlockDomainEngine()
    state = make_state(
        desired_phase=SignalPhase.ALL_RED,
        actual_phase=SignalPhase.NS_YELLOW,
        actual_phase_started_at=100.0,
        pending_command_id="cmd-all-red",
        pending_target_phase=SignalPhase.ALL_RED,
        command_sent_at=100.0,
    )
    engine.tick(state, now=103.1)
    assert state.mode == JunctionMode.DEGRADED
    assert state.pending_command_id == "cmd-all-red"
    assert state.desired_phase == SignalPhase.ALL_RED
    assert state.actual_phase == SignalPhase.NS_YELLOW


def test_degraded_yellow_after_five_seconds_does_not_rewind_all_red_request():
    engine = InterlockDomainEngine()
    state = make_state(
        desired_phase=SignalPhase.ALL_RED,
        actual_phase=SignalPhase.NS_YELLOW,
        actual_phase_started_at=100.0,
    )
    audits, changed = engine.enter_degraded(
        state,
        now=106.0,
        reason="All-red command was rejected",
        link_status=ControllerLinkStatus.DIVERGED,
    )
    assert state.desired_phase == SignalPhase.ALL_RED
    audits, changed = engine.tick(state, now=106.2)
    assert state.desired_phase == SignalPhase.ALL_RED
    assert changed is False


def test_emergency_arrival_requires_direction_and_never_bypasses_clearance():
    engine = InterlockDomainEngine()
    state = make_state(
        desired_phase=SignalPhase.NS_GREEN,
        actual_phase=SignalPhase.NS_GREEN,
        actual_phase_started_at=100.0,
    )
    event = make_event(
        "em-east", TelemetryEventType.VEHICLE_ARRIVED, "EM1", 1,
        VehicleType.EMERGENCY, Direction.EAST
    )
    accepted, _, _, changed = engine.ingest_telemetry(state, event, False, now=101.0)
    assert accepted and changed
    assert state.desired_phase == SignalPhase.NS_YELLOW
    assert state.actual_phase == SignalPhase.NS_GREEN
