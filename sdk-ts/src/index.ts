export interface FereldClientOptions {
  baseUrl: string;
  apiKey: string;
}

export interface TaskSubmitRequest {
  app_name: string;
  function_name: string;
  image: string;
  payload_b64: string;
  gpu?: boolean | string;
  priority?: number;
  deadline_seconds?: number;
  idempotency_key?: string;
}

export class FereldClient {
  private readonly baseUrl: string;
  private readonly apiKey: string;

  constructor(options: FereldClientOptions) {
    this.baseUrl = options.baseUrl.replace(/\/+$/, "");
    this.apiKey = options.apiKey;
  }

  private async request<T>(method: string, path: string, body?: unknown): Promise<T> {
    const res = await fetch(`${this.baseUrl}${path}`, {
      method,
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${this.apiKey}`,
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    if (!res.ok) {
      const text = await res.text();
      throw new Error(`Fereld API ${method} ${path} failed (${res.status}): ${text}`);
    }
    return (await res.json()) as T;
  }

  async submitTask(req: TaskSubmitRequest): Promise<Record<string, unknown>> {
    return this.request("POST", "/v1/tasks", req);
  }

  async getTask(taskId: string): Promise<Record<string, unknown>> {
    return this.request("GET", `/v1/tasks/${encodeURIComponent(taskId)}`);
  }

  async createWorkspace(ttlSeconds = 3600): Promise<Record<string, unknown>> {
    return this.request("POST", "/v1/agents/workspaces", { ttl_seconds: ttlSeconds });
  }

  async saveCheckpoint(workspaceId: string, checkpoint: Record<string, unknown>): Promise<Record<string, unknown>> {
    return this.request("POST", `/v1/agents/workspaces/${encodeURIComponent(workspaceId)}/checkpoint`, { checkpoint });
  }

  async requestApproval(actionName: string, payload: Record<string, unknown> = {}, workspaceId?: string): Promise<Record<string, unknown>> {
    return this.request("POST", "/v1/agents/approvals", {
      action_name: actionName,
      payload,
      workspace_id: workspaceId,
    });
  }
}

/** @deprecated Old name, kept for compatibility. Use FereldClient. */
export const OpenModalClient = FereldClient;
/** @deprecated Old name, kept for compatibility. Use FereldClientOptions. */
export type OpenModalClientOptions = FereldClientOptions;
