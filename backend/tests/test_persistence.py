from domain.models import JunctionMode, JunctionState, SignalPhase
from persistence.database import PersistenceStore


def test_commit_is_atomic_and_event_id_is_idempotent(tmp_path):
    store = PersistenceStore(str(tmp_path / "interlock.db"))
    state = JunctionState(junction_id="J1", name="Junction 1")
    assert store.commit_transition(state, [], processed_event_id="event-1") is True

    changed = JunctionState(
        junction_id="J1",
        name="Junction 1",
        desired_phase=SignalPhase.NS_GREEN,
    )
    assert store.commit_transition(changed, [], processed_event_id="event-1") is False

    loaded = store.load_all_junctions_with_crash_recovery()["J1"]
    # Duplicate insert did not overwrite the original saved state.
    assert loaded.desired_phase == SignalPhase.ALL_RED
    assert loaded.mode == JunctionMode.DEGRADED


def test_restart_does_not_fabricate_actual_all_red(tmp_path):
    store = PersistenceStore(str(tmp_path / "restart.db"))
    state = JunctionState(
        junction_id="J2",
        name="Junction 2",
        desired_phase=SignalPhase.NS_YELLOW,
        actual_phase=SignalPhase.NS_GREEN,
        actual_phase_started_at=50.0,
    )
    store.commit_transition(state, [])

    recovered = store.load_all_junctions_with_crash_recovery()["J2"]
    assert recovered.mode == JunctionMode.DEGRADED
    assert recovered.actual_phase == SignalPhase.NS_GREEN
    assert recovered.desired_phase == SignalPhase.NS_YELLOW
    assert recovered.pending_command_id is None
    assert recovered.controller_status.value == "ONLINE"
