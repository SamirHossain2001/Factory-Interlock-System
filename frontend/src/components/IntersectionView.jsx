import React from "react";

const MODE_LABELS = {
  AUTOMATIC: "Automatic",
  MANUAL: "Manual",
  EMERGENCY: "Emergency",
  DEGRADED: "Degraded",
};

function SignalLamp({ color, label }) {
  const safeColor = ["GREEN", "YELLOW", "RED"].includes(color) ? color : "UNKNOWN";
  return (
    <span className="signal-reading">
      <span className={`signal-lamp signal-${safeColor.toLowerCase()}`} aria-hidden="true" />
      <span>{label}</span>
      <strong>{safeColor === "UNKNOWN" ? "Unknown" : safeColor.toLowerCase()}</strong>
    </span>
  );
}

function ApproachCard({ direction, junction }) {
  const desired = junction.desired_signals?.[direction] || "UNKNOWN";
  const actual = junction.actual_signals?.[direction] || "UNKNOWN";
  const queueCount = Number(junction.queues?.[direction] || 0);
  const diverged = desired !== actual;

  return (
    <article className={`approach-card${diverged ? " approach-diverged" : ""}`}>
      <div className="approach-heading">
        <span className="direction-name">{direction}</span>
        <span className="queue-count">{queueCount} {queueCount === 1 ? "vehicle" : "vehicles"}</span>
      </div>
      <div className="signal-readings">
        <SignalLamp color={desired} label="Desired" />
        <SignalLamp color={actual} label="Actual" />
      </div>
      {diverged && <span className="approach-alert">Not synchronized</span>}
    </article>
  );
}

function getTimerLabel(actualPhase) {
  if (actualPhase?.endsWith("_YELLOW")) return "Yellow clearance";
  if (actualPhase === "ALL_RED") return "All red clearance";
  if (actualPhase?.endsWith("_GREEN")) return "Minimum green";
  return "";
}

function ScoreCard({ title, score }) {
  return (
    <article className="score-card">
      <h3>{title}</h3>
      <div className="score-main">
        <strong>{Number(score.score || 0).toFixed(1)}</strong>
        <span>Phase score</span>
      </div>
      <div className="score-details">
        <div><span>Queue</span><strong>{score.queue_size || 0}</strong></div>
        <div><span>Longest wait</span><strong>{Number(score.max_wait_sec || 0).toFixed(1)}s</strong></div>
      </div>
      {Number(score.starvation_bonus || 0) > 0 && (
        <p className="score-note">Starvation protection active</p>
      )}
    </article>
  );
}

export default function IntersectionView({ junction }) {
  const nsScore = junction.scores?.NORTH_SOUTH || {};
  const ewScore = junction.scores?.EAST_WEST || {};
  const timerLabel = getTimerLabel(junction.actual_phase);
  const phaseRemaining = Number(junction.phase_remaining_sec || 0);
  const manualRemaining = Number(junction.manual_remaining_sec || 0);
  const synchronized = junction.states_synchronized !== false;

  return (
    <section className="surface intersection-panel">
      <div className="panel-heading intersection-heading">
        <div className="intersection-title-block">
          <p className="eyebrow">LIVE INTERSECTION</p>
          <h2 className="section-title">{junction.name}</h2>
          <p className="section-description">Junction ID: <strong>{junction.junction_id}</strong></p>
        </div>
        <div className="status-stack">
          <span className="mode-pill" data-mode={junction.mode}>{MODE_LABELS[junction.mode] || junction.mode}</span>
          <span className="status-pill" data-status={junction.controller_status}>{junction.controller_status || "Unknown"} controller</span>
        </div>
      </div>

      {!synchronized && (
        <div className="notice notice-error compact-notice">
          <strong>Signal states differ.</strong>
          <span>Desired {junction.desired_phase}. Actual {junction.actual_phase}.</span>
        </div>
      )}
      {junction.degraded_reason && (
        <div className="notice notice-warm compact-notice">
          <strong>Fail safe active</strong>
          <span>{junction.degraded_reason}</span>
        </div>
      )}

      <div className="intersection-board" aria-label="Intersection signal overview">
        <div className="board-empty" />
        <ApproachCard direction="NORTH" junction={junction} />
        <div className="board-empty" />

        <ApproachCard direction="WEST" junction={junction} />
        <div className="intersection-center">
          <span className="center-label">Controller confirmed</span>
          <strong className="center-phase">{junction.actual_phase?.replaceAll("_", " ") || "Unknown"}</strong>
          <span className="center-desired">Desired: {junction.desired_phase?.replaceAll("_", " ") || "Unknown"}</span>
          {timerLabel && phaseRemaining > 0 && (
            <span className="timer-pill">{timerLabel} {phaseRemaining.toFixed(1)}s</span>
          )}
          {junction.mode === "MANUAL" && manualRemaining > 0 && (
            <span className="timer-pill timer-neutral">Manual time {manualRemaining.toFixed(1)}s</span>
          )}
          {junction.pending_command_id && <span className="pending-label">Awaiting acknowledgement</span>}
        </div>
        <ApproachCard direction="EAST" junction={junction} />

        <div className="board-empty" />
        <ApproachCard direction="SOUTH" junction={junction} />
        <div className="board-empty" />
      </div>

      <div className="score-grid">
        <ScoreCard title="North and South" score={nsScore} />
        <ScoreCard title="East and West" score={ewScore} />
      </div>
    </section>
  );
}
