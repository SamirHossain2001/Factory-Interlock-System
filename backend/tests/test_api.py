from fastapi.testclient import TestClient

from main import create_app


def test_telemetry_validation_idempotency_and_junction_creation(tmp_path):
    app = create_app(str(tmp_path / "api.db"))
    with TestClient(app) as client:
        response = client.post(
            "/api/telemetry/events",
            json={
                "event_id": "evt-1",
                "junction_id": "JUNC-A",
                "event_type": "VEHICLE_ARRIVED",
                "direction": "NORTH",
                "vehicle_id": "TR-1",
                "vehicle_type": "TRUCK",
                "sequence_no": 1,
                "timestamp": "2026-12-07T00:00:00Z",
            },
        )
        assert response.status_code == 200
        assert response.json()["duplicate"] is False

        duplicate = client.post(
            "/api/telemetry/events",
            json={
                "event_id": "evt-1",
                "junction_id": "JUNC-A",
                "event_type": "VEHICLE_ARRIVED",
                "direction": "NORTH",
                "vehicle_id": "TR-1",
                "vehicle_type": "TRUCK",
                "sequence_no": 1,
                "timestamp": "2026-12-07T00:00:00Z",
            },
        )
        assert duplicate.status_code == 200
        assert duplicate.json()["duplicate"] is True

        naive_timestamp = client.post(
            "/api/telemetry/events",
            json={
                "event_id": "evt-2",
                "junction_id": "JUNC-A",
                "event_type": "VEHICLE_ARRIVED",
                "direction": "NORTH",
                "vehicle_id": "TR-2",
                "vehicle_type": "TRUCK",
                "sequence_no": 1,
                "timestamp": "2026-12-07T00:00:00",
            },
        )
        assert naive_timestamp.status_code == 422

        created = client.post(
            "/api/junctions",
            json={"junction_id": "JUNC-B", "name": "Junction B"},
        )
        assert created.status_code == 201
        conflict = client.post(
            "/api/junctions",
            json={"junction_id": "JUNC-B", "name": "Junction B"},
        )
        assert conflict.status_code == 409


def test_manual_axis_direction_conflict_rejected_by_api(tmp_path):
    app = create_app(str(tmp_path / "api2.db"))
    with TestClient(app) as client:
        response = client.post(
            "/api/junctions/JUNC-A/commands",
            json={
                "command_type": "MANUAL_GREEN_REQUEST",
                "axis": "NORTH_SOUTH",
                "direction": "EAST",
            },
        )
        assert response.status_code == 422


def test_stale_controller_ack_or_nack_does_not_change_simulator_state(tmp_path):
    from domain.models import SignalPhase
    from adapter.controller import SimBehavior
    import time

    app = create_app(str(tmp_path / "controller-api.db"))
    with TestClient(app) as client:
        coordinator = app.state.coordinator
        state = coordinator.junctions["JUNC-A"]
        state.actual_phase = SignalPhase.NS_GREEN
        state.desired_phase = SignalPhase.NS_YELLOW
        coordinator.controller.set_behavior("JUNC-A", SimBehavior.MANUAL_ACK)
        dispatch = coordinator.controller.dispatch_desired_phase(state, time.time())
        assert dispatch == "PENDING_MANUAL_ACK"
        pending_id = state.pending_command_id
        assert pending_id

        bad_ack = client.post(
            "/api/controller/ack",
            json={"junction_id": "JUNC-A", "status": "ACK", "command_id": "old-command"},
        )
        assert bad_ack.status_code == 409
        assert coordinator.controller.get_behavior("JUNC-A") == SimBehavior.MANUAL_ACK
        assert state.actual_phase == SignalPhase.NS_GREEN
        assert state.pending_command_id == pending_id

        bad_nack = client.post(
            "/api/controller/ack",
            json={"junction_id": "JUNC-A", "status": "NACK", "command_id": "old-command"},
        )
        assert bad_nack.status_code == 409
        assert coordinator.controller.get_behavior("JUNC-A") == SimBehavior.MANUAL_ACK
        assert state.pending_command_id == pending_id

        good_ack = client.post(
            "/api/controller/ack",
            json={"junction_id": "JUNC-A", "status": "ACK", "command_id": pending_id},
        )
        assert good_ack.status_code == 200
        assert state.actual_phase == SignalPhase.NS_YELLOW
        assert state.pending_command_id is None
        assert coordinator.controller.get_behavior("JUNC-A") == SimBehavior.AUTO_ACK
