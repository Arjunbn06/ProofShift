const API_BASE = import.meta.env.VITE_API_BASE_URL || "/api";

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
  resourceSamples: (limit = 60) => fetchJson(`/metrics/resources?limit=${limit}`),
  listRuns: () => fetchJson("/runs"),
  getRun: (runId) => fetchJson(`/runs/${encodeURIComponent(runId)}`),
  getRunResults: (runId) => fetchJson(`/runs/${encodeURIComponent(runId)}/results`),
  getRunLogs: (runId) => fetchJson(`/runs/${encodeURIComponent(runId)}/logs`),
  createRun: (payload) =>
    fetchJson("/runs", { method: "POST", body: JSON.stringify(payload) }),
  stageStubArtifacts: (runId) =>
    fetchJson(`/runs/${encodeURIComponent(runId)}/stub-artifacts`, { method: "POST" }),
};
