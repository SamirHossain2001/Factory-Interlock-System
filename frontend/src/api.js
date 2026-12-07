/**
 * REST API client for the Factory Floor Traffic & Bay Interlock backend.
 * Set VITE_API_BASE_URL in .env when the backend is not on localhost:8000.
 */
const configuredBaseUrl = import.meta.env.VITE_API_BASE_URL;
export const API_BASE = (
  configuredBaseUrl || "http://localhost:8000/api"
).replace(/\/+$/, "");

function formatDetail(detail) {
  if (typeof detail === "string") return detail;

  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        const location = Array.isArray(item.loc)
          ? item.loc.filter((part) => part !== "body").join(" → ")
          : "";
        const message = item.msg || JSON.stringify(item);
        return location ? `${location}: ${message}` : message;
      })
      .join("; ");
  }

  if (detail && typeof detail === "object") {
    return detail.message || JSON.stringify(detail);
  }

  return "Request failed";
}

async function request(path, options = {}) {
  let response;

  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...options,
      headers: {
        Accept: "application/json",
        ...(options.body ? { "Content-Type": "application/json" } : {}),
        ...(options.headers || {}),
      },
    });
  } catch (error) {
    const networkError = new Error(
      `Cannot reach the backend at ${API_BASE}. Check that FastAPI is running and that the browser can access it.`,
    );
    networkError.name = "NetworkError";
    networkError.cause = error;
    networkError.isNetworkError = true;
    throw networkError;
  }

  const responseText = await response.text();
  let data = null;
  if (responseText) {
    try {
      data = JSON.parse(responseText);
    } catch {
      data = responseText;
    }
  }

  if (!response.ok) {
    const detail =
      data && typeof data === "object" && "detail" in data
        ? formatDetail(data.detail)
        : typeof data === "string" && data.trim()
          ? data
          : response.statusText || "Request failed";
    const apiError = new Error(`${response.status}: ${detail}`);
    apiError.name = "ApiError";
    apiError.status = response.status;
    apiError.detail = detail;
    throw apiError;
  }

  return data;
}

export const api = {
  health: () => request("/health"),
  listJunctions: () => request("/junctions"),
  getJunction: (id) => request(`/junctions/${encodeURIComponent(id)}`),
  createJunction: (payload) =>
    request("/junctions", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  sendTelemetry: (payload) =>
    request("/telemetry/events", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  sendCommand: (junctionId, payload) =>
    request(`/junctions/${encodeURIComponent(junctionId)}/commands`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  sendControllerAck: (payload) =>
    request("/controller/ack", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  getHistory: (junctionId, filters = {}) => {
    const params = new URLSearchParams();
    if (filters.event_type) params.set("event_type", filters.event_type);
    if (filters.direction) params.set("direction", filters.direction);
    if (filters.mode) params.set("mode", filters.mode);
    params.set("limit", String(filters.limit || 100));
    return request(
      `/junctions/${encodeURIComponent(junctionId)}/history?${params.toString()}`,
    );
  },
};
