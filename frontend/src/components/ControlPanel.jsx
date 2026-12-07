import React, { useRef, useState } from "react";
import { api } from "../api";

function makeEventId() {
  return `evt-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

function makeVehicleId(prefix) {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
}

function VehicleRow({ vehicle, busy, onClear }) {
  return (
    <div className="vehicle-row">
      <div className="vehicle-identity">
        <span className="vehicle-type-dot" data-type={vehicle.vehicle_type} aria-hidden="true" />
        <div className="vehicle-copy">
          <strong title={vehicle.vehicle_id}>{vehicle.vehicle_id}</strong>
          <span>{vehicle.vehicle_type.replaceAll("_", " ")}</span>
        </div>
      </div>
      <div className="vehicle-summary">
        <div className="vehicle-meta">
          <span className="meta-label">Direction</span>
          <strong>{vehicle.direction}</strong>
        </div>
        <div className="vehicle-meta">
          <span className="meta-label">Waiting</span>
          <strong>{Number(vehicle.wait_sec || 0).toFixed(1)}s</strong>
        </div>
      </div>
      <button
        type="button"
        className="button button-small button-secondary vehicle-clear"
        disabled={busy}
        onClick={() => onClear(vehicle)}
      >
        Clear
      </button>
    </div>
  );
}

export default function ControlPanel({ junction, onRefresh, onError, onStatusMessage }) {
  const [direction, setDirection] = useState("NORTH");
  const [vehicleType, setVehicleType] = useState("FORKLIFT");
  const [busy, setBusy] = useState(false);
  const actionLockRef = useRef(false);

  const runAction = async (action) => {
    if (actionLockRef.current) return;
    actionLockRef.current = true;
    setBusy(true);
    onError("");

    try {
      await action();
    } catch (error) {
      onError(error?.message || "The requested operation failed.");
    } finally {
      actionLockRef.current = false;
      setBusy(false);
    }
  };

  const handleArrive = (overrideDirection = direction, overrideType = vehicleType) =>
    runAction(async () => {
      const vehicleId = makeVehicleId(overrideType.slice(0, 3));
      await api.sendTelemetry({
        event_id: makeEventId(),
        junction_id: junction.junction_id,
        event_type: "VEHICLE_ARRIVED",
        direction: overrideDirection,
        vehicle_id: vehicleId,
        vehicle_type: overrideType,
        sequence_no: 1,
        timestamp: new Date().toISOString(),
      });
      onStatusMessage(`${overrideType.replaceAll("_", " ")} ${vehicleId} added to ${overrideDirection}.`);
      await onRefresh();
    });

  const handleClearVehicle = (vehicle) =>
    runAction(async () => {
      await api.sendTelemetry({
        event_id: makeEventId(),
        junction_id: junction.junction_id,
        event_type: "VEHICLE_CLEARED",
        direction: vehicle.direction,
        vehicle_id: vehicle.vehicle_id,
        vehicle_type: vehicle.vehicle_type,
        sequence_no: vehicle.sequence_no + 1,
        timestamp: new Date().toISOString(),
      });
      onStatusMessage(`${vehicle.vehicle_id} cleared from ${vehicle.direction}.`);
      await onRefresh();
    });

  const handleCommand = (payload, label) =>
    runAction(async () => {
      const result = await api.sendCommand(junction.junction_id, payload);
      onStatusMessage(result.message || label);
      await onRefresh();
    });

  const handleControllerSim = (status, delayMs = 0) =>
    runAction(async () => {
      const payload = { junction_id: junction.junction_id, status, delay_ms: delayMs };
      if ((status === "ACK" || status === "NACK") && junction.pending_command_id) {
        payload.command_id = junction.pending_command_id;
      }
      await api.sendControllerAck(payload);
      onStatusMessage(`Controller simulation updated: ${status.replaceAll("_", " ")}.`);
      await onRefresh();
    });

  const handleConcurrentStressTest = () =>
    runAction(async () => {
      const truckId = makeVehicleId("TRK");
      const forkId = makeVehicleId("FRK");
      const emergencyId = makeVehicleId("EMG");
      const timestamp = new Date().toISOString();
      const truckArrival = {
        event_id: makeEventId(),
        junction_id: junction.junction_id,
        event_type: "VEHICLE_ARRIVED",
        direction: "NORTH",
        vehicle_id: truckId,
        vehicle_type: "TRUCK",
        sequence_no: 1,
        timestamp,
      };

      const requests = [
        api.sendTelemetry(truckArrival),
        api.sendTelemetry({ ...truckArrival }),
        api.sendTelemetry({
          event_id: makeEventId(),
          junction_id: junction.junction_id,
          event_type: "VEHICLE_ARRIVED",
          direction: "SOUTH",
          vehicle_id: forkId,
          vehicle_type: "FORKLIFT",
          sequence_no: 1,
          timestamp,
        }),
        api.sendCommand(junction.junction_id, {
          command_type: "MANUAL_GREEN_REQUEST",
          direction: "NORTH",
          operator_id: "STRESS-OP",
          duration_sec: 30,
        }),
        api.sendTelemetry({
          event_id: makeEventId(),
          junction_id: junction.junction_id,
          event_type: "VEHICLE_ARRIVED",
          direction: "EAST",
          vehicle_id: emergencyId,
          vehicle_type: "EMERGENCY",
          sequence_no: 1,
          timestamp,
        }),
      ];

      const results = await Promise.allSettled(requests);
      const accepted = results.filter((item) => item.status === "fulfilled").length;
      const rejected = results.length - accepted;
      onStatusMessage(
        `Stress test complete. ${accepted} requests succeeded and ${rejected} failed. Review the queue and audit log, then clear the generated vehicles.`,
      );
      await onRefresh();
    });

  const activeVehicles = Array.isArray(junction.active_vehicles) ? junction.active_vehicles : [];
  const phaseRemaining = Number(junction.phase_remaining_sec || 0);
  const isYellow = junction.actual_phase?.endsWith("_YELLOW");
  const isAllRedDwell = junction.actual_phase === "ALL_RED" && phaseRemaining > 0;
  const transitionInProgress = Boolean(junction.pending_command_id) ||
    junction.states_synchronized === false || isYellow || isAllRedDwell;

  const manualRequestDisabled = busy || transitionInProgress ||
    junction.mode === "EMERGENCY" || junction.mode === "DEGRADED";

  const canRecoverFailsafe = junction.mode === "DEGRADED" &&
    junction.desired_phase === "ALL_RED" &&
    junction.actual_phase === "ALL_RED" &&
    !junction.pending_command_id &&
    junction.controller_status === "ONLINE" &&
    phaseRemaining <= 0;

  return (
    <section className="surface control-panel">
      <div className="panel-heading panel-heading-wrap">
        <div>
          <p className="eyebrow">OPERATOR CONSOLE</p>
          <h2 className="section-title">Controls and simulation</h2>
        </div>
        <button
          type="button"
          className="button button-secondary stress-button"
          disabled={busy}
          onClick={handleConcurrentStressTest}
          title="Sends five concurrent requests to test event ordering and arbitration."
        >
          Run stress test
        </button>
      </div>

      <section className="control-section">
        <div className="section-heading compact-heading">
          <div>
            <h3 className="subsection-title">Vehicle telemetry</h3>
            <p className="section-description">Add vehicles to the active junction.</p>
          </div>
          <span className="count-pill">{activeVehicles.length} active</span>
        </div>

        <div className="entry-controls">
          <label className="form-field">
            <span className="field-label">Direction</span>
            <select className="control-input" value={direction} onChange={(event) => setDirection(event.target.value)} disabled={busy}>
              <option value="NORTH">North</option>
              <option value="SOUTH">South</option>
              <option value="EAST">East</option>
              <option value="WEST">West</option>
            </select>
          </label>
          <label className="form-field">
            <span className="field-label">Vehicle type</span>
            <select className="control-input" value={vehicleType} onChange={(event) => setVehicleType(event.target.value)} disabled={busy}>
              <option value="EMERGENCY">Emergency</option>
              <option value="TRUCK">Truck</option>
              <option value="FORKLIFT">Forklift</option>
              <option value="EMPLOYEE_VEHICLE">Employee vehicle</option>
            </select>
          </label>
          <div className="entry-actions">
            <button type="button" className="button button-primary" disabled={busy} onClick={() => handleArrive()}>
              Add vehicle
            </button>
            <button type="button" className="button button-danger" disabled={busy} onClick={() => handleArrive(direction, "EMERGENCY")}>
              Send emergency
            </button>
          </div>
        </div>

        <div className="vehicle-list-wrap">
          <div className="vehicle-list-header">
            <span>Active vehicles</span>
            <span>{activeVehicles.length} total</span>
          </div>
          {activeVehicles.length === 0 ? (
            <div className="vehicle-empty">No vehicles are waiting at this junction.</div>
          ) : (
            <div className="vehicle-list" aria-label="Active vehicle queue">
              {activeVehicles.map((vehicle) => (
                <VehicleRow key={vehicle.vehicle_id} vehicle={vehicle} busy={busy} onClear={handleClearVehicle} />
              ))}
            </div>
          )}
        </div>
      </section>

      <section className="control-section">
        <div className="section-heading compact-heading">
          <div>
            <h3 className="subsection-title">Manual signal control</h3>
            <p className="section-description">Requests are subject to safety clearance.</p>
          </div>
        </div>
        <div className="button-grid">
          <button
            type="button"
            className="button button-secondary"
            disabled={manualRequestDisabled}
            onClick={() => handleCommand({ command_type: "MANUAL_GREEN_REQUEST", axis: "NORTH_SOUTH", duration_sec: 45 }, "North and South manual green requested.")}
          >
            Request North and South green
          </button>
          <button
            type="button"
            className="button button-secondary"
            disabled={manualRequestDisabled}
            onClick={() => handleCommand({ command_type: "MANUAL_GREEN_REQUEST", axis: "EAST_WEST", duration_sec: 45 }, "East and West manual green requested.")}
          >
            Request East and West green
          </button>
          <button
            type="button"
            className="button button-quiet"
            disabled={busy || junction.mode !== "MANUAL"}
            onClick={() => handleCommand({ command_type: "RETURN_TO_AUTOMATIC" }, "Returned to automatic mode.")}
          >
            Return to automatic
          </button>
          {junction.mode === "DEGRADED" && (
            <button
              type="button"
              className="button button-success"
              disabled={busy || !canRecoverFailsafe}
              onClick={() => handleCommand({ command_type: "RECOVER_FAILSAFE" }, "Recovery command sent.")}
              title={canRecoverFailsafe ? "Recover the degraded junction." : "Recovery requires an online controller, no pending command, both phases at all red, and completed clearance."}
            >
              Recover fail safe
            </button>
          )}
        </div>
        {transitionInProgress && (
          <p className="inline-note note-warm">Manual green requests are paused while a signal transition or controller command is active.</p>
        )}
        {junction.mode === "DEGRADED" && !canRecoverFailsafe && (
          <p className="inline-note note-danger">Recovery is available after the controller is online and the all red state is confirmed.</p>
        )}
      </section>

      <section className="control-section controller-section">
        <div className="section-heading compact-heading">
          <div>
            <h3 className="subsection-title">Controller simulation</h3>
            <p className="section-description">Test acknowledgement and communication failures.</p>
          </div>
          <span className="status-pill" data-status={junction.controller_status}>
            {junction.controller_status || "Unknown"}
          </span>
        </div>

        {junction.pending_command_id && (
          <div className="pending-command">
            <span>Pending command</span>
            <strong>{junction.pending_target_phase || "Target phase pending"}</strong>
            <code>{junction.pending_command_id}</code>
          </div>
        )}

        <div className="button-grid controller-buttons">
          <button
            type="button"
            className="button button-success"
            disabled={busy || (!junction.pending_command_id && junction.controller_status === "ONLINE")}
            onClick={() => handleControllerSim("ACK")}
          >
            {junction.pending_command_id
              ? "Acknowledge pending command"
              : junction.controller_status === "ONLINE"
                ? "Controller online"
                : "Restore controller link"}
          </button>
          <button type="button" className="button button-secondary" disabled={busy} onClick={() => handleControllerSim("MANUAL_ACK")}>
            Hold for manual acknowledgement
          </button>
          <button type="button" className="button button-danger" disabled={busy || !junction.pending_command_id} onClick={() => handleControllerSim("NACK")}>
            Reject command
          </button>
          <button type="button" className="button button-danger" disabled={busy} onClick={() => handleControllerSim("OFFLINE")}>
            Set controller offline
          </button>
          <button type="button" className="button button-warm" disabled={busy} onClick={() => handleControllerSim("DELAYED_ACK", 4000)}>
            Delay acknowledgement
          </button>
        </div>
        <p className="inline-note">Manual hold waits for an operator acknowledgement. Delayed acknowledgement uses a four second delay.</p>
      </section>
    </section>
  );
}
