import React, { useEffect, useMemo, useState } from "react";

type Theme = "dark" | "light";
type Tab = "overview" | "workers" | "tasks" | "hosting" | "billing" | "resources" | "shell" | "playground";

interface WorkerInfo {
  worker_id: string;
  hostname: string;
  region: string;
  cpu_count?: number;
  ram_gb?: number;
  active_tasks: number;
  max_containers: number;
  gpus?: Array<{ name?: string; uuid?: string }>;
}

interface TaskInfo {
  task_id: string;
  app_name: string;
  function_name: string;
  status: string;
  error?: string | null;
  worker_id?: string | null;
  fencing_token?: number;
}

interface AppSummary {
  app_name: string;
  endpoints: string[];
  crons: string[];
  total_invocations: number;
}

interface HaStatus {
  backend?: string;
  is_leader?: boolean;
  node_id?: string;
  automatic_failover?: boolean;
}

interface StatusSummary {
  workers: WorkerInfo[];
  tasks: TaskInfo[];
  apps: AppSummary[];
  llms: Array<{ model_name?: string; engine?: string; status?: string }>;
}

declare global {
  interface Window { openFereldShell(token: string): WebSocket }
}

function Shell({ token }: { token: string }) {
  const [socket, setSocket] = useState<WebSocket | null>(null);
  const [connected, setConnected] = useState(false);
  const [output, setOutput] = useState("");
  const [command, setCommand] = useState("");
  useEffect(() => () => { socket?.close(); }, [socket]);
  function connect() {
    try {
      const ws = window.openFereldShell(token);
      setSocket(ws);
      setOutput("");
      ws.onopen = () => setConnected(true);
      ws.onmessage = event => setOutput(previous => (previous + event.data).slice(-65536));
      ws.onclose = event => {
        setConnected(false);
        setSocket(null);
        setOutput(previous => previous + "\nSession closed (" + event.code + ")");
      };
    } catch {
      setOutput("Unable to open this session. Check the API key.");
    }
  }
  return <section>
    <h2>Worker shell</h2>
    <button disabled={!token} onClick={() => socket ? socket.close() : connect()}>
      {socket ? "Disconnect" : "Connect to a worker"}
    </button>
    <pre aria-live="polite" style={{ minHeight: "12rem", overflow: "auto", maxHeight: "50vh" }}>{output}</pre>
    <form onSubmit={event => {
      event.preventDefault();
      if (socket?.readyState === WebSocket.OPEN) {
        socket.send(command + "\n");
        setCommand("");
      }
    }}>
      <input aria-label="Shell command" disabled={!connected} value={command} onChange={e => setCommand(e.target.value)} />
      <button disabled={!connected || !command}>Run command</button>
    </form>
  </section>;
}

