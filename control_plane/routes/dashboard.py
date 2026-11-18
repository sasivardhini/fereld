from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse
import os
from ..auth import require_role
from ..state import state
from ..database import Database

router = APIRouter()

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
        t.dict() for t in state.tasks.values()
        if (t.org_id or "default-org") == org_id
    ]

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

    vol_base = "/tmp/openmodal_volumes"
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
        "tasks": org_tasks[-50:],
        "endpoints": [ep.dict() for ep in org_endpoints],
        "cron_jobs": cron_jobs,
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
<html lang="en" class="dark">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>OpenModal - Serverless Compute Control Plane</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <script>
      tailwind.config = {
        darkMode: 'class',
        theme: {
          extend: {
            colors: {
              brand: '#00f2fe',
              brandDark: '#4facfe',
              bgDark: '#080c14',
              cardDark: '#0f172a',
              borderDark: '#1e293b'
            }
          }
        }
      }
    </script>
    <style>
      @import url('https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600&family=Plus+Jakarta+Sans:wght@400;500;600;700&display=swap');
      body { font-family: 'Plus Jakarta Sans', sans-serif; background-color: #080c14; }
      pre, code { font-family: 'JetBrains Mono', monospace; }
    </style>
</head>
<body class="text-slate-100 min-h-screen">
    <!-- Header -->
    <header class="border-b border-slate-800 bg-slate-900/60 backdrop-blur sticky top-0 z-50 px-6 py-4 flex items-center justify-between">
        <div class="flex items-center space-x-3">
            <div class="w-8 h-8 rounded-lg bg-gradient-to-tr from-cyan-500 to-blue-600 flex items-center justify-center font-bold text-white shadow-lg shadow-cyan-500/20">
                ⚡
            </div>
            <div>
                <h1 class="text-lg font-bold tracking-tight text-white flex items-center gap-2">
                    OpenModal <span class="text-xs bg-cyan-950 text-cyan-400 border border-cyan-800 px-2 py-0.5 rounded-full font-mono">v1.6.0</span>
                </h1>
                <p class="text-xs text-slate-400">BYOC Serverless Python • Agentic Sandboxes • Dynamic LoRA • Custom Domains & TLS • OpenAI Gateway • DAG Workflows</p>
            </div>
        </div>
        <div class="flex items-center space-x-4">
            <span class="inline-flex items-center gap-1.5 px-3 py-1 rounded-full text-xs font-medium bg-emerald-950/80 text-emerald-400 border border-emerald-800">
                <span class="w-2 h-2 rounded-full bg-emerald-500 animate-pulse"></span>
                Wallet: <span id="header-wallet-balance" class="font-bold ml-1">$50.00</span>
            </span>
            <div class="flex items-center gap-2 text-xs text-slate-400 border-l border-slate-800 pl-4">
                <span id="auth-indicator" class="text-amber-400">🔒 Locked</span>
                <input id="api-key-input" type="password" placeholder="API Key..." class="bg-slate-900 border border-slate-700 rounded px-2 py-1 text-xs text-white font-mono w-32 focus:outline-none focus:border-cyan-500">
                <button onclick="saveApiKey()" class="px-2 py-1 bg-cyan-700 hover:bg-cyan-600 text-white rounded text-xs font-semibold">Unlock</button>
            </div>
        </div>
    </header>

    <main class="max-w-7xl mx-auto p-6 space-y-6">
        <!-- Quick connect banner -->
        <div class="bg-gradient-to-r from-slate-900 to-slate-950 border border-slate-800 rounded-xl p-5 shadow-xl flex flex-col md:flex-row items-start md:items-center justify-between gap-4">
            <div>
                <h3 class="font-semibold text-white text-sm flex items-center gap-2">
                    <span>🔌 Connect Compute Node</span>
                </h3>
                <p class="text-xs text-slate-400 mt-1">Run this command on any machine with Docker to turn it into an OpenModal compute node:</p>
            </div>
            <div class="bg-slate-950 border border-slate-800 rounded-lg px-4 py-2 text-xs font-mono text-cyan-300 flex items-center gap-3">
                <code>python agent/worker.py --token=$OPENMODAL_CLUSTER_TOKEN</code>
                <button onclick="navigator.clipboard.writeText('python agent/worker.py --token=$OPENMODAL_CLUSTER_TOKEN'); alert('Copied!');" class="text-slate-400 hover:text-white">📋</button>
            </div>
        </div>

        <!-- Metrics Overview -->
        <div class="grid grid-cols-2 md:grid-cols-6 gap-4">
            <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl p-4">
                <div class="text-xs font-medium text-slate-400 uppercase tracking-wider">Workers</div>
                <div class="text-2xl font-bold text-white mt-1" id="stat-workers">0</div>
                <div class="text-xs text-slate-500 mt-1">Active nodes</div>
            </div>
            <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl p-4">
                <div class="text-xs font-medium text-slate-400 uppercase tracking-wider">Deployed Apps</div>
                <div class="text-2xl font-bold text-blue-400 mt-1" id="stat-apps">0</div>
                <div class="text-xs text-slate-500 mt-1">Production apps</div>
            </div>
            <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl p-4">
                <div class="text-xs font-medium text-slate-400 uppercase tracking-wider">Webhooks & ASGI</div>
                <div class="text-2xl font-bold text-cyan-400 mt-1" id="stat-endpoints">0</div>
                <div class="text-xs text-slate-500 mt-1">Scale-to-zero</div>
            </div>
            <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl p-4">
                <div class="text-xs font-medium text-slate-400 uppercase tracking-wider">Crons</div>
                <div class="text-2xl font-bold text-purple-400 mt-1" id="stat-cron">0</div>
                <div class="text-xs text-slate-500 mt-1">Background jobs</div>
            </div>
            <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl p-4">
                <div class="text-xs font-medium text-slate-400 uppercase tracking-wider">Volumes</div>
                <div class="text-2xl font-bold text-amber-400 mt-1" id="stat-volumes">0</div>
                <div class="text-xs text-slate-500 mt-1">S3 / local disks</div>
            </div>
            <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl p-4">
                <div class="text-xs font-medium text-slate-400 uppercase tracking-wider">Total Tasks</div>
                <div class="text-2xl font-bold text-emerald-400 mt-1" id="stat-total">0</div>
                <div class="text-xs text-slate-500 mt-1">Persisted SQLite</div>
            </div>
        </div>

        <!-- Compute Telemetry & Cost Savings Meter -->
        <div class="grid grid-cols-1 md:grid-cols-3 gap-4">
            <div class="bg-gradient-to-br from-emerald-950/40 to-slate-900 border border-emerald-900/60 rounded-xl p-5 shadow-sm">
                <div class="flex items-center justify-between">
                    <span class="text-xs uppercase font-medium text-emerald-400">💵 Estimated Cloud Savings</span>
                    <span class="text-xs bg-emerald-950 text-emerald-300 border border-emerald-800 px-2 py-0.5 rounded-full font-mono">BYOC Savings</span>
                </div>
                <div class="text-3xl font-extrabold text-white mt-2" id="stat-savings">$0.00</div>
                <div class="text-xs text-slate-400 mt-1">Saved vs commercial cloud compute (AWS / Modal)</div>
            </div>
            <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl p-5 shadow-sm">
                <div class="text-xs uppercase font-medium text-slate-400">⚡ CPU Compute Consumed</div>
                <div class="text-3xl font-extrabold text-cyan-400 mt-2" id="stat-cpu-time">0.0s</div>
                <div class="text-xs text-slate-500 mt-1">Cumulative CPU core-seconds tracked</div>
            </div>
            <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl p-5 shadow-sm">
                <div class="text-xs uppercase font-medium text-slate-400">🔥 GPU Hardware Runtime</div>
                <div class="text-3xl font-extrabold text-amber-400 mt-2" id="stat-gpu-time">0.0s</div>
                <div class="text-xs text-slate-500 mt-1">Apple Metal MPS / NVIDIA tensor core runtime</div>
            </div>
        </div>

        <!-- Deployed Applications Table with Stop Button -->
        <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl overflow-hidden shadow-sm">
            <div class="px-5 py-4 border-b border-slate-800 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-white flex items-center gap-2">
                    📦 Deployed Applications (`openmodal deploy`)
                </h2>
                <span id="apps-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-slate-800 text-slate-300">0 apps</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-slate-950/40 text-slate-400 uppercase text-[10px] tracking-wider border-b border-slate-800/60">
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
                            <td colspan="5" class="px-5 py-6 text-center text-slate-500 font-sans">
                                No production apps deployed yet. Run <code>openmodal deploy script.py</code> to launch one!
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Webhooks / Endpoints Table -->
        <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl overflow-hidden shadow-sm">
            <div class="px-5 py-4 border-b border-slate-800 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-white flex items-center gap-2">
                    🌐 Scale-to-Zero Webhooks & ASGI Apps (@app.web_endpoint / @openmodal.asgi_app)
                </h2>
                <span id="endpoint-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-slate-800 text-slate-300">0 live</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-slate-950/40 text-slate-400 uppercase text-[10px] tracking-wider border-b border-slate-800/60">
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
                            <td colspan="6" class="px-5 py-6 text-center text-slate-500">
                                No web endpoints registered yet. Use <code>@app.web_endpoint()</code> or <code>@openmodal.asgi_app()</code>!
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Scheduled Cron Jobs Table -->
        <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl overflow-hidden shadow-sm">
            <div class="px-5 py-4 border-b border-slate-800 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-white flex items-center gap-2">
                    ⏰ Automated Scheduled & Cron Jobs (@app.function(schedule=...))
                </h2>
                <span id="cron-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-slate-800 text-slate-300">0 jobs</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-slate-950/40 text-slate-400 uppercase text-[10px] tracking-wider border-b border-slate-800/60">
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
                            <td colspan="7" class="px-5 py-6 text-center text-slate-500">
                                No scheduled jobs registered yet. Use <code>@app.function(schedule=openmodal.Period(...))</code> in your code!
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Persistent Volumes Browser Table -->
        <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl overflow-hidden shadow-sm">
            <div class="px-5 py-4 border-b border-slate-800 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-white flex items-center gap-2">
                    💾 Persistent Volumes & S3 Storage (`openmodal.Volume`)
                </h2>
                <span id="volumes-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-slate-800 text-slate-300">0 volumes</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-slate-950/40 text-slate-400 uppercase text-[10px] tracking-wider border-b border-slate-800/60">
                        <tr>
                            <th class="px-5 py-3 font-medium">Volume Name</th>
                            <th class="px-5 py-3 font-medium">Files Stored</th>
                            <th class="px-5 py-3 font-medium">Storage Location</th>
                            <th class="px-5 py-3 font-medium text-right">CLI Access</th>
                        </tr>
                    </thead>
                    <tbody id="volumes-tbody" class="divide-y divide-slate-800/40">
                        <tr>
                            <td colspan="4" class="px-5 py-6 text-center text-slate-500 font-sans">
                                No volumes found yet. Use <code>openmodal.Volume.persisted('name')</code> in your code!
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Active Worker Nodes Table -->
        <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl overflow-hidden shadow-sm">
            <div class="px-5 py-4 border-b border-slate-800 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-white flex items-center gap-2">
                    🖥️ Connected Worker Nodes
                </h2>
                <span id="worker-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-slate-800 text-slate-300">0 nodes</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-slate-950/40 text-slate-400 uppercase text-[10px] tracking-wider border-b border-slate-800/60">
                        <tr>
                            <th class="px-5 py-3 font-medium">Worker ID</th>
                            <th class="px-5 py-3 font-medium">Hostname</th>
                            <th class="px-5 py-3 font-medium">Hardware (CPUs / RAM)</th>
                            <th class="px-5 py-3 font-medium">GPUs</th>
                            <th class="px-5 py-3 font-medium">Region & Latency</th>
                            <th class="px-5 py-3 font-medium">Active Tasks</th>
                            <th class="px-5 py-3 font-medium">Total Completed</th>
                            <th class="px-5 py-3 font-medium">Status</th>
                        </tr>
                    </thead>
                    <tbody id="workers-tbody" class="divide-y divide-slate-800/40">
                        <tr>
                            <td colspan="8" class="px-5 py-6 text-center text-slate-500">
                                No worker nodes connected. Start a worker to begin processing!
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Organizations & API Keys RBAC Section -->
        <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl overflow-hidden shadow-sm">
            <div class="px-5 py-4 border-b border-slate-800 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-white flex items-center gap-2">
                    🔐 Organizations & RBAC API Keys
                </h2>
                <span id="keys-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-slate-800 text-slate-300">0 keys</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-slate-950/40 text-slate-400 uppercase text-[10px] tracking-wider border-b border-slate-800/60">
                        <tr>
                            <th class="px-5 py-3 font-medium">Key Name</th>
                            <th class="px-5 py-3 font-medium">Organization</th>
                            <th class="px-5 py-3 font-medium">Role</th>
                            <th class="px-5 py-3 font-medium">Token</th>
                            <th class="px-5 py-3 font-medium text-right">Actions</th>
                        </tr>
                    </thead>
                    <tbody id="keys-tbody" class="divide-y divide-slate-800/40">
                        <tr><td colspan="5" class="px-5 py-6 text-center text-slate-500 font-sans">No keys found.</td></tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- DAG Workflows Section -->
        <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl overflow-hidden shadow-sm">
            <div class="px-5 py-4 border-b border-slate-800 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-white flex items-center gap-2">
                    🔄 DAG Workflows & Orchestration (@app.workflow)
                </h2>
                <span id="workflows-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-slate-800 text-slate-300">0 workflows</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-slate-950/40 text-slate-400 uppercase text-[10px] tracking-wider border-b border-slate-800/60">
                        <tr>
                            <th class="px-5 py-3 font-medium">Workflow ID</th>
                            <th class="px-5 py-3 font-medium">Name</th>
                            <th class="px-5 py-3 font-medium">Steps Execution Graph</th>
                            <th class="px-5 py-3 font-medium">Status</th>
                        </tr>
                    </thead>
                    <tbody id="workflows-tbody" class="divide-y divide-slate-800/40 font-mono">
                        <tr>
                            <td colspan="4" class="px-5 py-6 text-center text-slate-500 font-sans">
                                No workflows executed yet. Use <code>@app.workflow()</code> in your code!
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Content-Addressable Model Artifacts Registry -->
        <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl overflow-hidden shadow-sm">
            <div class="px-5 py-4 border-b border-slate-800 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-white flex items-center gap-2">
                    📦 Content-Addressable Model Artifact Registry (openmodal.Artifact)
                </h2>
                <span id="artifacts-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-slate-800 text-slate-300">0 artifacts</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-slate-950/40 text-slate-400 uppercase text-[10px] tracking-wider border-b border-slate-800/60">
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
                            <td colspan="5" class="px-5 py-6 text-center text-slate-500 font-sans">
                                No model artifacts registered yet. Upload weights with <code>openmodal.Artifact("name").upload_file(...)</code>!
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Programmatic Sandboxes Table -->
        <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl overflow-hidden shadow-sm">
            <div class="px-5 py-4 border-b border-slate-800 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-white flex items-center gap-2">
                    🤖 Programmatic Agentic Sandboxes (openmodal.Sandbox)
                </h2>
                <span id="sandboxes-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-slate-800 text-slate-300">0 sandboxes</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-slate-950/40 text-slate-400 uppercase text-[10px] tracking-wider border-b border-slate-800/60">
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
                            <td colspan="5" class="px-5 py-6 text-center text-slate-500 font-sans">
                                No active sandboxes. Launch one with <code>openmodal.Sandbox.create()</code>!
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Custom Vanity Domains & TLS Table -->
        <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl overflow-hidden shadow-sm">
            <div class="px-5 py-4 border-b border-slate-800 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-white flex items-center gap-2">
                    🌍 Custom Vanity Domains & Automated TLS (openmodal domain)
                </h2>
                <span id="domains-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-slate-800 text-slate-300">0 domains</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-slate-950/40 text-slate-400 uppercase text-[10px] tracking-wider border-b border-slate-800/60">
                        <tr>
                            <th class="px-5 py-3 font-medium">Custom Domain</th>
                            <th class="px-5 py-3 font-medium">Mapped Endpoint</th>
                            <th class="px-5 py-3 font-medium">SSL / TLS Status</th>
                        </tr>
                    </thead>
                    <tbody id="domains-tbody" class="divide-y divide-slate-800/40 font-mono">
                        <tr>
                            <td colspan="3" class="px-5 py-6 text-center text-slate-500 font-sans">
                                No custom domains configured yet. Connect one with <code>openmodal domain add</code>!
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Dynamic LoRA Adapters Table -->
        <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl overflow-hidden shadow-sm">
            <div class="px-5 py-4 border-b border-slate-800 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-white flex items-center gap-2">
                    🎯 Multi-Tenant Dynamic LoRA Adapters (@app.lora)
                </h2>
                <span id="lora-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-slate-800 text-slate-300">0 adapters</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-slate-950/40 text-slate-400 uppercase text-[10px] tracking-wider border-b border-slate-800/60">
                        <tr>
                            <th class="px-5 py-3 font-medium">Adapter ID</th>
                            <th class="px-5 py-3 font-medium">Base Model</th>
                            <th class="px-5 py-3 font-medium">App Name</th>
                            <th class="px-5 py-3 font-medium">Path / Config</th>
                        </tr>
                    </thead>
                    <tbody id="lora-tbody" class="divide-y divide-slate-800/40 font-mono">
                        <tr>
                            <td colspan="4" class="px-5 py-6 text-center text-slate-500 font-sans">
                                No LoRA adapters registered. Define with <code>@app.lora(base_model=...)</code>!
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- In-Browser Interactive Web Shell -->
        <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl overflow-hidden shadow-sm">
            <div class="px-5 py-4 border-b border-slate-800 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-white flex items-center gap-2">
                    💻 In-Browser Interactive Remote Shell (openmodal shell)
                </h2>
                <div class="flex items-center gap-2">
                    <span id="shell-status-badge" class="text-xs px-2 py-0.5 rounded-full bg-emerald-950 text-emerald-400 border border-emerald-800 font-mono">Online</span>
                    <button onclick="connectShellSocket(true)" class="text-[11px] px-2.5 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700">Reconnect</button>
                </div>
            </div>
            <div class="p-5 space-y-3 bg-slate-950">
                <div id="shell-output" class="w-full h-40 bg-slate-900/90 text-slate-300 font-mono text-xs p-4 rounded-lg overflow-y-auto border border-slate-800">
                    <span class="text-emerald-400 font-bold">OpenModal Shell v1.6.0</span><br>
                    Connecting interactive container PTY via WebSocket (/ws/shell)... Enter a command below.
                </div>
                <div class="flex gap-2">
                    <input id="shell-input" type="text" placeholder="e.g. echo 'Hello from OpenModal Shell!' or uname -a" 
                           class="flex-1 bg-slate-900 border border-slate-800 text-xs text-white font-mono rounded-lg px-4 py-2 focus:outline-none focus:border-cyan-500"
                           onkeydown="if(event.key === 'Enter') runShellCommand();">
                    <button onclick="runShellCommand()" class="px-4 py-2 bg-cyan-600 hover:bg-cyan-500 text-white text-xs font-semibold rounded-lg">Execute</button>
                </div>
            </div>
        </div>

        <!-- Recent Task Executions Table -->
        <div class="bg-slate-900/60 border border-slate-800/80 rounded-xl overflow-hidden shadow-sm">
            <div class="px-5 py-4 border-b border-slate-800 flex items-center justify-between">
                <h2 class="font-semibold text-sm text-white flex items-center gap-2">
                    📋 Function Invocations (SQLite Persisted)
                </h2>
                <span id="task-count-badge" class="text-xs px-2 py-0.5 rounded-full bg-slate-800 text-slate-300">0 tasks</span>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-xs">
                    <thead class="bg-slate-950/40 text-slate-400 uppercase text-[10px] tracking-wider border-b border-slate-800/60">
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
                            <td colspan="7" class="px-5 py-6 text-center text-slate-500 font-sans">
                                No functions executed yet. Run an example script from your SDK!
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
        </div>
    </main>

    <script>
      function getApiKey() {
        return localStorage.getItem('openmodal_api_key') || '';
      }

      function saveApiKey() {
        const val = document.getElementById('api-key-input').value.trim();
        if (val) {
          localStorage.setItem('openmodal_api_key', val);
          document.getElementById('api-key-input').value = '';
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
          const res = await fetch(`/v1/apps/${appName}`, {
            method: 'DELETE',
            headers: authHeaders()
          });
          const data = await res.json();
          if (!res.ok) {
            alert(`Error: ${data.detail || res.statusText}`);
            return;
          }
          alert(`App '${appName}' stopped successfully!`);
          refresh();
        } catch (e) {
          alert('Failed to stop app: ' + e);
        }
      }

      async function revokeKey(keyId) {
        if (!confirm(`Revoke API key '${keyId}'?`)) return;
        try {
          const res = await fetch(`/v1/keys/${keyId}`, {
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
        try {
          const res = await fetch('/api/status', { headers: authHeaders() });
          const authInd = document.getElementById('auth-indicator');
          if (!res.ok) {
            if (authInd) {
              authInd.className = 'text-amber-400';
              authInd.innerText = '🔒 Enter API Key';
            }
            return;
          }
          if (authInd) {
            authInd.className = 'text-emerald-400';
            authInd.innerText = '🔓 Connected';
          }
          const data = await res.json();
          
          // Stats
          document.getElementById('stat-workers').innerText = data.workers.length;
          document.getElementById('stat-apps').innerText = (data.apps || []).length;
          document.getElementById('stat-endpoints').innerText = (data.endpoints || []).length;
          document.getElementById('stat-cron').innerText = (data.cron_jobs || []).length;
          document.getElementById('stat-volumes').innerText = (data.volumes || []).length;
          document.getElementById('stat-total').innerText = data.tasks.length;
          
          document.getElementById('worker-count-badge').innerText = `${data.workers.length} nodes`;
          document.getElementById('apps-count-badge').innerText = `${(data.apps || []).length} apps`;
          document.getElementById('task-count-badge').innerText = `${data.tasks.length} tasks`;
          document.getElementById('endpoint-count-badge').innerText = `${(data.endpoints || []).length} live`;
          document.getElementById('cron-count-badge').innerText = `${(data.cron_jobs || []).length} jobs`;
          document.getElementById('volumes-count-badge').innerText = `${(data.volumes || []).length} volumes`;

          // Telemetry
          if (data.telemetry) {
            document.getElementById('stat-savings').innerText = `$${(data.telemetry.estimated_cloud_savings_usd || 0).toFixed(2)}`;
            document.getElementById('stat-cpu-time').innerText = `${(data.telemetry.total_cpu_seconds || 0).toFixed(1)}s`;
            document.getElementById('stat-gpu-time').innerText = `${(data.telemetry.total_gpu_seconds || 0).toFixed(1)}s`;
          }

          // Multi-Tenant Billing Wallet
          if (data.wallet) {
            const wEl = document.getElementById('header-wallet-balance');
            if (wEl) wEl.innerText = `$${(data.wallet.balance_usd || 0).toFixed(2)}`;
          }

          // Keys Table
          document.getElementById('keys-count-badge').innerText = `${(data.api_keys || []).length} keys`;
          const keysBody = document.getElementById('keys-tbody');
          if (!data.api_keys || data.api_keys.length === 0) {
            keysBody.innerHTML = '<tr><td colspan="5" class="px-5 py-6 text-center text-slate-500 font-sans">No API keys registered.</td></tr>';
          } else {
            keysBody.innerHTML = data.api_keys.map(k => {
              let roleBadge = '<span class="px-2 py-0.5 rounded text-[10px] bg-slate-800 text-slate-300">member</span>';
              if (k.role === 'admin') roleBadge = '<span class="px-2 py-0.5 rounded text-[10px] bg-emerald-950 text-emerald-400 border border-emerald-800">admin</span>';
              if (k.role === 'read_only') roleBadge = '<span class="px-2 py-0.5 rounded text-[10px] bg-amber-950 text-amber-400 border border-amber-800">read_only</span>';
              return `
                <tr class="hover:bg-slate-800/30">
                  <td class="px-5 py-3 font-semibold text-white font-sans">${k.name}</td>
                  <td class="px-5 py-3 font-mono text-cyan-400">${k.org_id}</td>
                  <td class="px-5 py-3 font-sans">${roleBadge}</td>
                  <td class="px-5 py-3 font-mono text-slate-400">${k.token_masked}</td>
                  <td class="px-5 py-3 text-right">
                    ${k.key_id === 'key-root' ? '<span class="text-slate-600 text-[11px]">Protected</span>' : `<button onclick="revokeKey('${k.key_id}')" class="px-2 py-0.5 text-[11px] rounded bg-rose-950 text-rose-400 border border-rose-800 hover:bg-rose-900">Revoke</button>`}
                  </td>
                </tr>
              `;
            }).join('');
          }

          // Apps table
          const appsBody = document.getElementById('apps-tbody');
          if (!data.apps || data.apps.length === 0) {
            appsBody.innerHTML = '<tr><td colspan="5" class="px-5 py-6 text-center text-slate-500 font-sans">No production apps deployed yet. Run <code>openmodal deploy script.py</code> to launch one!</td></tr>';
          } else {
            appsBody.innerHTML = data.apps.map(a => `
              <tr class="hover:bg-slate-800/30">
                <td class="px-5 py-3 font-bold text-white font-sans flex items-center gap-2">
                  <span class="w-2 h-2 rounded-full bg-emerald-400"></span>
                  ${a.app_name}
                </td>
                <td class="px-5 py-3 font-mono text-[11px] text-cyan-400">${(a.endpoints || []).join(', ') || 'None'}</td>
                <td class="px-5 py-3 font-sans text-purple-400">${(a.crons || []).join(', ') || 'None'}</td>
                <td class="px-5 py-3 text-amber-400 font-semibold font-mono">${a.total_invocations}</td>
                <td class="px-5 py-3 text-right">
                  <button onclick="stopApp('${a.app_name}')" class="px-2.5 py-1 text-[11px] font-sans font-medium rounded-md bg-rose-950 text-rose-400 border border-rose-800 hover:bg-rose-900 transition-colors">
                    Stop App
                  </button>
                </td>
              </tr>
            `).join('');
          }

          // Volumes table
          const volBody = document.getElementById('volumes-tbody');
          if (!data.volumes || data.volumes.length === 0) {
            volBody.innerHTML = '<tr><td colspan="4" class="px-5 py-6 text-center text-slate-500 font-sans">No persistent volumes mounted yet. Use <code>openmodal.Volume.persisted("name")</code> in your code!</td></tr>';
          } else {
            volBody.innerHTML = data.volumes.map(v => `
              <tr class="hover:bg-slate-800/30">
                <td class="px-5 py-3 font-semibold font-sans text-amber-400">${v.name}</td>
                <td class="px-5 py-3 font-mono text-slate-300">${v.file_count} file(s)</td>
                <td class="px-5 py-3 font-mono text-slate-400 text-[11px]">${v.path}</td>
                <td class="px-5 py-3 text-right font-mono text-[11px] text-slate-400">
                  <code>openmodal volume ls ${v.name}</code>
                </td>
              </tr>
            `).join('');
          }

          // Cron table
          const cronBody = document.getElementById('cron-tbody');
          if (!data.cron_jobs || data.cron_jobs.length === 0) {
            cronBody.innerHTML = '<tr><td colspan="7" class="px-5 py-6 text-center text-slate-500 font-sans">No scheduled jobs registered yet. Use <code>@app.function(schedule=openmodal.Period(...))</code></td></tr>';
          } else {
            cronBody.innerHTML = data.cron_jobs.map(j => {
              const now = Date.now() / 1000;
              const remaining = Math.max(0, j.next_run_at - now).toFixed(0);
              const lastRun = j.last_run_at ? new Date(j.last_run_at * 1000).toLocaleTimeString() : 'Never';
              const sched = j.schedule_type === 'PERIOD' ? `Every ${j.schedule_expr}s` : `Cron (${j.schedule_expr})`;
              return `
                <tr class="hover:bg-slate-800/30">
                  <td class="px-5 py-3 font-semibold text-white font-sans">${j.job_key}</td>
                  <td class="px-5 py-3 text-cyan-400 font-mono">${sched}</td>
                  <td class="px-5 py-3 text-slate-400 font-mono text-[11px]">${j.image}</td>
                  <td class="px-5 py-3 text-emerald-400 font-semibold font-mono">${j.total_runs}</td>
                  <td class="px-5 py-3 text-slate-300 font-sans">${lastRun}</td>
                  <td class="px-5 py-3 text-amber-400 font-mono">${remaining}s</td>
                  <td class="px-5 py-3 font-sans">
                    <span class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded text-[11px] font-medium bg-emerald-950 text-emerald-400 border border-emerald-800">Active</span>
                  </td>
                </tr>
              `;
            }).join('');
          }

          // Endpoints table
          const epBody = document.getElementById('endpoints-tbody');
          if (!data.endpoints || data.endpoints.length === 0) {
            epBody.innerHTML = '<tr><td colspan="6" class="px-5 py-6 text-center text-slate-500 font-sans">No web endpoints registered yet. Use <code>@app.web_endpoint()</code> in your code!</td></tr>';
          } else {
            epBody.innerHTML = data.endpoints.map(ep => `
              <tr class="hover:bg-slate-800/30">
                <td class="px-5 py-3 font-semibold font-mono text-cyan-400">
                  ${ep.is_asgi ? '<span class="px-1.5 py-0.5 rounded bg-purple-950 text-purple-400 border border-purple-800 text-[10px] mr-1.5 font-sans font-normal">ASGI</span>' : ''}${ep.method}${ep.auth ? '<span class="px-1.5 py-0.5 rounded bg-amber-950 text-amber-400 border border-amber-800 text-[10px] ml-1.5 font-sans font-normal">Auth</span>' : ''}
                </td>
                <td class="px-5 py-3 font-mono text-emerald-400 hover:underline">
                  <a href="/web/${ep.app_name}/${ep.function_name}" target="_blank">/web/${ep.app_name}/${ep.function_name}</a>
                </td>
                <td class="px-5 py-3 font-medium text-white">${ep.app_name} / ${ep.function_name}()</td>
                <td class="px-5 py-3 text-slate-400 font-mono text-[11px]">${ep.image}</td>
                <td class="px-5 py-3 text-xs">${ep.gpu ? '⚡ Yes' : 'No'}</td>
                <td class="px-5 py-3 text-amber-400 font-semibold font-mono">${ep.total_invocations}</td>
              </tr>
            `).join('');
          }

          // Workers table
          const wBody = document.getElementById('workers-tbody');
          if (data.workers.length === 0) {
            wBody.innerHTML = '<tr><td colspan="8" class="px-5 py-6 text-center text-slate-500 font-sans">No worker nodes connected. Run: <code>python agent/worker.py --token=$OPENMODAL_CLUSTER_TOKEN</code></td></tr>';
          } else {
            wBody.innerHTML = data.workers.map(w => `
              <tr class="hover:bg-slate-800/30">
                <td class="px-5 py-3 font-mono text-cyan-400 font-semibold">${w.worker_id.substring(0, 8)}</td>
                <td class="px-5 py-3 text-slate-300 font-medium font-sans">${w.hostname}</td>
                <td class="px-5 py-3 text-slate-400 font-sans">${w.cpu_count} vCPUs • ${w.ram_gb.toFixed(1)} GB RAM</td>
                <td class="px-5 py-3 text-slate-300 font-sans">
                  ${w.gpus && w.gpus.length > 0 
                    ? `<span class="px-2 py-0.5 rounded bg-cyan-950 text-cyan-400 border border-cyan-800 font-medium">${w.gpus.length}x ${w.gpus[0].name || 'GPU'}</span>` 
                    : '<span class="text-slate-500">None (CPU only)</span>'}
                </td>
                <td class="px-5 py-3 font-sans">
                  <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-indigo-950/80 text-indigo-300 border border-indigo-800 text-[11px] font-mono">
                    🌐 ${w.region || 'local'} <span class="text-slate-400 text-[10px]">(${w.ping_ms ? w.ping_ms.toFixed(1) : '1.0'}ms)</span>
                  </span>
                </td>
                <td class="px-5 py-3 text-amber-400 font-semibold">${w.active_tasks}</td>
                <td class="px-5 py-3 text-slate-400">${w.total_tasks_completed}</td>
                <td class="px-5 py-3 font-sans">
                  <span class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded text-[11px] font-medium bg-emerald-950 text-emerald-400 border border-emerald-800">
                    <span class="w-1.5 h-1.5 rounded-full bg-emerald-400"></span> Online
                  </span>
                </td>
              </tr>
            `).join('');
          }

          // Tasks table
          const tBody = document.getElementById('tasks-tbody');
          if (data.tasks.length === 0) {
            tBody.innerHTML = '<tr><td colspan="7" class="px-5 py-6 text-center text-slate-500 font-sans">No functions executed yet. Run an example script from your SDK!</td></tr>';
          } else {
            tBody.innerHTML = data.tasks.slice().reverse().map(t => {
              let statusBadge = '<span class="text-slate-400">QUEUED</span>';
              if (t.status === 'RUNNING') statusBadge = '<span class="text-amber-400 animate-pulse font-semibold">RUNNING</span>';
              if (t.status === 'COMPLETED') statusBadge = '<span class="text-emerald-400 font-semibold">COMPLETED</span>';
              if (t.status === 'FAILED') statusBadge = '<span class="text-rose-400 font-semibold">FAILED</span>';
              
              let duration = '-';
              if (t.started_at && t.completed_at) {
                duration = (t.completed_at - t.started_at).toFixed(2) + 's';
              } else if (t.started_at) {
                duration = (Date.now()/1000 - t.started_at).toFixed(1) + 's';
              }

              return `
                <tr class="hover:bg-slate-800/30">
                  <td class="px-5 py-3 text-slate-300">
                    ${t.task_id.substring(0, 8)}
                    ${t.retry_count > 0 ? `<span class="text-[10px] px-1 py-0.5 rounded bg-amber-950 text-amber-400 border border-amber-800 ml-1 font-sans">retry #${t.retry_count}</span>` : ''}
                  </td>
                  <td class="px-5 py-3 font-sans font-medium text-white">
                    ${t.app_name} / <span class="text-cyan-400">${t.function_name}()</span>
                    ${t.concurrency_limit ? `<span class="text-[10px] px-1.5 py-0.5 rounded bg-blue-950 text-blue-400 border border-blue-800 ml-1.5 font-normal">limit: ${t.concurrency_limit}</span>` : ''}
                  </td>
                  <td class="px-5 py-3 text-slate-400 text-[11px]">${t.image}</td>
                  <td class="px-5 py-3 font-sans text-xs">${t.gpu ? '⚡ Yes' : 'No'}</td>
                  <td class="px-5 py-3 font-sans">${statusBadge}</td>
                  <td class="px-5 py-3 text-slate-400">${t.worker_id ? t.worker_id.substring(0, 8) : '-'}</td>
                  <td class="px-5 py-3 text-slate-300 font-sans">${duration}</td>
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
              wfBody.innerHTML = '<tr><td colspan="4" class="px-5 py-6 text-center text-slate-500 font-sans">No workflows executed yet. Use <code>@app.workflow()</code> in your code!</td></tr>';
            } else {
              wfBody.innerHTML = data.workflows.map(wf => {
                const stBadge = wf.status === 'COMPLETED' ? '<span class="text-emerald-400 font-semibold">COMPLETED</span>' : (wf.status === 'RUNNING' ? '<span class="text-amber-400 animate-pulse font-semibold">RUNNING</span>' : '<span class="text-rose-400 font-semibold">FAILED</span>');
                const stepsHtml = (wf.steps || []).map(s => {
                  const sColor = s.status === 'COMPLETED' ? 'bg-emerald-950 text-emerald-300 border-emerald-800' : (s.status === 'RUNNING' ? 'bg-amber-950 text-amber-300 border-amber-800 animate-pulse' : 'bg-slate-800 text-slate-400 border-slate-700');
                  const sDur = s.duration_seconds ? ` (${s.duration_seconds.toFixed(2)}s)` : '';
                  return `<span class="inline-block px-2 py-0.5 rounded text-[11px] border ${sColor} mr-1 font-mono">${s.step_name}${sDur}</span>`;
                }).join(' ➔ ');
                return `
                  <tr class="hover:bg-slate-800/30">
                    <td class="px-5 py-3 text-cyan-400 font-mono">${wf.workflow_id.substring(0, 12)}</td>
                    <td class="px-5 py-3 font-sans text-white font-semibold">${wf.name}</td>
                    <td class="px-5 py-3">${stepsHtml || '<span class="text-slate-500 font-sans">No steps</span>'}</td>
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
              artBody.innerHTML = '<tr><td colspan="5" class="px-5 py-6 text-center text-slate-500 font-sans">No model artifacts registered yet. Upload weights with <code>openmodal.Artifact("name").upload_file(...)</code>!</td></tr>';
            } else {
              artBody.innerHTML = data.artifacts.map(a => {
                const mb = (a.total_bytes / (1024 * 1024)).toFixed(2);
                const dStr = new Date(a.created_at * 1000).toLocaleString();
                return `
                  <tr class="hover:bg-slate-800/30">
                    <td class="px-5 py-3 font-semibold text-white font-sans flex items-center gap-2">
                      <span class="text-cyan-400">📦</span> ${a.name}
                    </td>
                    <td class="px-5 py-3 text-cyan-400 font-mono">${a.version}</td>
                    <td class="px-5 py-3 text-slate-300 font-mono">${mb} MB</td>
                    <td class="px-5 py-3 text-slate-400 text-[11px] font-sans">${dStr}</td>
                    <td class="px-5 py-3 text-right font-mono text-[11px] text-slate-400">
                      <code>openmodal artifact show ${a.name}</code>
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
              sbBody.innerHTML = '<tr><td colspan="5" class="px-5 py-6 text-center text-slate-500 font-sans">No active sandboxes. Launch one with <code>openmodal.Sandbox.create()</code>!</td></tr>';
            } else {
              sbBody.innerHTML = data.sandboxes.map(sb => `
                <tr class="hover:bg-slate-800/30">
                  <td class="px-5 py-3 text-cyan-400 font-mono">${sb.sandbox_id.substring(0, 12)}</td>
                  <td class="px-5 py-3 text-white font-sans">${sb.app_name}</td>
                  <td class="px-5 py-3 text-slate-400 font-mono">${sb.image}</td>
                  <td class="px-5 py-3 font-sans"><span class="px-2 py-0.5 rounded text-[11px] bg-emerald-950 text-emerald-400 border border-emerald-800">${sb.status}</span></td>
                  <td class="px-5 py-3 text-slate-400 font-mono">${sb.worker_id ? sb.worker_id.substring(0, 8) : '-'}</td>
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
              loraBody.innerHTML = '<tr><td colspan="4" class="px-5 py-6 text-center text-slate-500 font-sans">No LoRA adapters registered. Define with <code>@app.lora(base_model=...)</code>!</td></tr>';
            } else {
              loraBody.innerHTML = data.loras.map(l => `
                <tr class="hover:bg-slate-800/30">
                  <td class="px-5 py-3 text-cyan-400 font-mono font-bold">${l.adapter_id}</td>
                  <td class="px-5 py-3 text-white font-sans">${l.base_model}</td>
                  <td class="px-5 py-3 text-slate-300 font-sans">${l.app_name}</td>
                  <td class="px-5 py-3 text-slate-400 font-mono text-[11px]">${l.adapter_path || 'dynamic'}</td>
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
              domBody.innerHTML = '<tr><td colspan="3" class="px-5 py-6 text-center text-slate-500 font-sans">No custom domains configured yet. Connect one with <code>openmodal domain add</code>!</td></tr>';
            } else {
              domBody.innerHTML = data.domains.map(d => `
                <tr class="hover:bg-slate-800/30">
                  <td class="px-5 py-3 text-cyan-400 font-mono font-bold">${escapeHtml(d.domain)}</td>
                  <td class="px-5 py-3 text-white font-sans">${escapeHtml(d.app_name)}/${escapeHtml(d.endpoint_name)}</td>
                  <td class="px-5 py-3 font-sans"><span class="px-2 py-0.5 rounded text-[11px] bg-emerald-950 text-emerald-400 border border-emerald-800">🔒 TLS Active</span></td>
                </tr>
              `).join('');
            }
          }
        } catch (e) {
          console.error("Dashboard refresh error:", e);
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
      let shellQueue = [];

      function appendShellText(text, cls = 'text-slate-300') {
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
          ? 'text-xs px-2 py-0.5 rounded-full bg-emerald-950 text-emerald-400 border border-emerald-800 font-mono'
          : 'text-xs px-2 py-0.5 rounded-full bg-amber-950 text-amber-400 border border-amber-800 font-mono';
      }

      function connectShellSocket(force = false) {
        if (shellSocket && (shellSocket.readyState === WebSocket.OPEN || shellSocket.readyState === WebSocket.CONNECTING)) {
          if (!force) return shellSocket;
          shellSocket.close();
        }
        const token = getApiKey();
        if (!token) {
          setShellStatus('Auth Required', false);
          appendShellText('\n[Shell] Save a member/admin API key above first to open a live container shell.\n', 'text-amber-400');
          return null;
        }
        const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        const url = `${proto}//${window.location.host}/ws/shell?token=${encodeURIComponent(token)}`;
        setShellStatus('Connecting...', false);
        const ws = new WebSocket(url);
        shellSocket = ws;

        ws.onopen = () => {
          setShellStatus('Connected (PTY)', true);
          while (shellQueue.length > 0) {
            ws.send(shellQueue.shift());
          }
        };
        ws.onmessage = (ev) => {
          appendShellText(ev.data, 'text-slate-200');
        };
        ws.onerror = () => {
          setShellStatus('Error', false);
        };
        ws.onclose = (ev) => {
          setShellStatus('Disconnected', false);
          appendShellText(`\n[Shell closed (code ${ev.code})]\n`, 'text-slate-500');
          if (shellSocket === ws) shellSocket = null;
        };
        return ws;
      }

      function runShellCommand() {
        const inp = document.getElementById('shell-input');
        const cmd = inp.value.trim();
        if (!cmd) return;
        appendShellText(`\n$ ${cmd}\n`, 'text-cyan-400');
        inp.value = '';

        const ws = connectShellSocket(false);
        if (!ws) return;
        const payload = cmd + '\n';
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(payload);
        } else {
          shellQueue.push(payload);
        }
      }

      setInterval(refresh, 3000);
      refresh();
    </script>
</body>
</html>
"""
    return HTMLResponse(content=html_content)
