import React from "react";

const MODE_LABELS = {
  AUTOMATIC: "Automatic",
  MANUAL: "Manual",
  EMERGENCY: "Emergency",
  DEGRADED: "Degraded",
};

const EVENT_TYPES = [
  "JUNCTION_INITIALIZED",
  "JUNCTION_CREATED",
  "VEHICLE_ARRIVED",
  "VEHICLE_CLEARED",
  "VEHICLE_CLEARED_NOOP",
  "VEHICLE_ALREADY_ACTIVE",
  "SIGNAL_TRANSITION",
  "FAILSAFE_CLEARANCE",
  "EMERGENCY_PREEMPTION",
  "EMERGENCY_PRIORITY_UPDATED",
  "EMERGENCY_RESOLVED",
  "MANUAL_OVERRIDE_SET",
  "MANUAL_OVERRIDE_EXPIRED",
  "RETURN_TO_AUTOMATIC",
  "COMMAND_REJECTED",
  "CONTROLLER_COMMAND_PENDING",
  "CONTROLLER_COMMAND_DROPPED",
  "CONTROLLER_ACK",
  "CONTROLLER_NACK",
  "CONTROLLER_OFFLINE",
  "CONTROLLER_DELAYED_ACK_RECEIVED",
  "CONTROLLER_LATE_ACK_RECEIVED",
  "CONTROLLER_LINK_RESTORED",
  "CONTROLLER_SIM_DELAYED",
  "CONTROLLER_SIM_MANUAL_ACK",
  "ENTERED_DEGRADED",
  "FAILSAFE_RECOVERED",
  "DUPLICATE_EVENT_IGNORED",
  "OUT_OF_ORDER_IGNORED",
  "STALE_CONTROLLER_ACK_IGNORED",
  "CRASH_RECOVERY_SAFE_BOOT",
];

const DIRECTIONS = ["NORTH", "SOUTH", "EAST", "WEST", "NORTH_SOUTH", "EAST_WEST"];
const MODES = ["AUTOMATIC", "MANUAL", "EMERGENCY", "DEGRADED"];

function formatTimestamp(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "Invalid time" : date.toLocaleString();
}

export default function AuditLog({ logs, filters, onFilterChange }) {
  const safeLogs = Array.isArray(logs) ? logs : [];

  return (
    <section className="surface audit-panel">
      <div className="panel-heading audit-heading">
        <div>
          <p className="eyebrow">ACTIVITY RECORD</p>
          <h2 className="section-title">Audit history</h2>
          <p className="section-description">Recent events recorded for this junction.</p>
        </div>
        <span className="count-pill">{safeLogs.length} records</span>
      </div>

      <div className="audit-filters">
        <label className="form-field">
          <span className="field-label">Event type</span>
          <select className="control-input" value={filters.event_type} onChange={(event) => onFilterChange({ ...filters, event_type: event.target.value })}>
            <option value="">All event types</option>
            {EVENT_TYPES.map((eventType) => <option key={eventType} value={eventType}>{eventType.replaceAll("_", " ")}</option>)}
          </select>
        </label>
        <label className="form-field">
          <span className="field-label">Direction</span>
          <select className="control-input" value={filters.direction} onChange={(event) => onFilterChange({ ...filters, direction: event.target.value })}>
            <option value="">All directions</option>
            {DIRECTIONS.map((direction) => <option key={direction} value={direction}>{direction.replaceAll("_", " ")}</option>)}
          </select>
        </label>
        <label className="form-field">
          <span className="field-label">Mode</span>
          <select className="control-input" value={filters.mode} onChange={(event) => onFilterChange({ ...filters, mode: event.target.value })}>
            <option value="">All modes</option>
            {MODES.map((mode) => <option key={mode} value={mode}>{MODE_LABELS[mode]}</option>)}
          </select>
        </label>
        <button
          type="button"
          className="button button-quiet filter-reset"
          disabled={!filters.event_type && !filters.direction && !filters.mode}
          onClick={() => onFilterChange({ event_type: "", direction: "", mode: "" })}
        >
          Clear filters
        </button>
      </div>

      <div className="audit-table-wrap">
        <table className="audit-table">
          <thead>
            <tr>
              <th scope="col">Record</th>
              <th scope="col">Time</th>
              <th scope="col">Event</th>
              <th scope="col">Direction</th>
              <th scope="col">Mode</th>
              <th scope="col">Details</th>
            </tr>
          </thead>
          <tbody>
            {safeLogs.length === 0 ? (
              <tr><td colSpan={6} className="audit-empty">No records match these filters.</td></tr>
            ) : safeLogs.map((item) => (
              <tr key={item.id}>
                <td className="record-id">{item.id}</td>
                <td className="record-time">{formatTimestamp(item.timestamp)}</td>
                <td><span className="event-name">{(item.event_type || "UNKNOWN").replaceAll("_", " ")}</span></td>
                <td>{item.direction ? item.direction.replaceAll("_", " ") : "Not set"}</td>
                <td><span className="mode-pill" data-mode={item.mode}>{MODE_LABELS[item.mode] || item.mode || "Unknown"}</span></td>
                <td className="record-details">{item.details || "No details"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
