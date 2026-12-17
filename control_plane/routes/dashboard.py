from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse
import os
from ..auth import require_role
from ..state import state
from ..database import Database
from .dashboard_style import DASHBOARD_CSS

router = APIRouter()

# Status is polled frequently and must not contain execution inputs, resolved
# secrets, serialized results, or debug locals. Use the dedicated task APIs
# for result retrieval and logs.
_TASK_SUMMARY_FIELDS = {
    "task_id", "org_id", "app_name", "function_name", "image", "gpu", "cpu", "memory",
    "status", "worker_id", "region", "sandbox", "retry_count", "attempt_count",
    "worker_recovery_count", "max_worker_recoveries", "concurrency_limit", "created_at",
    "started_at", "completed_at", "fencing_token", "dead_lettered",
}
_ENDPOINT_SUMMARY_FIELDS = {
    "org_id", "app_name", "function_name", "method", "image", "gpu", "auth",
    "is_asgi", "stream", "registered_at", "total_invocations", "timeout",
}
_CRON_SUMMARY_FIELDS = {
    "job_key", "org_id", "app_name", "function_name", "schedule_type", "schedule_expr",
    "image", "gpu", "timeout", "last_run_at", "next_run_at", "total_runs", "is_active",
}

@router.get("/api/status")
async def get_system_status(auth: dict = Depends(require_role("read_only"))):
    org_id = auth.get("org_id", "default-org")
    is_root = bool(auth.get("is_root_admin"))
    cron_jobs = Database.load_cron_jobs(org_id=org_id)
    secrets = Database.list_secrets(org_id=org_id)

    org_endpoints = [
        ep for ep in state.web_endpoints.values()
        if (ep.org_id or "default-org") == org_id
    ]
    org_tasks = [
        t for t in state.tasks.values()
        if (t.org_id or "default-org") == org_id
    ]
    recent_tasks = sorted(org_tasks, key=lambda task: (task.created_at, task.task_id))[-50:]

    apps_map = {}
    for ep in org_endpoints:
        name = ep.app_name
        if name not in apps_map:
            apps_map[name] = {"app_name": name, "endpoints": [], "crons": [], "total_invocations": 0}
        apps_map[name]["endpoints"].append(f"{ep.method} /web/{name}/{ep.function_name}")
        apps_map[name]["total_invocations"] += ep.total_invocations

    for c in cron_jobs:
        name = c["app_name"]
        if name not in apps_map:
            apps_map[name] = {"app_name": name, "endpoints": [], "crons": [], "total_invocations": 0}
        desc = f"every {c['schedule_expr']}s" if c["schedule_type"] == "PERIOD" else f"cron({c['schedule_expr']})"
        apps_map[name]["crons"].append(f"{c['function_name']} ({desc})")

    vol_base = "/tmp/fereld_volumes"
    volumes_list = []
    if os.path.exists(vol_base):
        for vname in os.listdir(vol_base):
            vpath = os.path.join(vol_base, vname)
            if os.path.isdir(vpath):
                owner = Database.get_volume_owner(vname) or "default-org"
                if owner != org_id:
                    continue
                file_count = sum(len(files) for _, _, files in os.walk(vpath))
                volumes_list.append({"name": vname, "file_count": file_count, "path": vpath, "org_id": owner})

    orgs = Database.list_organizations()
    if not is_root:
        orgs = [o for o in orgs if o.get("org_id") == org_id]
    api_keys = Database.list_api_keys(org_id=org_id)
    compute_summary = Database.get_compute_summary(org_id=org_id)
    artifacts = Database.list_artifacts(org_id=org_id)
    workflows = Database.list_workflows(limit=25, org_id=org_id)
    ha_nodes = Database.list_ha_nodes()
    wallet = Database.get_wallet(org_id)
    llms = Database.list_registered_llms(org_id=org_id)
    sandboxes = Database.list_sandboxes(org_id=org_id)
    loras = Database.list_lora_adapters(org_id=org_id)
    domains = Database.list_custom_domains(org_id=org_id)

    return {
        "workers": [w.dict() for w in state.workers.values()],
        "tasks": [task.model_dump(include=_TASK_SUMMARY_FIELDS) for task in recent_tasks],
        "endpoints": [ep.model_dump(include=_ENDPOINT_SUMMARY_FIELDS) for ep in org_endpoints],
        "cron_jobs": [{key: value for key, value in job.items() if key in _CRON_SUMMARY_FIELDS} for job in cron_jobs],
        "secrets": secrets,
        "apps": list(apps_map.values()),
        "volumes": volumes_list,
        "organizations": orgs,
        "api_keys": api_keys,
        "telemetry": compute_summary,
        "artifacts": artifacts,
        "workflows": workflows,
        "ha_nodes": ha_nodes,
        "wallet": wallet,
        "llms": llms,
        "sandboxes": sandboxes,
        "loras": loras,
        "domains": domains,
        "total_workers": len(state.workers),
        "total_tasks": len(org_tasks),
        "total_endpoints": len(org_endpoints),
        "total_cron": len(cron_jobs),
        "total_secrets": len(secrets),
        "total_apps": len(apps_map),
        "total_volumes": len(volumes_list),
        "total_keys": len(api_keys),
        "total_artifacts": len(artifacts),
        "total_workflows": len(workflows),
        "total_llms": len(llms),
        "total_sandboxes": len(sandboxes),
        "total_loras": len(loras),
        "total_domains": len(domains)
    }

@router.get("/", response_class=HTMLResponse)
@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_ui():
    html_content = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Fereld dashboard</title>
    <style>/* FERELD_DASHBOARD_CSS */</style>
