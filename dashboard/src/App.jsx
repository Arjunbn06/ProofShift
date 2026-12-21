import React, { useCallback, useEffect, useState } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { api } from "./api.js";

const STATUS_BADGE = {
  queued: "bg-slate-700 text-slate-200",
  running: "bg-blue-900 text-blue-200",
  testing: "bg-indigo-900 text-indigo-200",
  verified: "bg-emerald-900 text-emerald-200",
  rejected: "bg-amber-900 text-amber-200",
  error: "bg-rose-900 text-rose-200",
};

function Badge({ status }) {
  const cls = STATUS_BADGE[status] || "bg-slate-700 text-slate-200";
  return (
    <span className={`inline-block rounded px-2 py-0.5 text-xs font-semibold uppercase ${cls}`}>
      {status || "unknown"}
    </span>
  );
}

function MetricCard({ label, value, hint }) {
  return (
    <div className="rounded-lg border border-slate-800 bg-slate-900 p-4">
      <div className="text-xs uppercase tracking-wide text-slate-400">{label}</div>
      <div className="mt-1 text-2xl font-bold text-slate-100">{value}</div>
      {hint && <div className="mt-1 text-xs text-slate-500">{hint}</div>}
    </div>
  );
}

function formatDuration(sec) {
  if (sec === null || sec === undefined) return "—";
  if (sec < 60) return `${Number(sec).toFixed(2)}s`;
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return `${m}m ${s}s`;
}

function GateBadge({ passed }) {
  if (passed === true) {
    return <span className="text-emerald-400 font-semibold">PASS</span>;
  }
  if (passed === false) {
    return <span className="text-rose-400 font-semibold">FAIL</span>;
  }
  return <span className="text-slate-500">N/A</span>;
}

