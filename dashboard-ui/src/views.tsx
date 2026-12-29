import React, { Fragment, ReactNode, useEffect, useState } from "react";
import { AiCheck, Snapshot, Task, TaskLogs, Worker, duration, loadTaskLogs, request, when } from "./api";

interface Column<T> {
  title: string;
  cell: (row: T) => ReactNode;
  className?: string;
}

interface TableProps<T> {
  rows: T[];
  columns: Column<T>[];
  id: (row: T) => string;
  empty: ReactNode;
  // Shown in a full-width row under the row it belongs to.
  detail?: (row: T) => ReactNode;
}

function Table<T>({ rows, columns, id, empty, detail }: TableProps<T>) {
  if (!rows.length) return <p className="quiet">{empty}</p>;
  return <div className="scroll"><table>
    <thead><tr>{columns.map(c => <th key={c.title} className={c.className}>{c.title}</th>)}</tr></thead>
    <tbody>{rows.map(row => {
      const below = detail?.(row);
      return <Fragment key={id(row)}>
        <tr className={below ? "open" : undefined}>
          {columns.map(c => <td key={c.title} className={c.className}>{c.cell(row)}</td>)}
        </tr>
        {below && <tr><td colSpan={columns.length} className="detail">{below}</td></tr>}
      </Fragment>;
    })}</tbody>
  </table></div>;
}

const isFailed = (task: Task) => task.status === "FAILED" || task.dead_lettered === true;

function taskStatus(task: Task) {
  return <span className={task.status === "RUNNING" ? "running" : undefined}>{task.status.toLowerCase()}</span>;
}

function taskTime(task: Task) {
  if (!task.started_at) return "";
  return duration(Math.max(0, (task.completed_at ?? Date.now() / 1000) - task.started_at));
}

const taskColumns: Column<Task>[] = [
  { title: "Function", cell: t => t.app_name + "." + t.function_name },
  { title: "Status", cell: taskStatus },
  { title: "Created", cell: t => when(t.created_at) },
  { title: "Took", cell: taskTime, className: "num" },
  { title: "Attempts", cell: t => t.attempt_count, className: "num" },
  { title: "Worker", cell: t => t.worker_id ?? <span className="quiet">not assigned</span> },
  { title: "Task ID", cell: t => <code title={t.task_id}>{t.task_id.slice(0, 8)}</code> },
];

// The last line of a Python traceback names the exception.
const lastLine = (text: string) => text.trimEnd().split("\n").pop() ?? "";

function Failure({ task, token, full }: { task: Task; token: string; full: boolean }) {
  const [result, setResult] = useState<TaskLogs | null>(null);
  const [problem, setProblem] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    setResult(null);
    setProblem("");
    loadTaskLogs(task.task_id, token, controller.signal).then(setResult, (error: Error) => {
      if (!controller.signal.aborted) setProblem(error instanceof TypeError ? "The server cannot be reached." : error.message);
    });
    return () => controller.abort();
  }, [task.task_id, task.attempt_count, task.completed_at, token]);

  if (problem) return <span className="quiet">The reason could not be loaded. {problem}</span>;
  if (!result) return <span className="quiet">Loading the reason</span>;
  const error = result.error || "The worker gave no reason.";
  if (!full) return <>{lastLine(error)}</>;
  return <>
    <pre>{error}</pre>
    {result.logs.length > 0 && <><h3>Output</h3><pre className="output">{result.logs.join("\n")}</pre></>}
  </>;
}

function TaskTable({ tasks, token, empty, reasons = false }: { tasks: Task[]; token: string; empty: ReactNode; reasons?: boolean }) {
  const [open, setOpen] = useState("");
  const columns = taskColumns.map(column => column.title !== "Status" ? column : {
    ...column,
    cell: (t: Task) => isFailed(t)
      ? <button className="plain failed" aria-expanded={open === t.task_id} title="Show the error"
        onClick={() => setOpen(open === t.task_id ? "" : t.task_id)}>failed</button>
      : taskStatus(t),
  });
  if (reasons) columns.splice(2, 0, { title: "Reason", cell: t => <Failure task={t} token={token} full={false} />, className: "wrap" });
  return <Table rows={tasks} columns={columns} id={t => t.task_id} empty={empty}
    detail={t => isFailed(t) && open === t.task_id && <Failure task={t} token={token} full />} />;
}

