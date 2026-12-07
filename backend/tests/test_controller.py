from domain.models import ControllerLinkStatus, JunctionState, SignalPhase
from adapter.controller import ControllerAdapter, SimBehavior


def test_ack_requires_exact_pending_command_id_and_uses_pending_target():
    adapter = ControllerAdapter()
    state = JunctionState(
        junction_id="J1",
        name="J1",
        desired_phase=SignalPhase.NS_YELLOW,
        actual_phase=SignalPhase.NS_GREEN,
    )
    adapter.set_behavior("J1", SimBehavior.MANUAL_ACK)
    assert adapter.dispatch_desired_phase(state, 100.0) == "PENDING_MANUAL_ACK"
    command_id = state.pending_command_id
    assert command_id

    # Neither missing nor stale command IDs can mutate actual phase.
    assert adapter.acknowledge_pending(state, None, 101.0) is False
    assert adapter.acknowledge_pending(state, "stale-id", 101.0) is False
    assert state.actual_phase == SignalPhase.NS_GREEN

    assert adapter.acknowledge_pending(state, command_id, 102.0) is True
    assert state.actual_phase == SignalPhase.NS_YELLOW
    assert state.actual_phase_started_at == 102.0
    assert state.pending_command_id is None
    assert state.controller_status == ControllerLinkStatus.ONLINE


def test_nack_does_not_change_actual_phase():
    adapter = ControllerAdapter()
    state = JunctionState(
        junction_id="J2",
        name="J2",
        desired_phase=SignalPhase.EW_GREEN,
        actual_phase=SignalPhase.ALL_RED,
    )
    adapter.set_behavior("J2", SimBehavior.NACK)
    assert adapter.dispatch_desired_phase(state, 10.0) == "NACK_IMMEDIATE"
    assert state.actual_phase == SignalPhase.ALL_RED
    assert state.pending_command_id is None
    assert state.controller_status == ControllerLinkStatus.DIVERGED