export default function App() {
  const [health, setHealth] = useState(null);
  const [summary, setSummary] = useState(null);
  const [runs, setRuns] = useState([]);
  const [resources, setResources] = useState([]);
  const [selectedRunId, setSelectedRunId] = useState(null);
  const [runResults, setRunResults] = useState(null);
  const [runLogs, setRunLogs] = useState(null);
  const [error, setError] = useState(null);
  const [activeTab, setActiveTab] = useState("overview");
  const [demoBusy, setDemoBusy] = useState(false);

  const refresh = useCallback(async () => {
    try {
      const [h, s, r, res] = await Promise.all([
        api.health(),
        api.metricsSummary(),
        api.listRuns(),
        api.resourceSamples(60),
      ]);
      setHealth(h);
      setSummary(s);
      setRuns(r);
      setResources(
        res.map((item) => ({
          ...item,
          timeLabel: item.timestamp ? new Date(item.timestamp).toLocaleTimeString() : "",
        }))
      );
      setError(null);
    } catch (err) {
      setError(err.message);
    }
  }, []);

  const refreshSelectedRun = useCallback(async (runId) => {
    if (!runId) return;
    try {
      const logs = await api.getRunLogs(runId);
      setRunLogs(logs);
    } catch {
      setRunLogs(null);
    }
    try {
      const results = await api.getRunResults(runId);
      setRunResults(results);
    } catch {
      setRunResults(null);
    }
  }, []);

  useEffect(() => {
    refresh();
    const id = setInterval(refresh, 3000);
    return () => clearInterval(id);
  }, [refresh]);

  useEffect(() => {
    if (!selectedRunId && runs.length > 0) {
      setSelectedRunId(runs[0].run_id);
    }
  }, [runs, selectedRunId]);

  useEffect(() => {
    if (selectedRunId) {
      refreshSelectedRun(selectedRunId);
    }
  }, [selectedRunId, refreshSelectedRun]);

  // Keep selected run's results.json and logs refreshed live as status/timestamps change.
  const selectedRunStatus = runs.find((r) => r.run_id === selectedRunId)?.status || null;
  const selectedRunUpdatedAt = runs.find((r) => r.run_id === selectedRunId)?.updated_at || null;
  useEffect(() => {
    if (selectedRunId && selectedRunStatus) {
      refreshSelectedRun(selectedRunId);
    }
  }, [selectedRunId, selectedRunStatus, selectedRunUpdatedAt, refreshSelectedRun]);

  async function triggerDevStubDemo() {
    setDemoBusy(true);
    try {
      const seed = Math.floor(Date.now() / 1000) % 100000;
      const created = await api.createRun({
        case_id: "DEV-PRICING",
        base_sha: "dead001",
        seed,
      });
      await api.stageStubArtifacts(created.run_id);
      setSelectedRunId(created.run_id);
      setActiveTab("details");
      await refresh();
    } catch (err) {
      setError(err.message);
    } finally {
      setDemoBusy(false);
    }
  }

  const timingData = runs
    .filter((r) => r.duration_seconds !== null && r.duration_seconds !== undefined)
    .slice(0, 15)
    .reverse()
    .map((r) => ({
      run_id: r.run_id,
      duration_seconds: Number(r.duration_seconds.toFixed(2)),
    }));

  const selectedRun = runs.find((r) => r.run_id === selectedRunId) || null;
  const candA = runResults?.candidates?.A || null;
  const candB = runResults?.candidates?.B || null;
  const reproSource = candA || candB || null;
  const judge = runResults?.judge_decision || null;
  const gateKeys = [
    ["original_reproducer_failed_as_expected", "Original reproducer failed as expected"],
    ["patched_reproducer_passed", "Patched reproducer passed"],
    ["zero_regressions", "Zero new regressions"],
    ["hidden_behavior_passed", "Hidden expected behavior passed"],
    ["authorized_files_only", "Authorized source files only"],
    ["within_execution_limits", "Within execution limits"],
    ["sonar_quality_gate_passed", "SonarQube quality gate OK"],
    ["zero_new_high_severity_issues", "Zero new high-severity issues"],
  ];

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <header className="border-b border-slate-800 bg-slate-900/70 px-6 py-4">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-4">
          <div>
            <h1 className="text-xl font-bold tracking-tight">ProofShift Platform Dashboard</h1>
            <p className="text-xs text-slate-400">
              Live verification, sandbox execution, SonarQube, and draft PR status
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-3 text-xs">
            {health && (
              <>
                <span className="rounded border border-slate-700 px-2 py-1">
                  Docker: {health.docker_available ? "UP" : "DOWN"}
                </span>
                <span
                  className={`rounded border px-2 py-1 ${
                    !health.sonar_enabled
                      ? "border-slate-700 text-slate-300"
                      : health.sonar_status === "UP"
                      ? "border-emerald-700 text-emerald-300"
                      : "border-rose-700 text-rose-300"
                  }`}
                >
                  SonarQube: {health.sonar_enabled ? health.sonar_status : "DISABLED (UNVERIFIED)"}
                </span>
                <span className="rounded border border-slate-700 px-2 py-1">
                  GitHub PRs: {health.github_publish_enabled ? "LIVE" : "DRY-RUN"}
                </span>
              </>
            )}
            <button
              onClick={triggerDevStubDemo}
              disabled={demoBusy}
              className="rounded bg-indigo-600 px-3 py-1.5 font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
            >
              {demoBusy ? "Starting..." : "Run Dev Stub Demo"}
            </button>
          </div>
        </div>
        <nav className="mx-auto mt-4 flex max-w-7xl gap-2 text-sm">
          {[
            ["overview", "Overview & History"],
            ["details", "Run Details"],
            ["resources", "Resource Monitoring"],
          ].map(([key, label]) => (
            <button
              key={key}
              onClick={() => setActiveTab(key)}
              className={`rounded-t px-3 py-1.5 font-medium ${
                activeTab === key
                  ? "bg-slate-800 text-white"
                  : "text-slate-400 hover:text-slate-200"
              }`}
            >
              {label}
            </button>
          ))}
        </nav>
      </header>

      <main className="mx-auto max-w-7xl space-y-6 px-6 py-6">
        {error && (
          <div className="rounded border border-rose-700 bg-rose-950/60 p-3 text-sm text-rose-200">
            Backend error: {error}
          </div>
        )}

        {activeTab === "overview" && (
          <>
            <section className="grid grid-cols-2 gap-4 md:grid-cols-3 lg:grid-cols-6">
              <MetricCard label="Total Runs" value={summary?.total_runs ?? 0} />
              <MetricCard label="Verified Fixes" value={summary?.verified_fixes ?? 0} />
              <MetricCard label="Rejected" value={summary?.rejected_candidates ?? 0} />
              <MetricCard label="Active Jobs" value={summary?.active_jobs ?? 0} />
              <MetricCard
                label="Success Rate"
                value={
                  summary?.repair_success_rate !== null && summary?.repair_success_rate !== undefined
                    ? `${summary.repair_success_rate}%`
                    : "N/A"
                }
              />
              <MetricCard
                label="Autonomous Time"
                value={formatDuration(summary?.autonomous_execution_duration_seconds)}
                hint={`Cost: ₹${summary?.actual_additional_cost_inr ?? 0}`}
              />
            </section>

            <section className="rounded-lg border border-slate-800 bg-slate-900">
              <div className="border-b border-slate-800 px-4 py-3 text-sm font-semibold">
                Run History ({runs.length})
              </div>
              <div className="overflow-x-auto">
                <table className="w-full text-left text-sm">
                  <thead className="border-b border-slate-800 text-xs uppercase text-slate-400">
                    <tr>
                      <th className="px-4 py-2">Run ID</th>
                      <th className="px-4 py-2">Case ID</th>
                      <th className="px-4 py-2">Status</th>
                      <th className="px-4 py-2">Attempt</th>
                      <th className="px-4 py-2">Candidate</th>
                      <th className="px-4 py-2">Duration</th>
                      <th className="px-4 py-2">Winner</th>
                      <th className="px-4 py-2">PR</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800">
                    {runs.length === 0 ? (
                      <tr>
                        <td colSpan={8} className="px-4 py-6 text-center text-slate-500">
                          No runs recorded yet. Submit a job via <code>POST /runs</code> or click &ldquo;Run Dev Stub Demo&rdquo;.
                        </td>
                      </tr>
                    ) : (
                      runs.map((r) => (
                        <tr
                          key={r.run_id}
                          onClick={() => {
                            setSelectedRunId(r.run_id);
                            setActiveTab("details");
                          }}
                          className={`cursor-pointer hover:bg-slate-800/60 ${
                            r.run_id === selectedRunId ? "bg-slate-800/40" : ""
                          }`}
                        >
                          <td className="px-4 py-2 font-mono font-semibold text-indigo-300">{r.run_id}</td>
                          <td className="px-4 py-2">{r.case_id}</td>
                          <td className="px-4 py-2"><Badge status={r.status} /></td>
                          <td className="px-4 py-2">{r.attempt}</td>
                          <td className="px-4 py-2">{r.candidate || "—"}</td>
                          <td className="px-4 py-2">{formatDuration(r.duration_seconds)}</td>
                          <td className="px-4 py-2 font-semibold">{r.winning_candidate || "—"}</td>
                          <td className="px-4 py-2">
                            {r.pr_url ? (
                              <a
                                href={r.pr_url}
                                target="_blank"
                                rel="noreferrer"
                                onClick={(e) => e.stopPropagation()}
                                className="text-sky-400 underline"
                              >
                                #{r.pr_number}
                              </a>
                            ) : r.pr_status ? (
                              <span className="text-xs text-slate-400 uppercase">{r.pr_status}</span>
                            ) : (
                              "—"
                            )}
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </section>
          </>
        )}

        {activeTab === "details" && (
          <section className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-800 bg-slate-900 p-4">
              <div className="flex items-center gap-3">
                <label className="text-xs uppercase text-slate-400">Select Run</label>
                <select
                  value={selectedRunId || ""}
                  onChange={(e) => setSelectedRunId(e.target.value)}
                  className="rounded border border-slate-700 bg-slate-950 px-2 py-1 text-sm"
                >
                  {runs.map((r) => (
                    <option key={r.run_id} value={r.run_id}>
                      {r.run_id} ({r.case_id}) — {r.status}
                    </option>
                  ))}
                </select>
                {selectedRun && <Badge status={selectedRun.status} />}
              </div>
              {selectedRun && (
                <div className="text-xs text-slate-400">
                  Base SHA: <code>{selectedRun.base_sha}</code> &middot; Seed: <code>{selectedRun.seed}</code>
                </div>
              )}
            </div>

            {!selectedRun ? (
              <div className="rounded-lg border border-slate-800 bg-slate-900 p-6 text-center text-slate-500">
                No run selected.
              </div>
            ) : (
              <>
                <div className="grid gap-4 md:grid-cols-2">
                  <div className="rounded-lg border border-slate-800 bg-slate-900 p-4">
                    <h2 className="text-sm font-semibold text-slate-200">Judge Decision</h2>
                    <p className="mt-2 text-sm text-slate-300">
                      Winner:{" "}
                      <span className="font-bold text-emerald-300">
                        {judge?.selected_candidate || "Abstained (none)"}
                      </span>
                    </p>
                    <p className="mt-1 text-xs text-slate-400">
                      {judge?.reason || selectedRun.reason || "Awaiting verification completion."}
                    </p>
                    {judge?.decided_by && (
                      <p className="mt-1 text-xs text-slate-500">Decided by: {judge.decided_by}</p>
                    )}
                  </div>
                  <div className="rounded-lg border border-slate-800 bg-slate-900 p-4">
                    <h2 className="text-sm font-semibold text-slate-200">Reproducer Summary</h2>
                    {reproSource ? (
                      <div className="mt-2 space-y-1 text-xs text-slate-300">
                        <div>
                          Original (before patch):{" "}
                          <strong>{reproSource.original_test_outcome?.status}</strong>{" "}
                          ({reproSource.original_test_outcome?.failure_kind || "none"})
                        </div>
                        <div>
                          Expected failure:{" "}
                          <code>{reproSource.expected_failure_reason || "any"}</code>
                        </div>
                        <div>
                          Failure summary:{" "}
                          {reproSource.original_test_outcome?.failure_summary || "—"}
                        </div>
                        <div>
                          Tests collected: {reproSource.original_test_outcome?.collected ?? "—"} &middot;{" "}
                          Duration: {formatDuration(reproSource.original_test_outcome?.duration_seconds)}
                        </div>
                      </div>
                    ) : selectedRun && ["queued", "running", "testing"].includes(selectedRun.status) ? (
                      <p className="mt-2 text-xs text-indigo-300">
                        Verification in progress (status: {selectedRun.status})…
                      </p>
                    ) : (
                      <p className="mt-2 text-xs text-slate-500">Results not yet generated.</p>
                    )}
                  </div>
                </div>

                {(candA || candB) && (
                  <div className="overflow-x-auto rounded-lg border border-slate-800 bg-slate-900">
                    <div className="border-b border-slate-800 px-4 py-3 text-sm font-semibold">
                      Candidate A vs B Verification Gates
                    </div>
                    <table className="w-full text-left text-xs">
                      <thead className="border-b border-slate-800 uppercase text-slate-400">
                        <tr>
                          <th className="px-4 py-2">Check / Metric</th>
                          <th className="px-4 py-2">Candidate A</th>
                          <th className="px-4 py-2">Candidate B</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-800">
                        <tr>
                          <td className="px-4 py-2 font-medium">Verification Status</td>
                          <td className="px-4 py-2"><Badge status={candA?.verification_status} /></td>
                          <td className="px-4 py-2"><Badge status={candB?.verification_status} /></td>
                        </tr>
                        {gateKeys.map(([k, label]) => (
                          <tr key={k}>
                            <td className="px-4 py-2">{label}</td>
                            <td className="px-4 py-2"><GateBadge passed={candA?.gates?.[k]} /></td>
                            <td className="px-4 py-2"><GateBadge passed={candB?.gates?.[k]} /></td>
                          </tr>
                        ))}
                        <tr>
                          <td className="px-4 py-2">Regressions</td>
                          <td className="px-4 py-2">{candA?.regression_count ?? "N/A"}</td>
                          <td className="px-4 py-2">{candB?.regression_count ?? "N/A"}</td>
                        </tr>
                        <tr>
                          <td className="px-4 py-2">SonarQube Gate / Scan ID</td>
                          <td className="px-4 py-2">
                            <div>
                              <strong>{candA?.sonarqube_quality_gate_status}</strong>{" "}
                              ({candA?.sonarqube_scan_id || "no scan ID"})
                            </div>
                            {candA?.sonarqube?.reason && (
                              <div className="mt-0.5 text-[11px] text-amber-300">
                                {candA.sonarqube.reason}
                              </div>
                            )}
                          </td>
                          <td className="px-4 py-2">
                            <div>
                              <strong>{candB?.sonarqube_quality_gate_status}</strong>{" "}
                              ({candB?.sonarqube_scan_id || "no scan ID"})
                            </div>
                            {candB?.sonarqube?.reason && (
                              <div className="mt-0.5 text-[11px] text-amber-300">
                                {candB.sonarqube.reason}
                              </div>
                            )}
                          </td>
                        </tr>
                        <tr>
                          <td className="px-4 py-2">New High-Severity Issues</td>
                          <td className="px-4 py-2">{candA?.new_high_severity_issues ?? "UNVERIFIED"}</td>
                          <td className="px-4 py-2">{candB?.new_high_severity_issues ?? "UNVERIFIED"}</td>
                        </tr>
                        <tr>
                          <td className="px-4 py-2">Changed Lines</td>
                          <td className="px-4 py-2">{candA?.changed_lines ?? "—"}</td>
                          <td className="px-4 py-2">{candB?.changed_lines ?? "—"}</td>
                        </tr>
                        <tr>
                          <td className="px-4 py-2">Duration</td>
                          <td className="px-4 py-2">{formatDuration(candA?.execution_duration_seconds)}</td>
                          <td className="px-4 py-2">{formatDuration(candB?.execution_duration_seconds)}</td>
                        </tr>
                        <tr>
                          <td className="px-4 py-2">Rejection Reason</td>
                          <td className="px-4 py-2 text-rose-300">{candA?.rejection_reason || "—"}</td>
                          <td className="px-4 py-2 text-rose-300">{candB?.rejection_reason || "—"}</td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                )}

                <div className="grid gap-4 md:grid-cols-2">
                  {["A", "B"].map((cid) => (
                    <div key={cid} className="rounded-lg border border-slate-800 bg-slate-900 p-4">
                      <h3 className="text-sm font-semibold">Candidate {cid} Diff</h3>
                      <pre className="mt-2 max-h-64 overflow-auto rounded bg-slate-950 p-3 text-xs text-slate-300">
                        {runLogs?.diffs?.[cid] || "No diff available."}
                      </pre>
                    </div>
                  ))}
                </div>

                <div className="rounded-lg border border-slate-800 bg-slate-900 p-4">
                  <h3 className="text-sm font-semibold">Execution Logs</h3>
                  <div className="mt-2 space-y-3">
                    {runLogs && Object.keys(runLogs.logs || {}).length > 0 ? (
                      Object.entries(runLogs.logs).map(([name, text]) => (
                        <div key={name}>
                          <div className="text-xs font-mono text-indigo-300">{name}</div>
                          <pre className="mt-1 max-h-48 overflow-auto rounded bg-slate-950 p-2 text-xs text-slate-300">
                            {text}
                          </pre>
                        </div>
                      ))
                    ) : (
                      <div className="text-xs text-slate-500">No logs recorded yet.</div>
                    )}
                  </div>
                </div>
              </>
            )}
          </section>
        )}

        {activeTab === "resources" && (
          <section className="grid gap-6 lg:grid-cols-2">
            <div className="rounded-lg border border-slate-800 bg-slate-900 p-4">
              <h2 className="mb-3 text-sm font-semibold">CPU &amp; RAM Usage (%)</h2>
              {resources.length === 0 ? (
                <div className="py-16 text-center text-xs text-slate-500">
                  No heartbeat samples recorded yet.
                </div>
              ) : (
                <ResponsiveContainer width="100%" height={260}>
                  <LineChart data={resources}>
                    <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
                    <XAxis dataKey="timeLabel" stroke="#94a3b8" fontSize={11} />
                    <YAxis domain={[0, 100]} stroke="#94a3b8" fontSize={11} />
                    <Tooltip contentStyle={{ backgroundColor: "#0f172a", border: "1px solid #334155" }} />
                    <Legend />
                    <Line type="monotone" dataKey="cpu_percent" name="CPU %" stroke="#38bdf8" dot={false} />
                    <Line type="monotone" dataKey="ram_percent" name="RAM %" stroke="#34d399" dot={false} />
                  </LineChart>
                </ResponsiveContainer>
              )}
            </div>

            <div className="rounded-lg border border-slate-800 bg-slate-900 p-4">
              <h2 className="mb-3 text-sm font-semibold">Run Execution Timing (seconds)</h2>
              {timingData.length === 0 ? (
                <div className="py-16 text-center text-xs text-slate-500">
                  No completed runs yet.
                </div>
              ) : (
                <ResponsiveContainer width="100%" height={260}>
                  <BarChart data={timingData}>
                    <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
                    <XAxis dataKey="run_id" stroke="#94a3b8" fontSize={11} />
                    <YAxis stroke="#94a3b8" fontSize={11} />
                    <Tooltip contentStyle={{ backgroundColor: "#0f172a", border: "1px solid #334155" }} />
                    <Bar dataKey="duration_seconds" name="Duration (s)" fill="#818cf8" />
                  </BarChart>
                </ResponsiveContainer>
              )}
            </div>

            <div className="rounded-lg border border-slate-800 bg-slate-900 p-4 lg:col-span-2">
              <h2 className="mb-2 text-sm font-semibold">Peak Resource Usage &amp; GPU Memory</h2>
              <div className="grid grid-cols-1 gap-4 text-sm sm:grid-cols-3">
                <MetricCard
                  label="Peak CPU"
                  value={
                    summary?.peak_resource_usage?.cpu_percent !== null &&
                    summary?.peak_resource_usage?.cpu_percent !== undefined
                      ? `${summary.peak_resource_usage.cpu_percent}%`
                      : "N/A"
                  }
                />
                <MetricCard
                  label="Peak RAM"
                  value={
                    summary?.peak_resource_usage?.ram_percent !== null &&
                    summary?.peak_resource_usage?.ram_percent !== undefined
                      ? `${summary.peak_resource_usage.ram_percent}%`
                      : "N/A"
                  }
                />
                <MetricCard
                  label="Peak GPU Memory"
                  value={
                    summary?.peak_resource_usage?.gpu_memory_used_mb !== null &&
                    summary?.peak_resource_usage?.gpu_memory_used_mb !== undefined
                      ? `${summary.peak_resource_usage.gpu_memory_used_mb} MB`
                      : "Unavailable"
                  }
                />
              </div>
            </div>
          </section>
        )}
      </main>
    </div>
  );
}