function Slots({ worker }: { worker: Worker }) {
  const { active_tasks: used, max_containers: total } = worker;
  return <>
    {total <= 16 && <span className="slots" aria-hidden="true">
      {Array.from({ length: total }, (_, i) => <i key={i} className={i < used ? "used" : undefined} />)}
    </span>}
    {used} of {total}
  </>;
}

const workerColumns: Column<Worker>[] = [
  { title: "Worker", cell: w => w.worker_id },
  { title: "Host", cell: w => w.hostname },
  { title: "Slots in use", cell: w => <Slots worker={w} /> },
  { title: "CPUs", cell: w => w.cpu_count, className: "num" },
  { title: "Memory", cell: w => w.ram_gb.toFixed(1) + " GB", className: "num" },
  { title: "Tasks done", cell: w => w.total_tasks_completed, className: "num" },
  { title: "Region", cell: w => w.region },
  { title: "Runtimes", cell: w => w.sandbox_runtimes.join(", ") },
];

function WorkerTable({ workers }: { workers: Worker[] }) {
  // The server names hosts only to the platform operator.
  const columns = workerColumns.filter(c => c.title !== "Host" || workers.some(w => w.hostname));
  return <Table rows={workers} columns={columns} id={w => w.worker_id}
    empty={<>No workers are connected, so tasks will wait. Run <code>fereld worker invite</code> to add a machine.</>} />;
}

const count = (n: number, noun: string) => n + " " + noun + (n === 1 ? "" : "s");
const newestFirst = (tasks: Task[]) => [...tasks].sort((a, b) => b.created_at - a.created_at);

const caseSentence = (check: AiCheck) => check.passed_count + " of " + check.total + " passed";

function CheckDetail({ check }: { check: AiCheck }) {
  const blocked = check.cases.filter(c => !c.passed);
  const unsure = check.cases.filter(c => c.passed && c.warnings.length > 0);
  return <>
    {check.incomplete && <p>Some cases from the previous run are missing from this one.</p>}
    {blocked.map(c => <div key={c.id} className="finding">
      <strong>{c.name}</strong> <span className="quiet">as {c.identity}</span>
      <p>{c.diagnosis?.reason ?? "No reason was given."}</p>
      {c.diagnosis?.remediation && <p className="quiet">{c.diagnosis.remediation}</p>}
    </div>)}
    {unsure.map(c => <div key={c.id} className="finding">
      <strong>{c.name}</strong> <span className="quiet">as {c.identity}</span>
      <p>Passed, but the answer gives another amount in the same unit. Read it before you release.</p>
    </div>)}
    {!blocked.length && !unsure.length && !check.incomplete && <p>Every answer, source and permission was as expected.</p>}
  </>;
}

function CheckTable({ checks }: { checks: AiCheck[] }) {
  const [open, setOpen] = useState("");
  return <Table rows={checks} id={c => c.run_id} empty=""
    detail={c => open === c.run_id && <CheckDetail check={c} />}
    columns={[
      { title: "Assistant", cell: c => c.suite },
      {
        title: "Result", cell: c => <button className={c.passed ? "plain" : "plain failed"} aria-expanded={open === c.run_id}
          onClick={() => setOpen(open === c.run_id ? "" : c.run_id)}>{c.passed ? "passed" : "blocked"}</button>,
      },
      { title: "Cases", cell: caseSentence },
      { title: "Newly failing", cell: c => c.regressions, className: "num" },
      { title: "Slowest answers (p95)", cell: c => duration(c.p95_latency_ms / 1000), className: "num" },
      { title: "Release", cell: c => c.release ? <code title={c.release}>{c.release.slice(0, 12)}</code> : <span className="quiet">not named</span> },
      { title: "Checked", cell: c => when(c.created_at) },
    ]} />;
}

const publishHint = <>Run <code>fereld verify-ai ai-suite.yaml --publish</code> to show a result here.</>;

export function Checks({ data }: { data: Snapshot }) {
  if (!data.checks) return <p className="quiet">The AI checks could not be loaded.</p>;
  if (!data.checks.length) return <div className="block">
    <p>No AI checks yet. A check asks your assistant fixed questions as each kind of user, and blocks the release if an answer, a source or a permission is wrong.</p>
    <ol className="steps">
      <li>See one work: <code>fereld verify-ai --demo</code></li>
      <li>Copy the <a href="https://github.com/sasivardhini/fereld/blob/main/examples/ai-release-check/ai-suite.yaml">example suite</a> and change its address and questions.</li>
      <li>{publishHint}</li>
    </ol>
  </div>;
  return <section className="block">
    <p className="quiet hint">Select a result to see why. Questions and answers are not sent to this server.</p>
    <CheckTable checks={data.checks} />
  </section>;
}