</head>
<body class="text-stone-900 min-h-screen">
    <!-- Header -->
    <header class="border-b border-stone-200 bg-white sticky top-0 z-50 px-4 md:px-6 py-4 flex flex-wrap gap-3 items-center justify-between">
        <div class="flex items-center space-x-3">
            <div class="w-8 h-8 rounded-lg bg-stone-900 flex items-center justify-center font-bold text-white">
                F
            </div>
            <div>
                <h1 class="text-lg font-bold tracking-tight text-stone-900 flex items-center gap-2">
                    Fereld <span class="text-xs bg-stone-100 text-stone-900 border border-stone-200 px-2 py-0.5 rounded-full font-mono">Developer preview</span>
                </h1>
                <p class="text-xs text-stone-600">Control plane dashboard</p>
            </div>
        </div>
        <div class="flex items-center space-x-4">
            <div class="flex items-center gap-2 text-xs text-stone-600 border-l border-stone-200 pl-4">
                <span id="auth-indicator" role="status" class="text-amber-700">Locked</span>
                <input id="api-key-input" aria-label="API key" type="password" placeholder="API Key..." class="bg-white border border-stone-200 rounded px-2 py-1 text-xs text-stone-900 font-mono w-32 focus:outline-none focus:border-stone-500">
                <button onclick="saveApiKey()" class="px-2 py-1 bg-stone-900 hover:bg-stone-700 text-white rounded text-xs font-semibold">Unlock</button>
                <button onclick="lockDashboard()" class="px-2 py-1 border border-stone-300 rounded text-xs">Lock</button>
            </div>
        </div>
    </header>

    <main class="max-w-7xl mx-auto p-4 md:p-6 space-y-6">
        <p id="dashboard-message" role="status" class="text-sm text-stone-700">Enter an API key to view cluster data. The key stays in this page until you lock or reload it.</p>
        <div id="dashboard-data" hidden class="space-y-6">
        <nav aria-label="Dashboard sections" class="flex flex-wrap gap-4 text-sm text-stone-700 border-b border-stone-200 pb-3">
            <a class="underline" href="#compute">Compute</a>
            <a class="underline" href="#applications">Applications</a>
            <a class="underline" href="#resources">Resources</a>
            <a class="underline" href="#access">Access</a>
        </nav>
        <section id="compute" aria-labelledby="compute-heading" class="space-y-4">
          <h2 id="compute-heading" class="text-lg font-semibold">Compute</h2>
        <!-- Quick connect banner -->
        <div class="bg-white border border-stone-200 rounded-xl p-5 shadow-none flex flex-col md:flex-row items-start md:items-center justify-between gap-4">
            <div>
                <h3 class="font-semibold text-stone-900 text-sm flex items-center gap-2">
                    <span>Connect a trusted worker</span>
                </h3>
                <p class="text-xs text-stone-600 mt-1">Create a single-use invitation on Machine A, then enroll and verify Machine B. Both machines need Docker and uv, and B needs verified SSH access to A. The invitation expires after five minutes; share it privately. <a class="underline" href="https://github.com/sasivardhini/fereld/blob/main/docs/production-operations.md#join-and-revoke-a-trusted-worker">Full enrollment guide</a>.</p>
            </div>
            <div class="bg-stone-50 border border-stone-200 rounded-lg px-4 py-2 text-xs font-mono text-stone-900 flex items-center gap-3">
                <code>fereld worker invite</code>
                <button onclick="copyInvite(this)" class="text-stone-600 hover:text-stone-900">Copy</button>
            </div>
        </div>

        <details class="border border-stone-200 rounded-lg p-4 bg-white">
            <summary class="font-medium cursor-pointer">Enroll and verify a second machine</summary>
            <ol class="list-decimal ml-5 mt-3 space-y-3 text-sm">
                <li>On Machine A, create the invitation with <code>fereld worker invite</code>.</li>
                <li>On Machine B, replace the SSH destination with your verified Machine A account:
                    <pre class="overflow-x-auto p-2 bg-stone-50 mt-1">fereld worker join --ssh user@machine-a --region remote</pre>
                    Paste the invitation only at the terminal prompt.
                </li>
                <li>On Machine A, verify execution:
                    <pre class="overflow-x-auto p-2 bg-stone-50 mt-1">fereld worker verify --region remote</pre>
                    Expect 144. A registered worker alone does not prove container execution.
                </li>
            </ol>
            <p class="mt-3 text-xs text-stone-600">Use a distinct region for the worker under test. Only enroll hardware you trust with workload code and data.</p>
        </details>
        <!-- Metrics Overview -->
        <div class="grid grid-cols-2 md:grid-cols-6 gap-4">
            <div class="bg-white border border-stone-200 rounded-xl p-4">
                <div class="text-xs font-medium text-stone-600 uppercase tracking-wider">Workers</div>
                <div class="text-2xl font-bold text-stone-900 mt-1" id="stat-workers">&mdash;</div>
                <div class="text-xs text-stone-500 mt-1">Active nodes</div>
            </div>
            <div class="bg-white border border-stone-200 rounded-xl p-4">
                <div class="text-xs font-medium text-stone-600 uppercase tracking-wider">SDK apps</div>
                <div class="text-2xl font-bold text-stone-900 mt-1" id="stat-apps">&mdash;</div>
                <div class="text-xs text-stone-500 mt-1">Apps with registered endpoints or jobs</div>
            </div>
            <div class="bg-white border border-stone-200 rounded-xl p-4">
                <div class="text-xs font-medium text-stone-600 uppercase tracking-wider">Webhooks & ASGI</div>
                <div class="text-2xl font-bold text-stone-900 mt-1" id="stat-endpoints">&mdash;</div>
                <div class="text-xs text-stone-500 mt-1">Registered endpoints</div>
            </div>
            <div class="bg-white border border-stone-200 rounded-xl p-4">
                <div class="text-xs font-medium text-stone-600 uppercase tracking-wider">Crons</div>
                <div class="text-2xl font-bold text-stone-900 mt-1" id="stat-cron">&mdash;</div>
                <div class="text-xs text-stone-500 mt-1">Background jobs</div>
            </div>
            <div class="bg-white border border-stone-200 rounded-xl p-4">
                <div class="text-xs font-medium text-stone-600 uppercase tracking-wider">Volumes</div>
                <div class="text-2xl font-bold text-stone-900 mt-1" id="stat-volumes">&mdash;</div>
                <div class="text-xs text-stone-500 mt-1">Local volumes discovered</div>
            </div>
            <div class="bg-white border border-stone-200 rounded-xl p-4">
                <div class="text-xs font-medium text-stone-600 uppercase tracking-wider">Tracked tasks</div>
                <div class="text-2xl font-bold text-stone-900 mt-1" id="stat-total">&mdash;</div>
                <div class="text-xs text-stone-500 mt-1">Tasks tracked by this control plane</div>
            </div>
        </div>

        <!-- Active Worker Nodes Table -->
        <div class="bg-white border border-stone-200 rounded-xl overflow-hidden shadow-none">
            <div class="px-5 py-4 border-b border-stone-200 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-stone-900 flex items-center gap-2">
                    Workers
                </h2>
                <span id="worker-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-stone-100 text-stone-700">&mdash;</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-stone-50 text-stone-600 uppercase text-[10px] tracking-wider border-b border-stone-200">
                        <tr>
                            <th class="px-5 py-3 font-medium">Worker ID</th>
                            <th class="px-5 py-3 font-medium">Hostname</th>
                            <th class="px-5 py-3 font-medium">Hardware (CPUs / RAM)</th>
                            <th class="px-5 py-3 font-medium">GPUs</th>
                            <th class="px-5 py-3 font-medium">Region</th>
                            <th class="px-5 py-3 font-medium">Active Tasks</th>
                            <th class="px-5 py-3 font-medium">Completed tasks</th>
                            <th class="px-5 py-3 font-medium">Status</th>
                        </tr>
                    </thead>
                    <tbody id="workers-tbody" class="divide-y divide-slate-800/40">
                        <tr>
                            <td colspan="8" class="px-5 py-6 text-center text-stone-500">
                                No worker nodes connected. Start a worker with fereld worker join.
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Recent Task Executions Table -->
        <div class="bg-white border border-stone-200 rounded-xl overflow-hidden shadow-none">
            <div class="px-5 py-4 border-b border-stone-200 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-stone-900 flex items-center gap-2">
                    Recent tasks (up to 50)
                </h2>
                <span id="task-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-stone-100 text-stone-700">&mdash;</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-stone-50 text-stone-600 uppercase text-[10px] tracking-wider border-b border-stone-200">
                        <tr>
                            <th class="px-5 py-3 font-medium">Task ID</th>
                            <th class="px-5 py-3 font-medium">App / Function</th>
                            <th class="px-5 py-3 font-medium">Container Image</th>
                            <th class="px-5 py-3 font-medium">GPU Req</th>
                            <th class="px-5 py-3 font-medium">Status</th>
                            <th class="px-5 py-3 font-medium">Worker</th>
                            <th class="px-5 py-3 font-medium">Duration</th>
                        </tr>
                    </thead>
                    <tbody id="tasks-tbody" class="divide-y divide-slate-800/40 font-mono">
                        <tr>
                            <td colspan="7" class="px-5 py-6 text-center text-stone-500 font-sans">
                                No functions executed yet. Run one of the scripts in examples/.
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>
        <!-- Compute Telemetry -->
        <div class="grid grid-cols-1 md:grid-cols-3 gap-4">
            <div class="bg-white border border-stone-200 rounded-xl p-5 shadow-none">
                <div class="flex items-center justify-between">
                    <span class="text-xs uppercase font-medium text-stone-900">Recent tasks</span>
                    
                </div>
                <div class="text-3xl font-extrabold text-stone-900 mt-2" id="stat-recorded-tasks">&mdash;</div>
                <div class="text-xs text-stone-600 mt-1">Tasks returned by the status endpoint (up to 50)</div>
            </div>
            <div class="bg-white border border-stone-200 rounded-xl p-5 shadow-none">
                <div class="text-xs uppercase font-medium text-stone-600">CPU Compute Consumed</div>
                <div class="text-3xl font-extrabold text-stone-900 mt-2" id="stat-cpu-time">&mdash;</div>
                <div class="text-xs text-stone-500 mt-1">Cumulative CPU seconds recorded</div>
            </div>
            <div class="bg-white border border-stone-200 rounded-xl p-5 shadow-none">
                <div class="text-xs uppercase font-medium text-stone-600">GPU Hardware Runtime</div>
                <div class="text-3xl font-extrabold text-stone-900 mt-2" id="stat-gpu-time">&mdash;</div>
                <div class="text-xs text-stone-500 mt-1">Cumulative GPU seconds recorded</div>
            </div>
        </div>

        <!-- In-Browser Interactive Web Shell -->
        <div class="bg-white border border-stone-200 rounded-xl overflow-hidden shadow-none">
            <div class="px-5 py-4 border-b border-stone-200 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-stone-900 flex items-center gap-2">
                    Worker shell (preview)
                </h2>
                <div class="flex items-center gap-2">
                    <span id="shell-status-badge" role="status" class="text-xs px-2 py-0.5 rounded-full bg-stone-100 text-stone-700 font-mono">Disconnected</span>
                    <button onclick="connectShellSocket(true)" class="text-[11px] px-2.5 py-0.5 rounded bg-stone-100 hover:bg-stone-200 text-stone-700 border border-stone-200">Connect</button>
                </div>
            </div>
            <div class="p-5 space-y-3 bg-stone-50">
                <div id="shell-output" class="w-full h-40 bg-white text-stone-700 font-mono text-xs p-4 rounded-lg overflow-y-auto border border-stone-200">
                    <span class="text-emerald-700 font-bold">Fereld Shell Developer preview</span><br>
                    Connect to an available trusted worker before entering commands.
                </div>
                <div class="flex gap-2">
                    <input id="shell-input" aria-label="Shell command" type="text" placeholder="Enter a command"
                           class="flex-1 bg-white border border-stone-200 text-xs text-stone-900 font-mono rounded-lg px-4 py-2 focus:outline-none focus:border-stone-500"
                           onkeydown="if(event.key === 'Enter') runShellCommand();">
                    <button onclick="runShellCommand()" class="px-4 py-2 bg-stone-900 hover:bg-stone-700 text-white text-xs font-semibold rounded-lg">Execute</button>
                </div>
            </div>
        </div>

        </section>
        <section id="applications" aria-labelledby="applications-heading" class="space-y-4">
          <h2 id="applications-heading" class="text-lg font-semibold">Applications</h2>
        <!-- Deployed Applications Table with Stop Button -->
        <div class="bg-white border border-stone-200 rounded-xl overflow-hidden shadow-none">
            <div class="px-5 py-4 border-b border-stone-200 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-stone-900 flex items-center gap-2">
                    SDK applications
                </h2>
                <span id="apps-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-stone-100 text-stone-700">&mdash;</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-stone-50 text-stone-600 uppercase text-[10px] tracking-wider border-b border-stone-200">
                        <tr>
                            <th class="px-5 py-3 font-medium">App Name</th>
                            <th class="px-5 py-3 font-medium">Endpoints</th>
                            <th class="px-5 py-3 font-medium">Crons</th>
                            <th class="px-5 py-3 font-medium">Invocations</th>
                            <th class="px-5 py-3 font-medium text-right">Actions</th>
                        </tr>
                    </thead>
                    <tbody id="apps-tbody" class="divide-y divide-slate-800/40">
                        <tr>
                            <td colspan="5" class="px-5 py-6 text-center text-stone-500 font-sans">
                                No SDK apps with registered endpoints or scheduled jobs.
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Webhooks / Endpoints Table -->
        <div class="bg-white border border-stone-200 rounded-xl overflow-hidden shadow-none">
            <div class="px-5 py-4 border-b border-stone-200 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-stone-900 flex items-center gap-2">
                    Web endpoints
                </h2>
                <span id="endpoint-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-stone-100 text-stone-700">&mdash;</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-stone-50 text-stone-600 uppercase text-[10px] tracking-wider border-b border-stone-200">
                        <tr>
                            <th class="px-5 py-3 font-medium">Type / Method</th>
                            <th class="px-5 py-3 font-medium">Endpoint URL</th>
                            <th class="px-5 py-3 font-medium">Function</th>
                            <th class="px-5 py-3 font-medium">Container Image</th>
                            <th class="px-5 py-3 font-medium">GPU</th>
                            <th class="px-5 py-3 font-medium">Invocations</th>
                        </tr>
                    </thead>
                    <tbody id="endpoints-tbody" class="divide-y divide-slate-800/40">
                        <tr>
                            <td colspan="6" class="px-5 py-6 text-center text-stone-500">
                                No web endpoints registered yet. Use <code>@app.web_endpoint()</code> or <code>@fereld.asgi_app()</code>
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Scheduled Cron Jobs Table -->
        <div class="bg-white border border-stone-200 rounded-xl overflow-hidden shadow-none">
            <div class="px-5 py-4 border-b border-stone-200 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-stone-900 flex items-center gap-2">
                    Scheduled jobs
                </h2>
                <span id="cron-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-stone-100 text-stone-700">&mdash;</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-stone-50 text-stone-600 uppercase text-[10px] tracking-wider border-b border-stone-200">
                        <tr>
                            <th class="px-5 py-3 font-medium">Job Key</th>
                            <th class="px-5 py-3 font-medium">Schedule</th>
                            <th class="px-5 py-3 font-medium">Container Image</th>
                            <th class="px-5 py-3 font-medium">Total Runs</th>
                            <th class="px-5 py-3 font-medium">Last Run</th>
                            <th class="px-5 py-3 font-medium">Next Run In</th>
                            <th class="px-5 py-3 font-medium">Status</th>
                        </tr>
                    </thead>
                    <tbody id="cron-tbody" class="divide-y divide-slate-800/40">
                        <tr>
                            <td colspan="7" class="px-5 py-6 text-center text-stone-500">
                                No scheduled jobs registered yet. Use <code>@app.function(schedule=fereld.Period(...))</code>
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- DAG Workflows Section -->
        <div class="bg-white border border-stone-200 rounded-xl overflow-hidden shadow-none">
            <div class="px-5 py-4 border-b border-stone-200 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-stone-900 flex items-center gap-2">
                    Recent workflows
                </h2>
                <span id="workflows-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-stone-100 text-stone-700">&mdash;</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-stone-50 text-stone-600 uppercase text-[10px] tracking-wider border-b border-stone-200">
                        <tr>
                            <th class="px-5 py-3 font-medium">Workflow ID</th>
                            <th class="px-5 py-3 font-medium">Name</th>
                            <th class="px-5 py-3 font-medium">Steps</th>
                            <th class="px-5 py-3 font-medium">Status</th>
                        </tr>
                    </thead>
                    <tbody id="workflows-tbody" class="divide-y divide-slate-800/40 font-mono">
                        <tr>
                            <td colspan="4" class="px-5 py-6 text-center text-stone-500 font-sans">
                                No workflows executed yet. Use <code>@app.workflow()</code>
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Custom Vanity Domains & TLS Table -->
        <div class="bg-white border border-stone-200 rounded-xl overflow-hidden shadow-none">
            <div class="px-5 py-4 border-b border-stone-200 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-stone-900 flex items-center gap-2">
                    Domain mappings
                </h2>
                <span id="domains-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-stone-100 text-stone-700">&mdash;</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-stone-50 text-stone-600 uppercase text-[10px] tracking-wider border-b border-stone-200">
                        <tr>
                            <th class="px-5 py-3 font-medium">Custom Domain</th>
                            <th class="px-5 py-3 font-medium">Mapped Endpoint</th>
                            <th class="px-5 py-3 font-medium">Recorded certificate status</th>
                        </tr>
                    </thead>
                    <tbody id="domains-tbody" class="divide-y divide-slate-800/40 font-mono">
                        <tr>
                            <td colspan="3" class="px-5 py-6 text-center text-stone-500 font-sans">
                                No custom domains configured yet. Add one with <code>fereld domain add</code>.
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        </section>
        <section id="resources" aria-labelledby="resources-heading" class="space-y-4">
          <h2 id="resources-heading" class="text-lg font-semibold">Resources</h2>
        <!-- Persistent Volumes Browser Table -->
        <div class="bg-white border border-stone-200 rounded-xl overflow-hidden shadow-none">
            <div class="px-5 py-4 border-b border-stone-200 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-stone-900 flex items-center gap-2">
                    Local volumes
                </h2>
                <span id="volumes-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-stone-100 text-stone-700">&mdash;</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-stone-50 text-stone-600 uppercase text-[10px] tracking-wider border-b border-stone-200">
                        <tr>
                            <th class="px-5 py-3 font-medium">Volume Name</th>
                            <th class="px-5 py-3 font-medium">Files Stored</th>
                            <th class="px-5 py-3 font-medium">Storage Location</th>
                            <th class="px-5 py-3 font-medium text-right">CLI Access</th>
                        </tr>
                    </thead>
                    <tbody id="volumes-tbody" class="divide-y divide-slate-800/40">
                        <tr>
                            <td colspan="4" class="px-5 py-6 text-center text-stone-500 font-sans">
                                No volumes found yet. Use <code>fereld.Volume.persisted('name')</code>
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Content-Addressable Model Artifacts Registry -->
        <div class="bg-white border border-stone-200 rounded-xl overflow-hidden shadow-none">
            <div class="px-5 py-4 border-b border-stone-200 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-stone-900 flex items-center gap-2">
                    Model artifacts
                </h2>
                <span id="artifacts-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-stone-100 text-stone-700">&mdash;</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-stone-50 text-stone-600 uppercase text-[10px] tracking-wider border-b border-stone-200">
                        <tr>
                            <th class="px-5 py-3 font-medium">Artifact Name</th>
                            <th class="px-5 py-3 font-medium">Version</th>
                            <th class="px-5 py-3 font-medium">Total Size</th>
                            <th class="px-5 py-3 font-medium">Created</th>
                            <th class="px-5 py-3 font-medium text-right">CLI Download</th>
                        </tr>
                    </thead>
                    <tbody id="artifacts-tbody" class="divide-y divide-slate-800/40 font-mono">
                        <tr>
                            <td colspan="5" class="px-5 py-6 text-center text-stone-500 font-sans">
                                No model artifacts registered yet. Upload weights with <code>fereld.Artifact("name").upload_file(...)</code>
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Programmatic Sandboxes Table -->
        <div class="bg-white border border-stone-200 rounded-xl overflow-hidden shadow-none">
            <div class="px-5 py-4 border-b border-stone-200 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-stone-900 flex items-center gap-2">
                    Sandboxes
                </h2>
                <span id="sandboxes-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-stone-100 text-stone-700">&mdash;</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-stone-50 text-stone-600 uppercase text-[10px] tracking-wider border-b border-stone-200">
                        <tr>
                            <th class="px-5 py-3 font-medium">Sandbox ID</th>
                            <th class="px-5 py-3 font-medium">App Name</th>
                            <th class="px-5 py-3 font-medium">Image</th>
                            <th class="px-5 py-3 font-medium">Status</th>
                            <th class="px-5 py-3 font-medium">Worker</th>
                        </tr>
                    </thead>
                    <tbody id="sandboxes-tbody" class="divide-y divide-slate-800/40 font-mono">
                        <tr>
                            <td colspan="5" class="px-5 py-6 text-center text-stone-500 font-sans">
                                No sandbox records. Create one with <code>fereld.Sandbox.create()</code>.
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Dynamic LoRA Adapters Table -->
        <div class="bg-white border border-stone-200 rounded-xl overflow-hidden shadow-none">
            <div class="px-5 py-4 border-b border-stone-200 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-stone-900 flex items-center gap-2">
                    LoRA adapters
                </h2>
                <span id="lora-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-stone-100 text-stone-700">&mdash;</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-stone-50 text-stone-600 uppercase text-[10px] tracking-wider border-b border-stone-200">
                        <tr>
                            <th class="px-5 py-3 font-medium">Adapter ID</th>
                            <th class="px-5 py-3 font-medium">Base Model</th>
                            <th class="px-5 py-3 font-medium">App Name</th>
                            <th class="px-5 py-3 font-medium">Path / Config</th>
                        </tr>
                    </thead>
                    <tbody id="lora-tbody" class="divide-y divide-slate-800/40 font-mono">
                        <tr>
                            <td colspan="4" class="px-5 py-6 text-center text-stone-500 font-sans">
                                No LoRA adapters registered. Define one with <code>@app.lora(base_model=...)</code>.
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        </section>
        <section id="access" aria-labelledby="access-heading" class="space-y-4">
          <h2 id="access-heading" class="text-lg font-semibold">Access</h2>
        <!-- Organizations & API Keys RBAC Section -->
        <div class="bg-white border border-stone-200 rounded-xl overflow-hidden shadow-none">
            <div class="px-5 py-4 border-b border-stone-200 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-stone-900 flex items-center gap-2">
                    API keys
                </h2>
                <span id="keys-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-stone-100 text-stone-700">&mdash;</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-stone-50 text-stone-600 uppercase text-[10px] tracking-wider border-b border-stone-200">
                        <tr>
                            <th class="px-5 py-3 font-medium">Key Name</th>
                            <th class="px-5 py-3 font-medium">Organization</th>
                            <th class="px-5 py-3 font-medium">Role</th>
                            <th class="px-5 py-3 font-medium">Token</th>
                            <th class="px-5 py-3 font-medium text-right">Actions</th>
                        </tr>
                    </thead>
                    <tbody id="keys-tbody" class="divide-y divide-slate-800/40">
                        <tr><td colspan="5" class="px-5 py-6 text-center text-stone-500 font-sans">No keys found.</td></tr>
                    </tbody>
                </table>
            </div>
        </div>

        </section>
        </div>
    </main>

    <script>
      // Remove credentials left by older dashboard versions.
      try { localStorage.removeItem('fereld_api_key'); } catch (_) {}
      let dashboardKey = '';
      let refreshGeneration = 0;
      let refreshPending = false;

      function getApiKey() { return dashboardKey; }

      function showUnavailable(message) {
        document.getElementById('dashboard-data').hidden = true;
        document.getElementById('dashboard-message').hidden = false;
        document.getElementById('dashboard-message').textContent = message;
      }

      function disconnectShell() {
        const ws = shellSocket;
        shellSocket = null;
        if (ws) ws.close();
        document.getElementById('shell-output').textContent = 'Connect to an available trusted worker before entering commands.';
        document.getElementById('shell-input').value = '';
        setShellStatus('Disconnected', false);
      }

      function lockDashboard() {
        dashboardKey = '';
        refreshGeneration++;
        refreshPending = false;
        disconnectShell();
        const data = document.getElementById('dashboard-data');
        data.querySelectorAll('tbody').forEach(table => table.replaceChildren());
        data.querySelectorAll('[id^="stat-"], [id$="-count-badge"]').forEach(el => { el.textContent = '—'; });
        document.getElementById('auth-indicator').textContent = 'Locked';
        document.getElementById('auth-indicator').className = 'text-amber-700';
        document.getElementById('api-key-input').value = '';
        showUnavailable('Enter an API key to view cluster data.');
      }

      async function copyInvite(button) {
        try {
          await navigator.clipboard.writeText('fereld worker invite');
          button.textContent = 'Copied';
        } catch (error) {
          button.textContent = 'Copy failed';
        }
      }

      function saveApiKey() {
        const val = document.getElementById('api-key-input').value.trim();
        if (val) {
          lockDashboard();
          dashboardKey = val;
          document.getElementById('auth-indicator').textContent = 'Checking key';
          showUnavailable('Loading cluster data…');
          refresh();
        }
      }

      function authHeaders() {
        const k = getApiKey();
        return k ? { 'Authorization': `Bearer ${k}` } : {};
      }

      async function stopApp(appName) {
        if (!confirm(`Are you sure you want to stop and undeploy '${appName}'?`)) return;
        try {
          const res = await fetch(`/v1/apps/${encodeURIComponent(appName)}`, {
            method: 'DELETE',
            headers: authHeaders()
          });
          const data = await res.json();
          if (!res.ok) {
            alert(`Error: ${data.detail || res.statusText}`);
            return;
          }
          alert(`App '${appName}' stopped.`);
          refresh();
        } catch (e) {
          alert('Failed to stop app: ' + e);
        }
      }

      async function revokeKey(keyId) {
        if (!confirm(`Revoke API key '${keyId}'?`)) return;
        try {
          const res = await fetch(`/v1/keys/${encodeURIComponent(keyId)}`, {
            method: 'DELETE',
            headers: authHeaders()
          });
          if (!res.ok) {
            const data = await res.json();
            alert(`Error: ${data.detail || res.statusText}`);
            return;
          }
          alert('API key revoked.');
          refresh();
        } catch (e) {
          alert('Failed to revoke key: ' + e);
        }
      }

      async function refresh() {
        if (!getApiKey() || refreshPending) return;
        const generation = refreshGeneration;
        refreshPending = true;
        const authInd = document.getElementById('auth-indicator');
        try {
          const res = await fetch('/api/status', { headers: authHeaders(), cache: 'no-store' });
          if (generation !== refreshGeneration) return;
          if (!res.ok) {
            if (res.status === 401 || res.status === 403) {
              lockDashboard();
              showUnavailable('Access denied. Check your API key and permissions.');
            } else {
              authInd.className = 'text-amber-700';
              authInd.innerText = 'Unavailable';
              showUnavailable(`Status unavailable (HTTP ${res.status}). Retrying…`);
            }
            return;
          }
          const data = await res.json();
          if (generation !== refreshGeneration) return;

          // Stats
          document.getElementById('stat-workers').innerText = data.workers.length;
          document.getElementById('stat-apps').innerText = (data.apps || []).length;
          document.getElementById('stat-endpoints').innerText = (data.endpoints || []).length;
          document.getElementById('stat-cron').innerText = (data.cron_jobs || []).length;
          document.getElementById('stat-volumes').innerText = (data.volumes || []).length;
          document.getElementById('stat-total').innerText = data.total_tasks ?? data.tasks.length;

          document.getElementById('worker-count-badge').innerText = `${data.workers.length} nodes`;
          document.getElementById('apps-count-badge').innerText = `${(data.apps || []).length} apps`;
          document.getElementById('task-count-badge').innerText = `${data.tasks.length} tasks`;
          document.getElementById('endpoint-count-badge').innerText = `${(data.endpoints || []).length} registered`;
          document.getElementById('cron-count-badge').innerText = `${(data.cron_jobs || []).length} jobs`;
          document.getElementById('volumes-count-badge').innerText = `${(data.volumes || []).length} volumes`;

          // Telemetry
          if (data.telemetry) {
            const rtEl = document.getElementById('stat-recorded-tasks');
            if (rtEl) rtEl.innerText = String((data.tasks || []).length);
            document.getElementById('stat-cpu-time').innerText = `${(data.telemetry.total_cpu_seconds || 0).toFixed(1)}s`;
            document.getElementById('stat-gpu-time').innerText = `${(data.telemetry.total_gpu_seconds || 0).toFixed(1)}s`;
          }

          // Keys Table
          document.getElementById('keys-count-badge').innerText = `${(data.api_keys || []).length} keys`;
          const keysBody = document.getElementById('keys-tbody');
          if (!data.api_keys || data.api_keys.length === 0) {
            keysBody.innerHTML = '<tr><td colspan="5" class="px-5 py-6 text-center text-stone-500 font-sans">No API keys registered.</td></tr>';
          } else {
            keysBody.innerHTML = data.api_keys.map(k => {
              let roleBadge = `<span class="px-2 py-0.5 rounded text-[10px] bg-stone-100 text-stone-700">${escapeHtml(k.role || 'Unknown')}</span>`;
              if (k.role === 'admin') roleBadge = '<span class="px-2 py-0.5 rounded text-[10px] bg-emerald-50 text-emerald-700 border border-emerald-200">admin</span>';
              if (k.role === 'read_only') roleBadge = '<span class="px-2 py-0.5 rounded text-[10px] bg-amber-50 text-amber-700 border border-amber-200">read_only</span>';
              return `
                <tr class="hover:bg-stone-50">
                  <td class="px-5 py-3 font-semibold text-stone-900 font-sans">${escapeHtml(k.name)}</td>
                  <td class="px-5 py-3 font-mono text-stone-900">${escapeHtml(k.org_id)}</td>
                  <td class="px-5 py-3 font-sans">${roleBadge}</td>
                  <td class="px-5 py-3 font-mono text-stone-600">${escapeHtml(k.token_masked)}</td>
                  <td class="px-5 py-3 text-right">
                    ${k.key_id === 'key-root' ? '<span class="text-stone-400 text-[11px]">Protected</span>' : `<button data-revoke-key="${escapeHtml(k.key_id)}" class="px-2 py-0.5 text-[11px] rounded bg-rose-50 text-rose-700 border border-rose-200 hover:bg-rose-100">Revoke</button>`}
                  </td>
                </tr>
              `;
            }).join('');
          }

          // Apps table
          const appsBody = document.getElementById('apps-tbody');
          if (!data.apps || data.apps.length === 0) {
            appsBody.innerHTML = '<tr><td colspan="5" class="px-5 py-6 text-center text-stone-500 font-sans">No apps deployed yet. Run <code>fereld deploy script.py</code></td></tr>';
          } else {
            appsBody.innerHTML = data.apps.map(a => `
              <tr class="hover:bg-stone-50">
                <td class="px-5 py-3 font-bold text-stone-900 font-sans flex items-center gap-2">
                  ${escapeHtml(a.app_name)}
                </td>
                <td class="px-5 py-3 font-mono text-[11px] text-stone-900">${escapeHtml((a.endpoints || []).join(', ') || 'None')}</td>
                <td class="px-5 py-3 font-sans text-stone-900">${escapeHtml((a.crons || []).join(', ') || 'None')}</td>
                <td class="px-5 py-3 text-stone-900 font-semibold font-mono">${escapeHtml(a.total_invocations)}</td>
                <td class="px-5 py-3 text-right">
                  <button data-stop-app="${escapeHtml(a.app_name)}" class="px-2.5 py-1 text-[11px] font-sans font-medium rounded-md bg-rose-50 text-rose-700 border border-rose-200 hover:bg-rose-100 transition-colors">
                    Stop App
                  </button>
                </td>
              </tr>
            `).join('');
          }

          // Volumes table
          const volBody = document.getElementById('volumes-tbody');
          if (!data.volumes || data.volumes.length === 0) {
            volBody.innerHTML = '<tr><td colspan="4" class="px-5 py-6 text-center text-stone-500 font-sans">No persistent volumes mounted yet. Use <code>fereld.Volume.persisted("name")</code></td></tr>';
          } else {
            volBody.innerHTML = data.volumes.map(v => `
              <tr class="hover:bg-stone-50">
                <td class="px-5 py-3 font-semibold font-sans text-stone-900">${escapeHtml(v.name)}</td>
                <td class="px-5 py-3 font-mono text-stone-700">${escapeHtml(v.file_count)} file(s)</td>
                <td class="px-5 py-3 font-mono text-stone-600 text-[11px]">${escapeHtml(v.path)}</td>
                <td class="px-5 py-3 text-right font-mono text-[11px] text-stone-600">
                  <code>fereld volume ls ${escapeHtml(v.name)}</code>
                </td>
              </tr>
            `).join('');
          }

          // Cron table
          const cronBody = document.getElementById('cron-tbody');
          if (!data.cron_jobs || data.cron_jobs.length === 0) {
            cronBody.innerHTML = '<tr><td colspan="7" class="px-5 py-6 text-center text-stone-500 font-sans">No scheduled jobs registered yet. Use <code>@app.function(schedule=fereld.Period(...))</code></td></tr>';
          } else {
            cronBody.innerHTML = data.cron_jobs.map(j => {
              const now = Date.now() / 1000;
              const remaining = Math.max(0, j.next_run_at - now).toFixed(0);
              const lastRun = j.last_run_at ? new Date(j.last_run_at * 1000).toLocaleTimeString() : 'Never';
              const sched = j.schedule_type === 'PERIOD' ? `Every ${j.schedule_expr}s` : `Cron (${j.schedule_expr})`;
              return `
                <tr class="hover:bg-stone-50">
                  <td class="px-5 py-3 font-semibold text-stone-900 font-sans">${escapeHtml(j.job_key)}</td>
                  <td class="px-5 py-3 text-stone-900 font-mono">${escapeHtml(sched)}</td>
                  <td class="px-5 py-3 text-stone-600 font-mono text-[11px]">${escapeHtml(j.image)}</td>
                  <td class="px-5 py-3 text-stone-900 font-semibold font-mono">${escapeHtml(j.total_runs)}</td>
                  <td class="px-5 py-3 text-stone-700 font-sans">${escapeHtml(lastRun)}</td>
                  <td class="px-5 py-3 text-stone-900 font-mono">${escapeHtml(remaining)}s</td>
                  <td class="px-5 py-3 font-sans">
                    <span class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded text-[11px] font-medium bg-emerald-50 text-emerald-700 border border-emerald-200">Registered</span>
                  </td>
                </tr>
              `;
            }).join('');
          }

          // Endpoints table
          const epBody = document.getElementById('endpoints-tbody');
          if (!data.endpoints || data.endpoints.length === 0) {
            epBody.innerHTML = '<tr><td colspan="6" class="px-5 py-6 text-center text-stone-500 font-sans">No web endpoints registered yet. Use <code>@app.web_endpoint()</code></td></tr>';
          } else {
            epBody.innerHTML = data.endpoints.map(ep => `
              <tr class="hover:bg-stone-50">
                <td class="px-5 py-3 font-semibold font-mono text-stone-900">
                  ${ep.is_asgi ? '<span class="px-1.5 py-0.5 rounded bg-stone-100 text-stone-900 border border-stone-200 text-[10px] mr-1.5 font-sans font-normal">ASGI</span>' : ''}${escapeHtml(ep.method)}${ep.auth ? '<span class="px-1.5 py-0.5 rounded bg-amber-50 text-amber-700 border border-amber-200 text-[10px] ml-1.5 font-sans font-normal">Auth</span>' : ''}
                </td>
                <td class="px-5 py-3 font-mono text-stone-900 hover:underline">
                  <a href="/web/${encodeURIComponent(ep.app_name)}/${encodeURIComponent(ep.function_name)}" target="_blank" rel="noopener noreferrer">/web/${escapeHtml(ep.app_name)}/${escapeHtml(ep.function_name)}</a>
                </td>
                <td class="px-5 py-3 font-medium text-stone-900">${escapeHtml(ep.app_name)} / ${escapeHtml(ep.function_name)}()</td>
                <td class="px-5 py-3 text-stone-600 font-mono text-[11px]">${escapeHtml(ep.image)}</td>
                <td class="px-5 py-3 text-xs">${ep.gpu ? 'Yes' : 'No'}</td>
                <td class="px-5 py-3 text-stone-900 font-semibold font-mono">${escapeHtml(ep.total_invocations)}</td>
              </tr>
            `).join('');
          }

          // Workers table
          const wBody = document.getElementById('workers-tbody');
          if (data.workers.length === 0) {
            wBody.innerHTML = '<tr><td colspan="8" class="px-5 py-6 text-center text-stone-500 font-sans">No workers connected. Create an invitation with <code>fereld worker invite</code>.</td></tr>';
          } else {
            wBody.innerHTML = data.workers.map(w => `
              <tr class="hover:bg-stone-50">
                <td class="px-5 py-3 font-mono text-stone-900 font-semibold">${escapeHtml(w.worker_id.substring(0, 8))}</td>
                <td class="px-5 py-3 text-stone-700 font-medium font-sans">${escapeHtml(w.hostname)}</td>
                <td class="px-5 py-3 text-stone-600 font-sans">${escapeHtml(w.cpu_count)} vCPUs • ${escapeHtml(w.ram_gb.toFixed(1))} GB RAM</td>
                <td class="px-5 py-3 text-stone-700 font-sans">
                  ${w.gpus && w.gpus.length > 0
                    ? `<span class="px-2 py-0.5 rounded bg-stone-100 text-stone-900 border border-stone-200 font-medium">${escapeHtml(w.gpus.length)}x ${escapeHtml(w.gpus[0].name || 'GPU')}</span>`
                    : '<span class="text-stone-500">None (CPU only)</span>'}
                </td>
                <td class="px-5 py-3 font-sans">
                  <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-stone-100 text-stone-900 border border-stone-200 text-[11px] font-mono">
                    ${escapeHtml(w.region || 'Unknown')}
                  </span>
                </td>
                <td class="px-5 py-3 text-stone-900 font-semibold">${escapeHtml(w.active_tasks)}</td>
                <td class="px-5 py-3 text-stone-600">${escapeHtml(w.total_tasks_completed)}</td>
                <td class="px-5 py-3 font-sans">
                  <span class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded text-[11px] font-medium bg-emerald-50 text-emerald-700 border border-emerald-200">
                    <span class="w-1.5 h-1.5 rounded-full bg-emerald-600"></span> Online
                  </span>
                </td>
              </tr>
            `).join('');
          }

          // Tasks table
          const tBody = document.getElementById('tasks-tbody');
          if (data.tasks.length === 0) {
            tBody.innerHTML = '<tr><td colspan="7" class="px-5 py-6 text-center text-stone-500 font-sans">No functions executed yet. Run one of the scripts in examples/.</td></tr>';
          } else {
            tBody.innerHTML = data.tasks.slice().reverse().map(t => {
              let statusBadge = `<span class="text-stone-600">${escapeHtml(t.status || 'Unknown')}</span>`;
              if (t.status === 'RUNNING') statusBadge = '<span class="text-amber-700 font-semibold">RUNNING</span>';
              if (t.status === 'COMPLETED') statusBadge = '<span class="text-emerald-700 font-semibold">COMPLETED</span>';
              if (t.status === 'FAILED') statusBadge = '<span class="text-rose-700 font-semibold">FAILED</span>';

              let duration = '-';
              if (t.started_at && t.completed_at) {
                duration = (t.completed_at - t.started_at).toFixed(2) + 's';
              } else if (t.started_at) {
                duration = (Date.now()/1000 - t.started_at).toFixed(1) + 's';
              }

              return `
                <tr class="hover:bg-stone-50">
                  <td class="px-5 py-3 text-stone-700">
                    ${escapeHtml(t.task_id.substring(0, 8))}
                    ${t.retry_count > 0 ? `<span class="text-[10px] px-1 py-0.5 rounded bg-amber-50 text-amber-700 border border-amber-200 ml-1 font-sans">retry #${escapeHtml(t.retry_count)}</span>` : ''}
                  </td>
                  <td class="px-5 py-3 font-sans font-medium text-stone-900">
                    ${escapeHtml(t.app_name)} / <span class="text-stone-900">${escapeHtml(t.function_name)}()</span>
                    ${t.concurrency_limit ? `<span class="text-[10px] px-1.5 py-0.5 rounded bg-stone-100 text-stone-900 border border-stone-200 ml-1.5 font-normal">limit: ${escapeHtml(t.concurrency_limit)}</span>` : ''}
                  </td>
                  <td class="px-5 py-3 text-stone-600 text-[11px]">${escapeHtml(t.image)}</td>
                  <td class="px-5 py-3 font-sans text-xs">${t.gpu ? 'Yes' : 'No'}</td>
                  <td class="px-5 py-3 font-sans">${statusBadge}</td>
                  <td class="px-5 py-3 text-stone-600">${escapeHtml(t.worker_id ? t.worker_id.substring(0, 8) : '-')}</td>
                  <td class="px-5 py-3 text-stone-700 font-sans">${escapeHtml(duration)}</td>
                </tr>
              `;
            }).join('');
          }

          // Workflows table
          const wfBadge = document.getElementById('workflows-count-badge');
          if (wfBadge) wfBadge.innerText = `${(data.workflows || []).length} workflows`;
          const wfBody = document.getElementById('workflows-tbody');
          if (wfBody) {
            if (!data.workflows || data.workflows.length === 0) {
              wfBody.innerHTML = '<tr><td colspan="4" class="px-5 py-6 text-center text-stone-500 font-sans">No workflows executed yet. Use <code>@app.workflow()</code></td></tr>';
            } else {
              wfBody.innerHTML = data.workflows.map(wf => {
                const stBadge = `<span class="text-stone-700 font-semibold">${escapeHtml(wf.status || 'Unknown')}</span>`;
                const stepsHtml = (wf.steps || []).map(s => {
                  const sColor = s.status === 'COMPLETED' ? 'bg-emerald-50 text-emerald-700 border-emerald-200' : (s.status === 'RUNNING' ? 'bg-amber-50 text-amber-700 border-amber-200' : 'bg-stone-100 text-stone-600 border-stone-200');
                  const sDur = s.duration_seconds ? ` (${s.duration_seconds.toFixed(2)}s)` : '';
                  return `<span class="inline-block px-2 py-0.5 rounded text-[11px] border ${sColor} mr-1 font-mono">${escapeHtml(s.step_name)}${sDur}</span>`;
                }).join(' -> ');
                return `
                  <tr class="hover:bg-stone-50">
                    <td class="px-5 py-3 text-stone-900 font-mono">${escapeHtml(wf.workflow_id.substring(0, 12))}</td>
                    <td class="px-5 py-3 font-sans text-stone-900 font-semibold">${escapeHtml(wf.name)}</td>
                    <td class="px-5 py-3">${stepsHtml || '<span class="text-stone-500 font-sans">No steps</span>'}</td>
                    <td class="px-5 py-3 font-sans">${stBadge}</td>
                  </tr>
                `;
              }).join('');
            }
          }

          // Artifacts table
          const artBadge = document.getElementById('artifacts-count-badge');
          if (artBadge) artBadge.innerText = `${(data.artifacts || []).length} artifacts`;
          const artBody = document.getElementById('artifacts-tbody');
          if (artBody) {
            if (!data.artifacts || data.artifacts.length === 0) {
              artBody.innerHTML = '<tr><td colspan="5" class="px-5 py-6 text-center text-stone-500 font-sans">No model artifacts registered yet. Upload weights with <code>fereld.Artifact("name").upload_file(...)</code></td></tr>';
            } else {
              artBody.innerHTML = data.artifacts.map(a => {
                const mb = (a.total_bytes / (1024 * 1024)).toFixed(2);
                const dStr = new Date(a.created_at * 1000).toLocaleString();
                return `
                  <tr class="hover:bg-stone-50">
                    <td class="px-5 py-3 font-semibold text-stone-900 font-sans flex items-center gap-2">
                      <span class="text-stone-900"></span> ${escapeHtml(a.name)}
                    </td>
                    <td class="px-5 py-3 text-stone-900 font-mono">${escapeHtml(a.version)}</td>
                    <td class="px-5 py-3 text-stone-700 font-mono">${escapeHtml(mb)} MB</td>
                    <td class="px-5 py-3 text-stone-600 text-[11px] font-sans">${escapeHtml(dStr)}</td>
                    <td class="px-5 py-3 text-right font-mono text-[11px] text-stone-600">
                      <code>fereld artifact show ${escapeHtml(a.name)}</code>
                    </td>
                  </tr>
                `;
              }).join('');
            }
          }

          // Sandboxes table
          const sbBadge = document.getElementById('sandboxes-count-badge');
          if (sbBadge) sbBadge.innerText = `${(data.sandboxes || []).length} sandboxes`;
          const sbBody = document.getElementById('sandboxes-tbody');
          if (sbBody) {
            if (!data.sandboxes || data.sandboxes.length === 0) {
              sbBody.innerHTML = '<tr><td colspan="5" class="px-5 py-6 text-center text-stone-500 font-sans">No active sandboxes. Create one with <code>fereld.Sandbox.create()</code>.</td></tr>';
            } else {
              sbBody.innerHTML = data.sandboxes.map(sb => `
                <tr class="hover:bg-stone-50">
                  <td class="px-5 py-3 text-stone-900 font-mono">${escapeHtml(sb.sandbox_id.substring(0, 12))}</td>
                  <td class="px-5 py-3 text-stone-900 font-sans">${escapeHtml(sb.app_name)}</td>
                  <td class="px-5 py-3 text-stone-600 font-mono">${escapeHtml(sb.image)}</td>
                  <td class="px-5 py-3 font-sans"><span class="text-stone-700">${escapeHtml(sb.status || 'Unknown')}</span></td>
                  <td class="px-5 py-3 text-stone-600 font-mono">${escapeHtml(sb.worker_id ? sb.worker_id.substring(0, 8) : '-')}</td>
                </tr>
              `).join('');
            }
          }

          // LoRA adapters table
          const loraBadge = document.getElementById('lora-count-badge');
          if (loraBadge) loraBadge.innerText = `${(data.loras || []).length} adapters`;
          const loraBody = document.getElementById('lora-tbody');
          if (loraBody) {
            if (!data.loras || data.loras.length === 0) {
              loraBody.innerHTML = '<tr><td colspan="4" class="px-5 py-6 text-center text-stone-500 font-sans">No LoRA adapters registered. Define one with <code>@app.lora(base_model=...)</code>.</td></tr>';
            } else {
              loraBody.innerHTML = data.loras.map(l => `
                <tr class="hover:bg-stone-50">
                  <td class="px-5 py-3 text-stone-900 font-mono font-bold">${escapeHtml(l.adapter_id)}</td>
                  <td class="px-5 py-3 text-stone-900 font-sans">${escapeHtml(l.base_model)}</td>
                  <td class="px-5 py-3 text-stone-700 font-sans">${escapeHtml(l.app_name)}</td>
                  <td class="px-5 py-3 text-stone-600 font-mono text-[11px]">${escapeHtml(l.adapter_path || 'dynamic')}</td>
                </tr>
              `).join('');
            }
          }

          // Domains table
          const domBadge = document.getElementById('domains-count-badge');
          if (domBadge) domBadge.innerText = `${(data.domains || []).length} domains`;
          const domBody = document.getElementById('domains-tbody');
          if (domBody) {
            if (!data.domains || data.domains.length === 0) {
              domBody.innerHTML = '<tr><td colspan="3" class="px-5 py-6 text-center text-stone-500 font-sans">No custom domains configured yet. Add one with <code>fereld domain add</code>.</td></tr>';
            } else {
              domBody.innerHTML = data.domains.map(d => `
                <tr class="hover:bg-stone-50">
                  <td class="px-5 py-3 text-stone-900 font-mono font-bold">${escapeHtml(d.domain)}</td>
                  <td class="px-5 py-3 text-stone-900 font-sans">${escapeHtml(d.app_name)}/${escapeHtml(d.endpoint_name)}</td>
                  <td class="px-5 py-3 font-sans">${escapeHtml(d.ssl_status || 'Unknown')}</td>
                </tr>
              `).join('');
            }
          }
          document.getElementById('dashboard-data').hidden = false;
          document.getElementById('dashboard-message').hidden = true;
          authInd.className = 'text-emerald-700';
          authInd.innerText = `Updated ${new Date().toLocaleTimeString()}`;
        } catch (e) {
          if (generation !== refreshGeneration) return;
          authInd.className = 'text-amber-700';
          authInd.innerText = 'Unavailable';
          showUnavailable('Status unavailable. Retrying…');
          console.error('Dashboard refresh error:', e);
        } finally {
          if (generation === refreshGeneration) refreshPending = false;
        }
      }

      function escapeHtml(str) {
        return String(str)
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;')
          .replace(/"/g, '&quot;')
          .replace(/'/g, '&#39;');
      }

      let shellSocket = null;


      function appendShellText(text, cls = 'text-stone-700') {
        const out = document.getElementById('shell-output');
        if (!out) return;
        const cleaned = String(text).replace(/\\x1b\\[[0-9;]*[a-zA-Z]/g, '');
        const span = document.createElement('span');
        span.className = `${cls} whitespace-pre-wrap`;
        span.textContent = cleaned;
        out.appendChild(span);
        out.scrollTop = out.scrollHeight;
      }

      function setShellStatus(label, ok) {
        const badge = document.getElementById('shell-status-badge');
        if (!badge) return;
        badge.textContent = label;
        badge.className = ok
          ? 'text-xs px-2 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200 font-mono'
          : 'text-xs px-2 py-0.5 rounded-full bg-amber-50 text-amber-700 border border-amber-200 font-mono';
      }

      function connectShellSocket(force = false) {
        if (shellSocket && (shellSocket.readyState === WebSocket.OPEN || shellSocket.readyState === WebSocket.CONNECTING)) {
          if (!force) return shellSocket;
          shellSocket.close();
        }
        const token = getApiKey();
        if (!token) {
          setShellStatus('Auth Required', false);
          appendShellText('\\n[Shell] Save a member/admin API key above first to open a live container shell.\\n', 'text-amber-700');
          return null;
        }
        const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        // Browsers cannot set an Authorization header on WebSockets, so the key travels
        // as a subprotocol instead of in the URL, where proxies and access logs would keep it.
        const base = `${proto}//${window.location.host}/ws/shell`;
        setShellStatus('Connecting...', false);
        if (!/^[A-Za-z0-9._~-]+$/.test(token)) {
          setShellStatus('Unsupported key format', false);
          appendShellText('Use a URL-safe API key for browser shell access. The CLI can use the existing key.', 'text-amber-700');
          return null;
        }
        const ws = new WebSocket(base, ['fereld.v1', 'fereld.auth.' + token]);
        shellSocket = ws;

        ws.onopen = () => {
          if (shellSocket !== ws) return;
          setShellStatus('Socket connected', true);
        };
        ws.onmessage = (ev) => {
          if (shellSocket !== ws) return;
          appendShellText(ev.data, 'text-stone-900');
        };
        ws.onerror = () => {
          if (shellSocket !== ws) return;
          setShellStatus('Error', false);
        };
        ws.onclose = (ev) => {
          if (shellSocket !== ws) return;
          setShellStatus('Disconnected', false);
          appendShellText(`\\n[Shell closed (code ${ev.code})]\\n`, 'text-stone-500');
          if (shellSocket === ws) shellSocket = null;
        };
        return ws;
      }

      function runShellCommand() {
        const inp = document.getElementById('shell-input');
        const cmd = inp.value.trim();
        if (!cmd) return;
        if (!shellSocket || shellSocket.readyState !== WebSocket.OPEN) {
          setShellStatus('Connect first', false);
          return;
        }
        shellSocket.send(cmd + '\\n');
        appendShellText('\\n$ ' + cmd + '\\n', 'text-stone-900');
        inp.value = '';
      }

      document.getElementById('dashboard-data').addEventListener('click', (event) => {
        const button = event.target.closest('button[data-revoke-key], button[data-stop-app]');
        if (!button) return;
        if (button.hasAttribute('data-revoke-key')) revokeKey(button.dataset.revokeKey);
        if (button.hasAttribute('data-stop-app')) stopApp(button.dataset.stopApp);
      });

      setInterval(refresh, 3000);
      refresh();
    </script>
</body>
</html>
"""
    return HTMLResponse(content=html_content.replace('/* FERELD_DASHBOARD_CSS */', DASHBOARD_CSS), headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff'})
