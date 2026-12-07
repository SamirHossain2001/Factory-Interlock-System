import asyncio

from adapter.controller import SimBehavior
from domain.models import (
    Direction,
    JunctionMode,
    SignalPhase,
    TelemetryEvent,
    TelemetryEventType,
    VehicleType,
)
from main import InterlockCoordinator


def test_emergency_runs_yellow_all_red_green_using_confirmed_ack_timestamps(tmp_path):
    async def scenario():
        coordinator = InterlockCoordinator(str(tmp_path / "integration.db"))
        await coordinator.startup()
        try:
            state = coordinator.junctions["JUNC-A"]
            state.mode = JunctionMode.AUTOMATIC
            state.desired_phase = SignalPhase.NS_GREEN
            state.confirm_actual_phase(SignalPhase.NS_GREEN, 100.0)
            coordinator.controller.set_behavior("JUNC-A", SimBehavior.MANUAL_ACK)

            emergency = TelemetryEvent(
                event_id="em-1",
                junction_id="JUNC-A",
                event_type=TelemetryEventType.VEHICLE_ARRIVED,
                vehicle_id="AMB-1",
                vehicle_type=VehicleType.EMERGENCY,
                sequence_no=1,
                timestamp="2026-12-07T00:00:01Z",
                direction=Direction.EAST,
            )
            accepted, _, audits, phase_changed = coordinator.engine.ingest_telemetry(
                state, emergency, is_duplicate=False, now=101.0
            )
            assert accepted and phase_changed
            assert state.mode == JunctionMode.EMERGENCY
            assert state.desired_phase == SignalPhase.NS_YELLOW

            await coordinator._dispatch_if_needed(state, phase_changed, 101.0, audits)
            assert state.actual_phase == SignalPhase.NS_GREEN
            assert state.pending_target_phase == SignalPhase.NS_YELLOW
            command_id = state.pending_command_id
            assert command_id

            # Wrong ACK cannot advance actual phase; exact ACK starts yellow dwell.
            assert coordinator.controller.acknowledge_pending(state, "wrong-id", 101.1) is False
            assert state.actual_phase == SignalPhase.NS_GREEN
            assert coordinator.controller.acknowledge_pending(state, command_id, 101.1) is True
            assert state.actual_phase == SignalPhase.NS_YELLOW
            assert state.actual_phase_started_at == 101.1

            coordinator.controller.set_behavior("JUNC-A", SimBehavior.AUTO_ACK)
            yellow_audits, changed = coordinator.engine.tick(state, 106.09)
            assert changed is False
            assert state.desired_phase == SignalPhase.NS_YELLOW

            yellow_audits, changed = coordinator.engine.tick(state, 106.1)
            assert changed is True
            assert state.desired_phase == SignalPhase.ALL_RED
            assert state.actual_phase == SignalPhase.NS_YELLOW
            await coordinator._dispatch_if_needed(state, changed, 106.1, yellow_audits)
            assert state.actual_phase == SignalPhase.ALL_RED
            assert state.min_all_red_until == 108.1

            red_audits, changed = coordinator.engine.tick(state, 108.09)
            assert changed is False
            assert state.actual_phase == SignalPhase.ALL_RED

            red_audits, changed = coordinator.engine.tick(state, 108.1)
            assert changed is True
            assert state.desired_phase == SignalPhase.EW_GREEN
            assert state.actual_phase == SignalPhase.ALL_RED
            await coordinator._dispatch_if_needed(state, changed, 108.1, red_audits)
            assert state.actual_phase == SignalPhase.EW_GREEN
            assert state.actual_phase_started_at == 108.1
        finally:
            await coordinator.shutdown()

    asyncio.run(scenario())