export function Overview({ data, token }: { data: Snapshot; token: string }) {
  const { workers, tasks } = data.status;
  const recent = newestFirst(tasks);
  const failed = recent.filter(isFailed);
  const checks = data.checks ?? [];
  const latestChecks = checks.filter((c, i) => checks.findIndex(other => other.suite === c.suite) === i);
  const running = tasks.filter(t => t.status === "RUNNING").length;
  const queued = tasks.filter(t => t.status === "QUEUED").length;
  return <>
    <p className="lead">
      {count(workers.length, "worker")} connected. {count(running, "task")} running, {queued} queued.{" "}
      {failed.length
        ? <span className="failed">{failed.length} of the last {tasks.length} failed.</span>
        : tasks.length > 0 && "No recent failures."}
    </p>
    {failed.length > 0 && <section className="block">
      <h2>Failed</h2>
      <TaskTable tasks={failed.slice(0, 5)} token={token} empty="" reasons />
    </section>}
    {data.checks && <section className="block">
      <h2>AI checks</h2>
      {latestChecks.length ? <CheckTable checks={latestChecks.slice(0, 5)} /> : <p className="quiet">None yet. {publishHint}</p>}
    </section>}
    <section className="block">
      <h2>Workers</h2>
      <WorkerTable workers={workers} />
    </section>
    <section className="block">
      <h2>Latest tasks</h2>
      <TaskTable tasks={recent.slice(0, 10)} token={token} empty={<>Nothing has run yet. Run <code>fereld worker verify</code> to send a test task.</>} />
    </section>
    <section className="block">
      <h2>Control plane</h2>
      {data.leader
        ? <dl>
          <dt>Database</dt><dd>{data.leader.backend}</dd>
          <dt>This node</dt><dd>{data.leader.current_node_id}, {data.leader.is_leader ? "scheduling" : "on standby"}</dd>
        </dl>
        : <p className="quiet">Status could not be loaded.</p>}
    </section>
  </>;
}

export function Tasks({ data, token }: { data: Snapshot; token: string }) {
  const [onlyFailed, setOnlyFailed] = useState(false);
  const { tasks, total_tasks: total } = data.status;
  const shown = newestFirst(onlyFailed ? tasks.filter(isFailed) : tasks);
  return <section className="block">
    <div className="top">
      <p className="quiet">{total > tasks.length ? "Latest " + tasks.length + " of " + total : count(tasks.length, "task")}</p>
      <label><input type="checkbox" checked={onlyFailed} onChange={e => setOnlyFailed(e.target.checked)} /> Only failed</label>
    </div>
    <TaskTable tasks={shown} token={token} empty={onlyFailed ? "None of these tasks failed." : "Nothing has run yet."} />
  </section>;
}

export function Workers({ data }: { data: Snapshot }) {
  return <>
    <section className="block"><WorkerTable workers={data.status.workers} /></section>
    <section className="block">
      <h2>GPUs</h2>
      {data.gpus === null
        ? <p className="quiet">The GPU list could not be loaded.</p>
        : <Table rows={data.gpus.map((gpu, index) => ({ ...gpu, index }))} id={g => String(g.index)} empty="No GPUs registered."
          columns={[
            { title: "GPU", cell: g => g.name },
            { title: "Memory", cell: g => (g.vram_total_mb / 1024).toFixed(1) + " GB", className: "num" },
            { title: "Worker", cell: g => g.worker_id ?? "" },
          ]} />}
    </section>
  </>;
}

type Remove = (kind: "keys" | "apps", id: string, question: string) => void;

