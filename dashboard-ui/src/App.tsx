import React, { useEffect, useState } from "react";

type Theme = "dark" | "light";
type Tab = "overview" | "workers" | "tasks" | "hosting" | "billing" | "playground";

interface StatusSummary {
  workers: Array<{ worker_id: string; hostname: string; region: string; active_tasks: number; max_containers: number }>;
  tasks: Array<{ task_id: string; app_name: string; function_name: string; status: string; fencing_token?: number }>;
}

export function App(): React.ReactElement {
  const [theme, setTheme] = useState<Theme>("dark");
  const [tab, setTab] = useState<Tab>("overview");
  const [apiKey, setApiKey] = useState<string>("");
  const [status, setStatus] = useState<StatusSummary>({ workers: [], tasks: [] });
  const [templates, setTemplates] = useState<string[]>([]);
  const [walletBalance, setWalletBalance] = useState<string>("—");
  const [gpuCount, setGpuCount] = useState<number>(0);
  const [playPath, setPlayPath] = useState<string>("/v1/cluster/ha/status");
  const [playOut, setPlayOut] = useState<string>("");

  useEffect(() => {
    if (!apiKey) return;
    const hdrs = { Authorization: `Bearer ${apiKey}` };
    fetch("/api/status", { headers: hdrs })
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (data) setStatus({ workers: data.workers || [], tasks: data.tasks || [] });
      })
      .catch(() => {});
    fetch("/v1/hosting/templates", { headers: hdrs })
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (data && data.templates) setTemplates(Object.keys(data.templates));
      })
      .catch(() => {});
    fetch("/v1/billing/wallet", { headers: hdrs })
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        const bal = data?.wallet?.balance_usd ?? data?.balance_usd;
        if (typeof bal === "number") setWalletBalance(`$${bal.toFixed(2)}`);
      })
      .catch(() => {});
    fetch("/v1/gpus", { headers: hdrs })
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (data && Array.isArray(data.gpus)) setGpuCount(data.gpus.length);
      })
      .catch(() => {});
  }, [apiKey]);

  const runPlayground = async () => {
    const res = await fetch(playPath, { headers: apiKey ? { Authorization: `Bearer ${apiKey}` } : {} });
    setPlayOut(await res.text());
  };

  const bg = theme === "dark" ? "#0b1120" : "#f8fafc";
  const fg = theme === "dark" ? "#e2e8f0" : "#0f172a";

  return (
    <div style={{ minHeight: "100vh", background: bg, color: fg, fontFamily: "system-ui, sans-serif", padding: "1.5rem" }}>
      <header style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: "1rem", marginBottom: "1.5rem" }}>
        <h1 style={{ margin: 0, fontSize: "1.5rem" }}>OpenModal 2.0 Control Plane</h1>
        <div style={{ display: "flex", gap: "0.75rem", alignItems: "center" }}>
          <input
            aria-label="API Key"
            type="password"
            placeholder="Bearer API Key"
            value={apiKey}
            onChange={(e) => setApiKey(e.target.value)}
            style={{ padding: "0.45rem 0.75rem", borderRadius: "6px" }}
          />
          <button type="button" onClick={() => setTheme(theme === "dark" ? "light" : "dark")}>
            Theme: {theme}
          </button>
        </div>
      </header>

      <nav aria-label="Primary" style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", marginBottom: "1.5rem" }}>
        {(["overview", "workers", "tasks", "hosting", "billing", "playground"] as Tab[]).map((t) => (
          <button
            key={t}
            type="button"
            aria-current={tab === t ? "page" : undefined}
            onClick={() => setTab(t)}
            style={{ padding: "0.5rem 0.9rem", fontWeight: tab === t ? 700 : 400 }}
          >
            {t.toUpperCase()}
          </button>
        ))}
      </nav>

      <main>
        {tab === "overview" && (
          <section>
            <h2>Cluster Summary</h2>
            <p>Connected Workers: {status.workers.length}</p>
            <p>Recent Tasks: {status.tasks.length}</p>
          </section>
        )}
        {tab === "workers" && (
          <section>
            <h2>Workers &amp; GPU Inventory</h2>
            <p>Registered GPUs: {gpuCount}</p>
            <ul>
              {status.workers.map((w) => (
                <li key={w.worker_id}>{w.worker_id} ({w.region}) — {w.active_tasks}/{w.max_containers} active</li>
              ))}
            </ul>
          </section>
        )}
        {tab === "tasks" && (
          <section>
            <h2>Durable Task Queue</h2>
            <ul>
              {status.tasks.map((t) => (
                <li key={t.task_id}>{t.task_id.slice(0, 8)} — {t.app_name}.{t.function_name} [{t.status}]</li>
              ))}
            </ul>
          </section>
        )}
        {tab === "hosting" && (
          <section>
            <h2>Hosted Applications &amp; Rollbacks</h2>
            <p>Manage projects, environments, and immutable image-digest deployments via <code>/v1/hosting/*</code>.</p>
            <p>Service Templates: {templates.length ? templates.join(", ") : "none"}</p>
          </section>
        )}
        {tab === "billing" && (
          <section>
            <h2>Billing &amp; Usage Exports</h2>
            <p>Wallet Balance: {walletBalance}</p>
            <p>View wallet balance, reconciliations, and CSV/JSON exports via <code>/v1/billing/*</code>.</p>
          </section>
        )}
        {tab === "playground" && (
          <section>
            <h2>Interactive API Playground</h2>
            <div style={{ display: "flex", gap: "0.5rem", marginBottom: "0.75rem" }}>
              <input aria-label="Endpoint path" value={playPath} onChange={(e) => setPlayPath(e.target.value)} style={{ flex: 1, padding: "0.45rem" }} />
              <button type="button" onClick={runPlayground}>Send GET</button>
            </div>
            <pre style={{ padding: "1rem", overflowX: "auto", border: "1px solid #334155" }}>{playOut}</pre>
          </section>
        )}
      </main>
    </div>
  );
}

export default App;
