import React, { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import IntersectionView from "./components/IntersectionView";
import ControlPanel from "./components/ControlPanel";
import AuditLog from "./components/AuditLog";

const POLL_INTERVAL_MS = 1500;

function getErrorMessage(error) {
  if (error?.isNetworkError) return error.message;
  return error?.message || "An unexpected error occurred.";
}

export default function App() {
  const [junctions, setJunctions] = useState([]);
  const [selectedId, setSelectedId] = useState("");
  const [logs, setLogs] = useState([]);
  const [filters, setFilters] = useState({
    event_type: "",
    direction: "",
    mode: "",
  });
  const [error, setError] = useState("");
  const [statusMsg, setStatusMsg] = useState("");
  const [loading, setLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  const [showNewForm, setShowNewForm] = useState(false);
  const [newId, setNewId] = useState("JUNC-B");
  const [newName, setNewName] = useState(
    "Junction B Packaging and Cold Storage",
  );

  const selectedIdRef = useRef(selectedId);
  const requestSequenceRef = useRef(0);
  selectedIdRef.current = selectedId;

  const fetchDashboardData = useCallback(
    async (preferredId) => {
      const requestSequence = ++requestSequenceRef.current;
      const requestedId = preferredId ?? selectedIdRef.current;

      try {
        const list = await api.listJunctions();
        if (requestSequence !== requestSequenceRef.current) return;

        const safeList = Array.isArray(list) ? list : [];
        setJunctions(safeList);

        const activeId = safeList.some(
          (item) => item.junction_id === requestedId,
        )
          ? requestedId
          : safeList[0]?.junction_id || "";

        if (activeId !== selectedIdRef.current) {
          selectedIdRef.current = activeId;
          setSelectedId(activeId);
        }

        const history = activeId ? await api.getHistory(activeId, filters) : [];
        if (requestSequence !== requestSequenceRef.current) return;

        setLogs(Array.isArray(history) ? history : []);
        setError((current) =>
          current.startsWith("Cannot reach the backend at ") ? "" : current,
        );
      } catch (requestError) {
        if (requestSequence === requestSequenceRef.current) {
          setError(getErrorMessage(requestError));
        }
      } finally {
        if (requestSequence === requestSequenceRef.current) setLoading(false);
      }
    },
    [filters],
  );

  useEffect(() => {
    let cancelled = false;
    let timerId;

    const poll = async () => {
      await fetchDashboardData();
      if (!cancelled) timerId = window.setTimeout(poll, POLL_INTERVAL_MS);
    };

    poll();

    return () => {
      cancelled = true;
      window.clearTimeout(timerId);
      requestSequenceRef.current += 1;
    };
  }, [fetchDashboardData, selectedId]);

  const handleJunctionChange = (event) => {
    const nextId = event.target.value;
    selectedIdRef.current = nextId;
    setSelectedId(nextId);
  };

  const handleCreateJunction = async (event) => {
    event.preventDefault();
    if (creating) return;

    const junctionId = newId.trim().toUpperCase();
    const junctionName = newName.trim();
    if (!junctionId || !junctionName) {
      setError("Junction ID and name are required.");
      return;
    }

    setCreating(true);
    setError("");
    setStatusMsg("");

    try {
      const created = await api.createJunction({
        junction_id: junctionId,
        name: junctionName,
        description: "Dynamically provisioned factory intersection",
      });

      selectedIdRef.current = created.junction_id;
      setSelectedId(created.junction_id);
      setShowNewForm(false);
      setStatusMsg(`Created ${created.junction_id}. It is now selected.`);
      await fetchDashboardData(created.junction_id);
    } catch (createError) {
      setError(getErrorMessage(createError));
    } finally {
      setCreating(false);
    }
  };

  const activeJunction = junctions.find(
    (item) => item.junction_id === selectedId,
  );

  return (
    <main className="app-shell">
      <header className="topbar">
        <div className="brand-block">
          <div className="brand-mark">
            <img
              src="../public/traffic-light.png"
              alt="Factory Logo"
              className="brand-mark-image"
            />
          </div>
          <div>
            <p className="eyebrow">FACTORY OPERATIONS</p>
            <h1 className="page-title">Traffic and Bay Interlock</h1>
            <p className="page-subtitle">
              Signal status, vehicle queues and controller health
            </p>
          </div>
        </div>

        <div className="header-actions">
          <label className="field-label" htmlFor="junction-select">
            Active junction
          </label>
          <select
            id="junction-select"
            className="control-input junction-select"
            value={selectedId}
            onChange={handleJunctionChange}
            disabled={junctions.length === 0}>
            {junctions.map((junction) => (
              <option key={junction.junction_id} value={junction.junction_id}>
                {junction.junction_id} · {junction.mode}
              </option>
            ))}
          </select>
          <button
            type="button"
            className="button button-primary"
            onClick={() => setShowNewForm((shown) => !shown)}>
            {showNewForm ? "Close form" : "Add junction"}
          </button>
        </div>
      </header>

      {showNewForm && (
        <form className="surface create-form" onSubmit={handleCreateJunction}>
          <div className="section-heading">
            <div>
              <p className="eyebrow">JUNCTION MANAGEMENT</p>
              <h2 className="section-title">Create a junction</h2>
            </div>
          </div>
          <div className="form-grid">
            <label className="form-field">
              <span className="field-label">Junction ID</span>
              <input
                className="control-input"
                placeholder="For example, JUNC-B"
                value={newId}
                onChange={(event) => setNewId(event.target.value)}
                required
                minLength={1}
                maxLength={64}
                pattern="[A-Za-z0-9_-]+"
                title="Use letters, numbers, underscores or hyphens."
              />
            </label>
            <label className="form-field form-field-wide">
              <span className="field-label">Junction name</span>
              <input
                className="control-input"
                placeholder="Enter a clear junction name"
                value={newName}
                onChange={(event) => setNewName(event.target.value)}
                required
                minLength={1}
                maxLength={120}
              />
            </label>
            <div className="form-actions">
              <button
                type="submit"
                className="button button-primary"
                disabled={creating}>
                {creating ? "Creating..." : "Create junction"}
              </button>
              <button
                type="button"
                className="button button-secondary"
                onClick={() => setShowNewForm(false)}
                disabled={creating}>
                Cancel
              </button>
            </div>
          </div>
        </form>
      )}

      {error && (
        <div className="notice notice-error" role="alert">
          <span>{error}</span>
          <button
            type="button"
            className="notice-action"
            onClick={() => setError("")}>
            Dismiss
          </button>
        </div>
      )}

      {statusMsg && !error && (
        <div className="notice notice-success" role="status">
          {statusMsg}
        </div>
      )}

      {loading && !activeJunction ? (
        <section className="surface empty-state">
          <span className="loading-dot" aria-hidden="true" />
          <p>Loading junction information...</p>
        </section>
      ) : activeJunction ? (
        <div className="dashboard-content">
          <div className="dashboard-grid">
            <IntersectionView junction={activeJunction} />
            <ControlPanel
              key={selectedId}
              junction={activeJunction}
              onRefresh={fetchDashboardData}
              onError={setError}
              onStatusMessage={setStatusMsg}
            />
          </div>
          <AuditLog logs={logs} filters={filters} onFilterChange={setFilters} />
        </div>
      ) : (
        <section className="surface empty-state">
          <h2 className="section-title">No junction available</h2>
          <p>
            {error
              ? "Check the backend connection and try again."
              : "Create a junction to begin monitoring traffic."}
          </p>
        </section>
      )}

      <footer className="app-footer">
        <span>Factory traffic monitoring</span>
        <span>Dashboard refreshes every {POLL_INTERVAL_MS / 1000} seconds</span>
      </footer>
    </main>
  );
}