export function Apps({ data, remove }: { data: Snapshot; remove: Remove }) {
  return <>
    <section className="block">
      <Table rows={data.status.apps} id={a => a.app_name} empty={<>No apps deployed. Deploy one with <code>fereld deploy app.py</code>.</>}
        columns={[
          { title: "App", cell: a => a.app_name },
          { title: "Endpoints", cell: a => a.endpoints.map(e => <div key={e}><code>{e}</code></div>), className: "wrap" },
          { title: "Schedules", cell: a => a.crons.map(c => <div key={c}>{c}</div>), className: "wrap" },
          { title: "Calls", cell: a => a.total_invocations, className: "num" },
          { title: "", cell: a => <button className="plain" onClick={() => remove("apps", a.app_name, "Stop " + a.app_name + "?")}>Stop</button>, className: "num" },
        ]} />
    </section>
    {data.status.llms.length > 0 && <section className="block">
      <h2>Models</h2>
      <Table rows={data.status.llms} id={m => m.model_id} empty="" columns={[
        { title: "Model", cell: m => m.model_id },
        { title: "Engine", cell: m => m.engine },
        { title: "Context", cell: m => m.context_length, className: "num" },
        { title: "App", cell: m => m.app_name },
      ]} />
    </section>}
    <section className="block">
      <h2>Services you can add</h2>
      <p className="quiet">{data.templates ? data.templates.join(", ") : "The list could not be loaded."}</p>
    </section>
  </>;
}

export function Keys({ data, remove }: { data: Snapshot; remove: Remove }) {
  return <section className="block">
    <Table rows={data.status.api_keys} id={k => k.key_id} empty="No API keys."
      columns={[
        { title: "Name", cell: k => k.name },
        { title: "Role", cell: k => k.role.replace("_", " ") },
        { title: "Created", cell: k => when(k.created_at) },
        { title: "Key ID", cell: k => <code>{k.key_id}</code> },
        {
          title: "", className: "num",
          cell: k => k.key_id !== "key-root" &&
            <button className="plain" onClick={() => remove("keys", k.key_id, "Revoke " + k.name + "? Anything using it stops working.")}>Revoke</button>,
        },
      ]} />
  </section>;
}

export function Usage({ data }: { data: Snapshot }) {
  const { telemetry } = data.status;
  return <>
    <section className="block"><dl>
      <dt>CPU time</dt><dd>{duration(telemetry.total_cpu_seconds ?? 0)}</dd>
      <dt>GPU time</dt><dd>{duration(telemetry.total_gpu_seconds ?? 0)}</dd>
      <dt>Balance</dt><dd>{data.balance === null ? "could not be loaded" : "$" + data.balance.toFixed(2)}</dd>
    </dl></section>
    <section className="block">
      <h2>Latest transactions</h2>
      <Table rows={data.transactions ?? []} id={t => t.transaction_id} empty="No transactions."
        columns={[
          { title: "Date", cell: t => when(t.created_at) },
          { title: "Description", cell: t => t.description, className: "wrap" },
          { title: "Type", cell: t => t.type.toLowerCase() },
          { title: "Amount", cell: t => "$" + t.amount_usd.toFixed(4), className: "num" },
        ]} />
    </section>
  </>;
}

export function Api({ data, token }: { data: Snapshot; token: string }) {
  const [path, setPath] = useState("/v1/cluster/ha/status");
  const [answer, setAnswer] = useState("");

  async function send() {
    const url = new URL(path, location.origin);
    if (url.origin !== location.origin || !["/api/", "/v1/", "/health/"].some(prefix => url.pathname.startsWith(prefix))) {
      setAnswer("Use a path on this server that starts with /api/, /v1/ or /health/.");
      return;
    }
    try {
      const response = await request(url.pathname + url.search, token);
      const text = await response.text();
      let body = text;
      try { body = JSON.stringify(JSON.parse(text), null, 2); } catch { /* not JSON */ }
      setAnswer("HTTP " + response.status + "\n" + body);
    } catch {
      setAnswer("The request failed.");
    }
  }

  return <>
    <section className="block">
      <form className="row" onSubmit={event => { event.preventDefault(); send(); }}>
        <input className="mono" aria-label="Endpoint path" value={path} onChange={e => setPath(e.target.value)} />
        <button>Send GET</button>
      </form>
      {answer && <pre>{answer}</pre>}
    </section>
    <section className="block">
      <h2>Everything in /api/status</h2>
      {Object.entries(data.status).filter(([, value]) => Array.isArray(value)).map(([name, value]) =>
        <details key={name}>
          <summary>{name.replace(/_/g, " ")} <span className="quiet">{(value as unknown[]).length}</span></summary>
          <pre>{JSON.stringify(value, null, 2)}</pre>
        </details>)}
    </section>
  </>;
}
