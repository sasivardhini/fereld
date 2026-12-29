import React, { useEffect, useState } from "react";
import { Snapshot, loadSnapshot, request } from "./api";
import { Shell } from "./Shell";
import { Api, Apps, Checks, Keys, Overview, Tasks, Usage, Workers } from "./views";

const PAGES = { overview: "Overview", checks: "AI checks", tasks: "Tasks", workers: "Workers", apps: "Apps", keys: "API keys", usage: "Usage", shell: "Shell", api: "API" };
type Page = keyof typeof PAGES;

function currentPage(): Page {
  const name = location.hash.slice(1);
  return Object.hasOwn(PAGES, name) ? name as Page : "overview";
}

function Connect({ onConnect }: { onConnect: (key: string) => void }) {
  const [key, setKey] = useState("");
  return <div className="connect">
    <h1>Fereld</h1>
    <form onSubmit={event => { event.preventDefault(); if (key.trim()) onConnect(key.trim()); }}>
      <input aria-label="API key" type="password" placeholder="API key" autoFocus autoComplete="off" value={key} onChange={e => setKey(e.target.value)} />
      <button>Connect</button>
    </form>
    <p className="quiet">Use the value of <code>FERELD_API_KEY</code>. If you never set one, it is in <code>~/.fereld/dev-secrets.json</code> on the server. The key is forgotten when you close this tab.</p>
  </div>;
}

export default function App(): React.ReactElement {
  const [token, setToken] = useState("");
  const [page, setPage] = useState<Page>(currentPage);
  const [data, setData] = useState<Snapshot | null>(null);
  const [problem, setProblem] = useState("");
  const [notice, setNotice] = useState("");
  const [updated, setUpdated] = useState("");
  const [revision, setRevision] = useState(0);
  const [theme, setTheme] = useState(() => matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");

  useEffect(() => { document.documentElement.dataset.theme = theme; }, [theme]);

  useEffect(() => {
    const onHash = () => { setPage(currentPage()); setNotice(""); };
    addEventListener("hashchange", onHash);
    return () => removeEventListener("hashchange", onHash);
  }, []);

  useEffect(() => {
    if (!token) return;
    const controller = new AbortController();
    let timer = 0;
    async function refresh() {
      try {
        const next = await loadSnapshot(token, controller.signal);
        if (controller.signal.aborted) return;
        setData(next);
        setProblem("");
        setUpdated(new Date().toLocaleTimeString());
      } catch (error) {
        if (controller.signal.aborted) return;
        setProblem(error instanceof TypeError ? "The server cannot be reached." : (error as Error).message);
      }
      timer = window.setTimeout(refresh, 15000);
    }
    refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [token, revision]);

  function disconnect() {
    setToken("");
    setData(null);
    setProblem("");
    setNotice("");
  }

  async function remove(kind: "keys" | "apps", id: string, question: string) {
    if (!confirm(question)) return;
    try {
      const response = await request("/v1/" + kind + "/" + encodeURIComponent(id), token, { method: "DELETE" });
      setNotice(response.ok ? (kind === "keys" ? "Key revoked." : "App stopped.") : "That did not work: HTTP " + response.status + ".");
    } catch {
      setNotice("The request failed. The list below shows the current state.");
    }
    setRevision(value => value + 1);
  }

  if (!token) return <Connect onConnect={setToken} />;

  const totals: Partial<Record<Page, number>> = data
    ? { checks: data.checks?.length, tasks: data.status.total_tasks, workers: data.status.workers.length, apps: data.status.apps.length }
    : {};

  return <div className="frame">
    <div className="side">
      <strong>Fereld</strong>
      <nav aria-label="Pages">
        {(Object.keys(PAGES) as Page[]).map(name =>
          <a key={name} href={"#" + name} aria-current={page === name ? "page" : undefined}>{PAGES[name]} <span>{totals[name]}</span></a>)}
      </nav>
      <div className="foot">
        <button className="plain" onClick={() => setTheme(theme === "dark" ? "light" : "dark")}>{theme === "dark" ? "Light" : "Dark"} theme</button>
        <button className="plain" onClick={disconnect}>Disconnect</button>
      </div>
    </div>
    <main>
      <div className="top">
        <h1>{PAGES[page]}</h1>
        <p className="quiet" role="status">
          {problem ? <span className="failed">{problem}{updated && data && " Showing data from " + updated + "."}</span> : updated && data && "Updated " + updated}{" "}
          <button className="plain" onClick={() => setRevision(value => value + 1)}>Refresh</button>
        </p>
      </div>
      {notice && <p className="block" role="status">{notice}</p>}
      {data && <>
        {page === "overview" && <Overview data={data} token={token} />}
        {page === "checks" && <Checks data={data} />}
        {page === "tasks" && <Tasks data={data} token={token} />}
        {page === "workers" && <Workers data={data} />}
        {page === "apps" && <Apps data={data} remove={remove} />}
        {page === "keys" && <Keys data={data} remove={remove} />}
        {page === "usage" && <Usage data={data} />}
        {page === "shell" && <Shell key={token} token={token} />}
        {page === "api" && <Api data={data} token={token} />}
      </>}
    </main>
  </div>;
}
