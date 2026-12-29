export interface Worker {
  worker_id: string;
  hostname: string;
  region: string;
  cpu_count: number;
  ram_gb: number;
  active_tasks: number;
  max_containers: number;
  total_tasks_completed: number;
  sandbox_runtimes: string[];
  last_heartbeat: number;
}

export interface Task {
  task_id: string;
  app_name: string;
  function_name: string;
  image: string;
  status: string;
  worker_id: string | null;
  attempt_count: number;
  created_at: number;
  started_at: number | null;
  completed_at: number | null;
  dead_lettered?: boolean;
}

export interface TaskLogs {
  error: string | null;
  logs: string[];
}

export interface DeployedApp {
  app_name: string;
  endpoints: string[];
  crons: string[];
  total_invocations: number;
}

export interface ApiKey {
  key_id: string;
  name: string;
  role: string;
  created_at: number;
}

export interface Status {
  workers: Worker[];
  tasks: Task[];
  apps: DeployedApp[];
  api_keys: ApiKey[];
  llms: Array<{ model_id: string; app_name: string; engine: string; context_length: number }>;
  telemetry: { total_cpu_seconds?: number; total_gpu_seconds?: number; total_estimated_cost_usd?: number };
  total_tasks: number;
}

export interface Leader {
  backend?: string;
  is_leader?: boolean;
  current_node_id?: string;
}

export interface Gpu {
  name: string;
  vram_total_mb: number;
  worker_id?: string;
}

export interface Transaction {
  transaction_id: string;
  amount_usd: number;
  type: string;
  description: string;
  created_at: number;
}

export interface CheckedCase {
  id: string;
  name: string;
  identity: string;
  passed: boolean;
  diagnosis: { stage: string; reason: string; remediation: string } | null;
  warnings: string[];
}

export interface AiCheck {
  run_id: string;
  created_at: number;
  suite: string;
  release: string | null;
  passed: boolean;
  incomplete: boolean;
  total: number;
  passed_count: number;
  p95_latency_ms: number;
  regressions: number;
  cases: CheckedCase[];
}

export interface Snapshot {
  status: Status;
  // null means the request failed, which is shown differently from an empty list.
  leader: Leader | null;
  gpus: Gpu[] | null;
  checks: AiCheck[] | null;
  templates: string[] | null;
  balance: number | null;
  transactions: Transaction[] | null;
}

export function request(path: string, key: string, init: RequestInit = {}): Promise<Response> {
  return fetch(path, { ...init, headers: { Authorization: "Bearer " + key }, redirect: "error" });
}

async function read(path: string, key: string, signal: AbortSignal) {
  const response = await request(path, key, { signal });
  if (response.status === 401 || response.status === 403) throw new Error("The server rejected this API key.");
  if (!response.ok) throw new Error("The server answered with HTTP " + response.status + ".");
  return response.json();
}

export async function loadSnapshot(key: string, signal: AbortSignal): Promise<Snapshot> {
  const optional = (path: string) => read(path, key, signal).catch(() => null);
  const [status, leader, gpus, templates, wallet, checks] = await Promise.all([
    read("/api/status", key, signal),
    optional("/v1/cluster/ha/status"),
    optional("/v1/gpus"),
    optional("/v1/hosting/templates"),
    optional("/v1/billing/wallet"),
    optional("/v1/ai-checks"),
  ]);
  return {
    status,
    leader,
    gpus: gpus && gpus.devices,
    checks: checks && checks.runs,
    templates: templates && Object.keys(templates.templates),
    balance: wallet && (wallet.wallet?.balance_usd ?? null),
    transactions: wallet && (wallet.recent_transactions),
  };
}

const withoutColours = (text: string) => text.replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, "");

// Errors and logs can hold customer data, so /api/status leaves them out and they are read per task.
export async function loadTaskLogs(taskId: string, key: string, signal: AbortSignal): Promise<TaskLogs> {
  const { error, logs } = await read("/v1/tasks/" + encodeURIComponent(taskId) + "/logs", key, signal);
  return { error: error && withoutColours(error), logs: (logs ?? []).map((line: string) => withoutColours(line).replace(/\n$/, "")) };
}

export function duration(seconds: number): string {
  if (seconds < 1) return Math.round(seconds * 1000) + " ms";
  if (seconds < 60) return seconds.toFixed(1) + " s";
  if (seconds < 3600) return Math.floor(seconds / 60) + " min " + Math.round(seconds % 60) + " s";
  return Math.floor(seconds / 3600) + " h " + Math.floor((seconds % 3600) / 60) + " min";
}

export function when(timestamp: number): string {
  const date = new Date(timestamp * 1000);
  const today = date.toDateString() === new Date().toDateString();
  return today ? date.toLocaleTimeString() : date.toLocaleDateString() + " " + date.toLocaleTimeString();
}
