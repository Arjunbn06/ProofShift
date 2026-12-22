const API_BASE = import.meta.env.VITE_API_BASE_URL || "/api";

function runKey(id) {
  if (typeof id !== "string" || !/^R[0-9]+$/.test(id)) throw new Error("Invalid run ID");
  return id;
}

function sampleLimit(value) {
  if (!Number.isSafeInteger(value) || value < 1) throw new Error("Invalid limit");
  return value;
}

async function fetchJson(path, options = {}) {
  const res = await fetch(`${API_BASE}${path}`, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!res.ok) {
    const body = await res.text();
    throw new Error(`${res.status} ${res.statusText}: ${body}`);
  }
  return res.json();
}

export const api = {
  health: () => fetchJson("/health"),
  metricsSummary: () => fetchJson("/metrics/summary"),
  resourceSamples: (limit = 60) => fetchJson(`/metrics/resources?limit=${sampleLimit(limit)}`),
  listRuns: () => fetchJson("/runs"),
  getRun: (runId) => fetchJson(`/runs/${runKey(runId)}`),
  getRunResults: (runId) => fetchJson(`/runs/${runKey(runId)}/results`),
  getRunLogs: (runId) => fetchJson(`/runs/${runKey(runId)}/logs`),
  createRun: (payload) =>
    fetchJson("/runs", { method: "POST", body: JSON.stringify(payload) }),
  stageStubArtifacts: (runId) =>
    fetchJson(`/runs/${runKey(runId)}/stub-artifacts`, { method: "POST" }),
};