export function App(): React.ReactElement {
  const [theme, setTheme] = useState<Theme>("dark");
  const [tab, setTab] = useState<Tab>("overview");
  const [apiKey, setApiKey] = useState<string>("");
  const [status, setStatus] = useState<StatusSummary>({ workers: [], tasks: [], apps: [], llms: [] });
  const [haStatus, setHaStatus] = useState<HaStatus | null>(null);
  const [templates, setTemplates] = useState<string[]>([]);
  const [walletBalance, setWalletBalance] = useState<string>("—");
  const [gpuCount, setGpuCount] = useState<number>(0);
  const [playPath, setPlayPath] = useState<string>("/v1/cluster/ha/status");
  const [playOut, setPlayOut] = useState<string>("");

  const [revision, setRevision] = useState(0);
  const [connection, setConnection] = useState("Enter an API key to load live data.");
  const [resources, setResources] = useState<Record<string, Record<string, unknown>[]>>({});
  const [action, setAction] = useState("");

  useEffect(() => {
    setPlayOut("");
    setAction("");
    setStatus({ workers: [], tasks: [], apps: [], llms: [] });
    setResources({});
    setWalletBalance("—");
    setTemplates([]);
    setGpuCount(0);
    setHaStatus(null);
  }, [apiKey]);

  useEffect(() => {
    const controller = new AbortController();
    if (!apiKey) {
      setConnection("Enter an API key to load live data.");
      return;
    }
    const { signal } = controller;
    const read = async (path: string) => {
      const response = await fetch(path, { signal, headers: { Authorization: "Bearer " + apiKey }, redirect: "error" });
      if (!response.ok) throw new Error("HTTP " + response.status);
      return response.json();
    };
    async function refresh() {
      const [main, ha, hosting, wallet, gpu] = await Promise.allSettled([
        read("/api/status"), read("/v1/cluster/ha/status"), read("/v1/hosting/templates"),
        read("/v1/billing/wallet"), read("/v1/gpus")
      ]);
      if (signal.aborted) return;
      if (main.status === "rejected") {
        setConnection("Status unavailable. Check the API key and connection.");
      } else {
        const data = main.value;
        setStatus(data);
        setResources(Object.fromEntries(Object.entries(data).filter((item): item is [string, Record<string, unknown>[]] => Array.isArray(item[1]))));
        const unavailable = [ha, hosting, wallet, gpu].filter(item => item.status === "rejected").length;
        setConnection("Updated " + new Date().toLocaleTimeString() +
          (unavailable ? " · " + unavailable + " optional services unavailable" : ""));
      }
      setHaStatus(ha.status === "fulfilled" ? ha.value : null);
      setTemplates(hosting.status === "fulfilled" ? Object.keys(hosting.value.templates || {}) : []);
      const balance = wallet.status === "fulfilled" ? wallet.value.wallet?.balance_usd ?? wallet.value.balance_usd : null;
      setWalletBalance(typeof balance === "number" ? "$" + balance.toFixed(2) : "—");
      setGpuCount(gpu.status === "fulfilled" ? gpu.value.gpus?.length ?? 0 : 0);
      timer = window.setTimeout(refresh, 15000);
    }
    let timer = window.setTimeout(refresh, 250);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [apiKey, revision]);

  async function remove(kind: "keys" | "apps", id: string) {
    if (!confirm((kind === "keys" ? "Revoke key " : "Stop app ") + id + "?")) return;
    try {
      const response = await fetch("/v1/" + kind + "/" + encodeURIComponent(id), {
        method: "DELETE", headers: { Authorization: "Bearer " + apiKey }, redirect: "error"
      });
      setAction(response.ok ? "Completed" : "Request failed (" + response.status + ")");
      setRevision(value => value + 1);
    } catch { setAction("Request failed. Refresh to check the current state."); }
  }

  const runPlayground = async () => {
    try {
      const url = new URL(playPath, location.origin);
      if (url.origin !== location.origin || !["/api/", "/v1/", "/health/"].some(prefix => url.pathname.startsWith(prefix))) {
        setPlayOut("Use a local API path.");
        return;
      }
      const res = await fetch(url, { headers: apiKey ? { Authorization: "Bearer " + apiKey } : {}, redirect: "error" });
      setPlayOut(await res.text());
    } catch { setPlayOut("Request failed."); }
  };

  const runningTasks = useMemo(
    () => status.tasks.filter((t) => t.status === "RUNNING" || t.status === "QUEUED"),
    [status.tasks]
  );
  const failedTasks = useMemo(
    () => status.tasks.filter((t) => t.status === "FAILED" || t.status === "DEAD_LETTERED"),
    [status.tasks]
  );

  const isDark = theme === "dark";
  const palette = {
    bg: isDark ? "#0b1120" : "#f8fafc",
    surface: isDark ? "#111a2e" : "#ffffff",
    border: isDark ? "#1e293b" : "#e2e8f0",
    text: isDark ? "#e2e8f0" : "#0f172a",
    muted: isDark ? "#94a3b8" : "#475569",
    accent: isDark ? "#38bdf8" : "#0369a1",
    ok: isDark ? "#34d399" : "#047857",
    warn: isDark ? "#fbbf24" : "#b45309",
    err: isDark ? "#f87171" : "#b91c1c",
  };

  const cardStyle: React.CSSProperties = {
    background: palette.surface,
    border: `1px solid ${palette.border}`,
    borderRadius: "8px",
    padding: "1rem",
  };

  return (
    <div style={{ minHeight: "100vh", background: palette.bg, color: palette.text, fontFamily: "system-ui, -apple-system, sans-serif", padding: "1.25rem", maxWidth: "1120px", margin: "0 auto" }}>
      <header style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: "0.75rem", marginBottom: "1.25rem", paddingBottom: "1rem", borderBottom: `1px solid ${palette.border}` }}>
        <div>
          <h1 style={{ margin: 0, fontSize: "1.35rem", letterSpacing: "-0.01em" }}>Fereld Control Plane</h1>
          <span style={{ fontSize: "0.85rem", color: palette.muted }}>Your machines. One cloud.</span>
        </div>
        <div style={{ display: "flex", gap: "0.5rem", alignItems: "center", flexWrap: "wrap" }}>
          <input
            aria-label="API Key"
            type="password"
            placeholder="Bearer API Key"
            value={apiKey}
            onChange={(e) => setApiKey(e.target.value)}
            style={{ padding: "0.45rem 0.75rem", borderRadius: "6px", border: `1px solid ${palette.border}`, background: palette.surface, color: palette.text }}
          />
          <button
            type="button"
            onClick={() => setRevision(value => value + 1)}
            disabled={!apiKey}
            style={{ padding: "0.45rem 0.75rem", borderRadius: "6px", border: `1px solid ${palette.border}`, background: palette.surface, color: palette.text, cursor: apiKey ? "pointer" : "not-allowed" }}
          >
            Refresh
          </button>
          <button
            type="button"
            onClick={() => setTheme(isDark ? "light" : "dark")}
            style={{ padding: "0.45rem 0.75rem", borderRadius: "6px", border: `1px solid ${palette.border}`, background: palette.surface, color: palette.text, cursor: "pointer" }}
          >
            Theme: {theme}
          </button>
        </div>
      </header>

      <nav aria-label="Primary" style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", marginBottom: "1.25rem" }}>
        {(["overview", "workers", "tasks", "hosting", "billing", "resources", "shell", "playground"] as Tab[]).map((t) => (
          <button
            key={t}
            type="button"
            aria-current={tab === t ? "page" : undefined}
            onClick={() => setTab(t)}
            style={{
              padding: "0.45rem 0.9rem",
              borderRadius: "6px",
              border: `1px solid ${tab === t ? palette.accent : palette.border}`,
              background: palette.surface,
              color: tab === t ? palette.accent : palette.text,
              fontWeight: tab === t ? 700 : 500,
              cursor: "pointer",
            }}
          >
            {t.toUpperCase()}
          </button>
        ))}
      </nav>

      <main>
        <p role="status" style={{color: palette.muted}}>{connection}</p>
        {tab === "shell" && <Shell key={apiKey} token={apiKey} />}
        {tab === "resources" && <section style={cardStyle}>
          <h2>Cluster resources</h2>
          <p role="status">{action}</p>
          {Object.entries(resources).map(([kind, records]) => <details key={kind} style={{padding: "0.7rem 0"}}>
            <summary style={{cursor: "pointer"}}>{kind.split("_").join(" ")} ({records.length})</summary>
            {records.map((record, i) => <article key={i}>
              <pre style={{overflowX: "auto"}}>{JSON.stringify(record, null, 2)}</pre>
              {kind === "api_keys" && typeof record.key_id === "string" && record.key_id !== "key-root" &&
                <button onClick={() => remove("keys", String(record.key_id))}>Revoke key</button>}
              {kind === "apps" && typeof record.app_name === "string" &&
                <button onClick={() => remove("apps", String(record.app_name))}>Stop application</button>}
            </article>)}
          </details>)}
        </section>}
        {tab === "overview" && (
          <section style={{ display: "grid", gap: "1rem" }}>
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(210px, 1fr))", gap: "0.85rem" }}>
              <div style={cardStyle}>
                <div style={{ fontSize: "0.8rem", color: palette.muted }}>1. Are my machines connected?</div>
                <div style={{ fontSize: "1.2rem", fontWeight: 700, marginTop: "0.35rem", color: status.workers.length > 0 ? palette.ok : palette.warn }}>
                  Connected Workers: {status.workers.length}
                </div>
                <div style={{ fontSize: "0.85rem", color: palette.muted, marginTop: "0.25rem" }}>Registered GPUs: {gpuCount}</div>
              </div>

              <div style={cardStyle}>
                <div style={{ fontSize: "0.8rem", color: palette.muted }}>2. Are my applications healthy?</div>
                <div style={{ fontSize: "1.2rem", fontWeight: 700, marginTop: "0.35rem" }}>
                  Apps: {status.apps.length} · Models: {status.llms.length}
                </div>
                <div style={{ fontSize: "0.85rem", color: palette.muted, marginTop: "0.25rem" }}>Templates: {templates.length}</div>
              </div>

              <div style={cardStyle}>
                <div style={{ fontSize: "0.8rem", color: palette.muted }}>3. Are my workloads running?</div>
                <div style={{ fontSize: "1.2rem", fontWeight: 700, marginTop: "0.35rem" }}>
                  Active / Queued: {runningTasks.length}
                </div>
                <div style={{ fontSize: "0.85rem", color: palette.muted, marginTop: "0.25rem" }}>Recent Tasks: {status.tasks.length}</div>
              </div>

              <div style={cardStyle}>
                <div style={{ fontSize: "0.8rem", color: palette.muted }}>4. What failed?</div>
                <div style={{ fontSize: "1.2rem", fontWeight: 700, marginTop: "0.35rem", color: failedTasks.length > 0 ? palette.err : palette.ok }}>
                  Failed Tasks: {failedTasks.length}
                </div>
                <div style={{ fontSize: "0.85rem", color: palette.muted, marginTop: "0.25rem" }}>
                  {failedTasks.length ? `${failedTasks[0].app_name}.${failedTasks[0].function_name}` : "No recent failures"}
                </div>
              </div>

              <div style={cardStyle}>
                <div style={{ fontSize: "0.8rem", color: palette.muted }}>5. Can I recover my data?</div>
                <div style={{ fontSize: "1.2rem", fontWeight: 700, marginTop: "0.35rem" }}>
                  DB: {haStatus?.backend || "—"}
                </div>
                <div style={{ fontSize: "0.85rem", color: palette.muted, marginTop: "0.25rem" }}>
                  Leader: {haStatus ? (haStatus.is_leader ? "yes" : "standby") : "—"}
                </div>
              </div>
            </div>

            {failedTasks.length > 0 && (
              <div style={cardStyle}>
                <h2 style={{ margin: "0 0 0.65rem", fontSize: "1rem", color: palette.err }}>Recent Failures</h2>
                <ul style={{ margin: 0, paddingLeft: "1.2rem" }}>
                  {failedTasks.slice(0, 5).map((t) => (
                    <li key={t.task_id} style={{ marginBottom: "0.35rem" }}>
                      <code>{t.task_id.slice(0, 8)}</code> — {t.app_name}.{t.function_name}: {t.error || t.status}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </section>
        )}

        {tab === "workers" && (
          <section style={cardStyle}>
            <h2 style={{ marginTop: 0 }}>Workers &amp; GPU Inventory</h2>
            <p>Registered GPUs: {gpuCount}</p>
            {status.workers.length === 0 ? (
              <p style={{ color: palette.muted }}>No workers connected. Join one with <code>fereld worker join</code>.</p>
            ) : (
              <ul>
                {status.workers.map((w) => (
                  <li key={w.worker_id}>
                    <strong>{w.worker_id}</strong> ({w.hostname}, region: {w.region}) — {w.active_tasks}/{w.max_containers} active
                  </li>
                ))}
              </ul>
            )}
          </section>
        )}

        {tab === "tasks" && (
          <section style={cardStyle}>
            <h2 style={{ marginTop: 0 }}>Durable Task Queue</h2>
            {status.tasks.length === 0 ? (
              <p style={{ color: palette.muted }}>No tasks recorded yet.</p>
            ) : (
              <ul>
                {status.tasks.map((t) => (
                  <li key={t.task_id}>
                    <code>{t.task_id.slice(0, 8)}</code> — {t.app_name}.{t.function_name} [{t.status}]
                    {t.error ? ` — ${t.error}` : ""}
                  </li>
                ))}
              </ul>
            )}
          </section>
        )}

        {tab === "hosting" && (
          <section style={cardStyle}>
            <h2 style={{ marginTop: 0 }}>Hosted Applications &amp; Rollbacks</h2>
            <p>Manage projects, environments, and immutable image-digest deployments via <code>/v1/hosting/*</code>.</p>
            <p>Service Templates: {templates.length ? templates.join(", ") : "none"}</p>
          </section>
        )}

        {tab === "billing" && (
          <section style={cardStyle}>
            <h2 style={{ marginTop: 0 }}>Billing &amp; Usage Exports</h2>
            <p>Wallet Balance: {walletBalance}</p>
            <p>View wallet balance, reconciliations, and CSV/JSON exports via <code>/v1/billing/*</code>.</p>
          </section>
        )}

        {tab === "playground" && (
          <section style={cardStyle}>
            <h2 style={{ marginTop: 0 }}>Interactive API Playground</h2>
            <div style={{ display: "flex", gap: "0.5rem", marginBottom: "0.75rem" }}>
              <input
                aria-label="Endpoint path"
                value={playPath}
                onChange={(e) => setPlayPath(e.target.value)}
                style={{ flex: 1, padding: "0.45rem", borderRadius: "6px", border: `1px solid ${palette.border}`, background: palette.bg, color: palette.text }}
              />
              <button type="button" onClick={runPlayground} style={{ padding: "0.45rem 0.9rem", borderRadius: "6px", border: `1px solid ${palette.border}`, background: palette.surface, color: palette.text, cursor: "pointer" }}>
                Send GET
              </button>
            </div>
            <pre style={{ padding: "1rem", overflowX: "auto", border: `1px solid ${palette.border}`, borderRadius: "6px", margin: 0 }}>{playOut}</pre>
          </section>
        )}
      </main>
    </div>
  );
}

export default App;
