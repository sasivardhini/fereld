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
  const [status, setStatus] = useState<StatusSummary | null>(null);
  const [templates, setTemplates] = useState<string[] | null>(null);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [walletBalance, setWalletBalance] = useState<string | null>(null);
  const [gpuCount, setGpuCount] = useState<number | null>(null);
  const [playPath, setPlayPath] = useState<string>("/v1/cluster/ha/status");
  const [playOut, setPlayOut] = useState<string>("");

  useEffect(() => {
    const controller = new AbortController();
    setStatus(null);
    setTemplates(null);
    setWalletBalance(null);
    setGpuCount(null);
    setErrors({});
    if (!apiKey) return () => controller.abort();

    const load = <T,>(name: string, path: string, accept: (data: T) => void) => {
      fetch(path, {
        headers: { Authorization: `Bearer ${apiKey}` },
        signal: controller.signal,
        redirect: "error",
      })
        .then((response) => {
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          return response.json() as Promise<T>;
        })
        .then((data) => { if (!controller.signal.aborted) accept(data); })
        .catch((error: unknown) => {
          if (!controller.signal.aborted) {
            setErrors((previous) => ({
              ...previous,
              [name]: error instanceof Error ? error.message : "Request failed",
            }));
          }
        });
    };
    load<StatusSummary>("Cluster", "/api/status", (data) => {
      if (!Array.isArray(data.workers) || !Array.isArray(data.tasks)) throw new Error("Invalid status response");
      setStatus(data);
    });
    load<{ templates: Record<string, unknown> }>("Hosting", "/v1/hosting/templates", (data) => {
      if (!data.templates || typeof data.templates !== "object") throw new Error("Invalid template response");
      setTemplates(Object.keys(data.templates));
    });
    load<{ wallet?: { balance_usd?: number }; balance_usd?: number }>("Billing", "/v1/billing/wallet", (data) => {
      const balance = data.wallet?.balance_usd ?? data.balance_usd;
      if (typeof balance !== "number") throw new Error("Invalid wallet response");
      setWalletBalance(`$${balance.toFixed(2)}`);
    });
    load<{ devices: unknown[] }>("GPU inventory", "/v1/gpus", (data) => {
      if (!Array.isArray(data.devices)) throw new Error("Invalid GPU response");
      setGpuCount(data.devices.length);
    });
    return () => controller.abort();
  }, [apiKey]);

  const runPlayground = async () => {
    setPlayOut("Loading…");
    try {
      const url = new URL(playPath, window.location.origin);
      if (url.origin !== window.location.origin || !/^\/(?:api|v1)\//.test(url.pathname)) {
        throw new Error("Enter a local /api/ or /v1/ endpoint.");
      }
      const res = await fetch(url.pathname + url.search, {
        headers: apiKey ? { Authorization: `Bearer ${apiKey}` } : {},
        redirect: "error",
      });
      setPlayOut(`HTTP ${res.status}\n${await res.text()}`);
    } catch (error) {
      setPlayOut(error instanceof Error ? error.message : "Request failed");
    }
  };

  const unavailable = (name: string) =>
    !apiKey ? "Enter an API key to view data." : errors[name] ? `${name} unavailable: ${errors[name]}` : "Loading…";

  const bg = theme === "dark" ? "#0b1120" : "#f8fafc";
  const fg = theme === "dark" ? "#e2e8f0" : "#0f172a";

  return (
    <div style={{ minHeight: "100vh", background: bg, color: fg, fontFamily: "system-ui, sans-serif", padding: "1.5rem" }}>
      <header style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: "1rem", marginBottom: "1.5rem" }}>
        <h1 style={{ margin: 0, fontSize: "1.5rem" }}>Fereld Control Plane</h1>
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
            {status ? <><p>Connected Workers: {status.workers.length}</p><p>Recent Tasks: {status.tasks.length} (up to 50)</p></> : <p role="status">{unavailable("Cluster")}</p>}
          </section>
        )}
        {tab === "workers" && (
          <section>
            <h2>Workers &amp; GPU Inventory</h2>
            {!status && <p role="status">{unavailable("Cluster")}</p>}
            {status?.workers.length === 0 && <p>No connected workers.</p>}
            <p>{gpuCount === null ? unavailable("GPU inventory") : `Registered GPUs: ${gpuCount}`}</p>
            <ul>
              {status?.workers.map((w) => (
                <li key={w.worker_id}>{w.worker_id} ({w.region}) — {w.active_tasks}/{w.max_containers} active</li>
              ))}
            </ul>
          </section>
        )}
        {tab === "tasks" && (
          <section>
            <h2>Recent tasks</h2>
            {!status && <p role="status">{unavailable("Cluster")}</p>}
            {status?.tasks.length === 0 && <p>No recent tasks.</p>}
            <ul>
              {status?.tasks.map((t) => (
                <li key={t.task_id}>{t.task_id.slice(0, 8)} — {t.app_name}.{t.function_name} [{t.status}]</li>
              ))}
            </ul>
          </section>
        )}
        {tab === "hosting" && (
          <section>
            <h2>Hosting templates</h2>
            <p>Deployment and rollback operations are available via <code>/v1/hosting/*</code>.</p>
            <p>Service Templates: {templates === null ? unavailable("Hosting") : templates.length ? templates.join(", ") : "No templates available."}</p>
          </section>
        )}
        {tab === "billing" && (
          <section>
            <h2>Wallet balance</h2>
            <p>Wallet Balance: {walletBalance ?? unavailable("Billing")}</p>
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
