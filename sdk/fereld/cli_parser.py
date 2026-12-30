"""Command-line arguments for the `fereld` command."""
from __future__ import annotations

import argparse

from .compose_import import add_import_parser
from .hosting import add_host_parser
from .verify_cli import ShowVersion, add_verify_arguments


def build_parser() -> tuple[argparse.ArgumentParser, dict[str, argparse.ArgumentParser]]:
    """Returns the parser and its subcommand parsers by name."""
    parser = argparse.ArgumentParser(prog="fereld", description="Fereld command-line client")
    parser.add_argument("--version", action=ShowVersion, package="fereld")
    subparsers = parser.add_subparsers(dest="command")

    # fereld run <script.py> [--args...]
    run_parser = subparsers.add_parser("run", help="Run a function or local entrypoint with CLI arguments")
    run_parser.add_argument("target", help="Script to run (e.g. app.py or app.py::my_func)")

    # fereld deploy
    deploy_parser = subparsers.add_parser("deploy", help="Deploy a Fereld app script or fereld.yaml manifest")
    deploy_parser.add_argument("script", help="Path to Python script or fereld.yaml manifest")
    deploy_parser.add_argument("--dry-run", action="store_true", help="Plan manifest deployment without applying")
    deploy_parser.add_argument("--repair", action="store_true", help="Manifest: redeploy drifted stateless components (data-bearing ones are only reported)")
    deploy_parser.add_argument("--rollback-on-failure", action="store_true", help="Manifest: on a partial failure, compensate and return to the last healthy revision")

    drift_parser = subparsers.add_parser("drift", help="Compare a deployed fereld.yaml stack against what is actually running")
    drift_parser.add_argument("target", help="Path to fereld.yaml or a deployed stack name")
    drift_parser.add_argument("--json", action="store_true", help="Print the raw drift report as JSON")

    rollback_parser = subparsers.add_parser("rollback", help="Roll a fereld.yaml stack back to its previous revision (data is not rolled back)")
    rollback_parser.add_argument("target", help="Stack name or fereld.yaml path")
    rollback_parser.add_argument("--yes", action="store_true", help="Skip the confirmation prompt")
    rollback_parser.add_argument("--json", action="store_true")

    teardown_parser = subparsers.add_parser("teardown", help="Tear down a deployed fereld.yaml stack (keeps databases and volumes)")
    teardown_parser.add_argument("target", help="Deployed stack name or path to its fereld.yaml")
    teardown_parser.add_argument("--delete-data", action="store_true",
                                 help="Also delete data-bearing services (databases, vector DBs, storage, apps with volumes) and all volumes")
    teardown_parser.add_argument("--yes", action="store_true", help="Do not prompt for confirmation")
    teardown_parser.add_argument("--json", action="store_true", help="Print the raw teardown report as JSON")

    # fereld app
    app_parser = subparsers.add_parser("app", help="Manage deployed Fereld apps")
    app_sub = app_parser.add_subparsers(dest="app_cmd")
    app_sub.add_parser("list", help="List all deployed apps, webhooks, and cron jobs")
    app_stop_p = app_sub.add_parser("stop", help="Stop and undeploy an app")
    app_stop_p.add_argument("name", help="Name of app to undeploy")

    # fereld cancel <task_id>
    cancel_parser = subparsers.add_parser("cancel", help="Cancel a running or queued task")
    cancel_parser.add_argument("task_id", help="Task ID to cancel")

    # fereld ps
    subparsers.add_parser("ps", help="List active running tasks and containers across cluster")

    # fereld logs <task_id>
    logs_parser = subparsers.add_parser("logs", help="Display or stream execution logs for a task")
    logs_parser.add_argument("task_id", help="Task ID to inspect")
    logs_parser.add_argument("--follow", "-f", action="store_true", help="Stream logs live over WebSocket")

    # fereld volume
    vol_parser = subparsers.add_parser("volume", help="Manage persistent shared volumes")
    vol_sub = vol_parser.add_subparsers(dest="volume_cmd")

    vol_ls = vol_sub.add_parser("ls", help="List files in a volume")
    vol_ls.add_argument("name", help="Volume name")
    vol_ls.add_argument("--path", default="", help="Subpath inside volume")

    vol_put = vol_sub.add_parser("put", help="Upload a file into a volume")
    vol_put.add_argument("name", help="Volume name")
    vol_put.add_argument("local_path", help="Local file path")
    vol_put.add_argument("remote_path", nargs="?", default="", help="Destination path in volume")

    vol_get = vol_sub.add_parser("get", help="Download a file from a volume")
    vol_get.add_argument("name", help="Volume name")
    vol_get.add_argument("remote_path", help="Path in volume")
    vol_get.add_argument("local_path", help="Local destination path")

    vol_rm = vol_sub.add_parser("rm", help="Delete a file or directory from a volume")
    vol_rm.add_argument("name", help="Volume name")
    vol_rm.add_argument("remote_path", help="Path in volume to delete")

    subparsers.add_parser("setup", help="Start a private local control plane and Docker worker")
    subparsers.add_parser("stop", help="Stop this user's local Fereld services without deleting data")
    worker_parser = subparsers.add_parser("worker", help="Enroll and manage trusted Docker workers")
    worker_sub = worker_parser.add_subparsers(dest="worker_cmd", required=True)
    worker_sub.add_parser("invite", help="Mint one single-use worker invitation valid for five minutes")
    withdraw = worker_sub.add_parser("withdraw", help="Invalidate an invitation before enrollment")
    withdraw.add_argument("invitation_id")
    verify = worker_sub.add_parser("verify", help="Run a small Docker workload in the selected region")
    verify.add_argument("--region", default="local")
    revoke = worker_sub.add_parser("revoke", help="Disconnect and revoke an enrolled worker")
    revoke.add_argument("worker_id")
    w_join = worker_sub.add_parser("join", help="Enroll or reconnect a worker in the foreground")
    transport = w_join.add_mutually_exclusive_group(required=True)
    transport.add_argument("--ssh", help="Trusted SSH destination running fereld setup on port 8080")
    transport.add_argument("--server", help="HTTPS control plane origin or loopback URL")
    w_join.add_argument("--token", metavar="FILE", help="Read the invitation from a private file instead of prompting")
    w_join.add_argument("--max-containers", type=int, default=4, help="Max concurrent container executions")
    w_join.add_argument("--region", default="local", help="Worker geographic region tag (e.g. 'local', 'us-east', 'eu-west')")

    # fereld shell
    shell_parser = subparsers.add_parser("shell", help="Launch an interactive terminal shell inside a remote container")
    shell_parser.add_argument("--image", default="python:3.10-slim", help="Container base image")
    shell_parser.add_argument("--gpu", default="false", help="Request GPU hardware (e.g. apple, 4090, a100, true)")

    # fereld tunnel
    tunnel_parser = subparsers.add_parser("tunnel", help="Forward a remote container port to localhost")
    tunnel_parser.add_argument("port", type=int, help="Port to expose/forward (e.g. 8000)")
    tunnel_parser.add_argument("--image", default="python:3.10-slim", help="Container base image")
    tunnel_parser.add_argument("--gpu", default="false", help="Request GPU hardware")

    # fereld secret
    secret_parser = subparsers.add_parser("secret", help="Manage encrypted environment secrets")
    secret_sub = secret_parser.add_subparsers(dest="secret_cmd")

    set_parser = secret_sub.add_parser("set", help="Create or update a secret")
    set_parser.add_argument("name", help="Secret name (e.g. huggingface-key)")
    set_parser.add_argument("pairs", nargs="+", help="KEY=VALUE pairs (e.g. HF_TOKEN=hf_xxx)")

    secret_sub.add_parser("list", help="List all named secrets")

    del_parser = secret_sub.add_parser("delete", help="Delete a secret")
    del_parser.add_argument("name", help="Secret name to delete")

    # fereld service
    service_parser = subparsers.add_parser("service", help="Managed services (of a fereld.yaml stack, or standalone)")
    service_sub = service_parser.add_subparsers(dest="service_cmd")
    uri_parser = service_sub.add_parser("uri", help="Print a managed service's connection URI (contains its password)")
    uri_parser.add_argument("stack", nargs="?", help="Manifest (stack) name")
    uri_parser.add_argument("service", nargs="?", help="Service name in fereld.yaml, e.g. db")
    uri_parser.add_argument("--id", dest="service_id", help="Service id (svc_...) of a standalone service from `POST /v1/hosting/services`")
    uri_parser.add_argument("--host", action="store_true",
                            help="Print the URI published on the control-plane host instead of the in-network one")
    uri_parser.add_argument("--json", action="store_true", help="Print every connection field as JSON")

    # fereld status
    status_parser = subparsers.add_parser("status", help="Show cluster status, workers, and tasks")
    status_parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    init_parser = subparsers.add_parser("init", help="Generate a starter fereld.yaml universal manifest")
    init_parser.add_argument("--template", default="", help="Stack template name (e.g. private-rag, nextjs-ai-saas)")
    init_parser.add_argument("--list", action="store_true", help="List available complete AI stack templates")
    doctor_parser = subparsers.add_parser("doctor", help="Check local environment, Docker, GPU, and control plane")
    doctor_parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    doctor_parser.add_argument("--host-project", help="Check recovery readiness of a Git-backed Compose project")
    doctor_parser.add_argument("--database", help="PostgreSQL service for the Compose recovery check")

    scan_parser = subparsers.add_parser("scan", help="Scan an existing Docker Compose project for recovery readiness")
    scan_parser.add_argument("target", nargs="?", default=".", help="Compose file or project directory")
    scan_parser.add_argument("--json", action="store_true", help="Output scan results as JSON")

    rep_parser = subparsers.add_parser("report", help="Generate a recovery readiness & evidence report")
    rep_parser.add_argument("target", nargs="?", default=".", help="Compose file or project directory")
    rep_parser.add_argument("--json", action="store_true", help="Output report as JSON")
    rep_parser.add_argument("--out", default="", help="Optional output file path")

    vai_parser = subparsers.add_parser("verify-ai", help="Run AI quality, permission, citation, and regression checks")
    add_verify_arguments(vai_parser)

    agency_parser = subparsers.add_parser("agency-summary", help="Summarize latest AI verification runs across all client suites")
    agency_parser.add_argument("--history-dir", default="", help="Root directory for AI verification history")
    agency_parser.add_argument("--json", action="store_true", help="Output summary as JSON")
    plan_parser = subparsers.add_parser("plan", help="Dry-run plan a fereld.yaml manifest")
    plan_parser.add_argument("manifest", help="Path to fereld.yaml")

    # fereld test [pattern]
    test_parser = subparsers.add_parser("test", help="Run Fereld regression test suite across examples")
    test_parser.add_argument("pattern", nargs="?", default="*", help="Pattern filter for examples (e.g. 01*, *gpu*)")
    test_parser.add_argument("--stop-on-fail", action="store_true", help="Stop execution immediately on first failure")

    # fereld login [--server URL] [--token KEY]
    login_parser = subparsers.add_parser("login", help="Authenticate with Fereld Control Plane and save credentials")
    login_parser.add_argument("--server", default=None, help="Fereld control plane URL (default: http://localhost:8080)")
    login_parser.add_argument("--token", default=None, help="API Key / Token for Fereld")

    # fereld token set <token>
    token_parser = subparsers.add_parser("token", help="Manage authentication token and RBAC API keys")
    token_sub = token_parser.add_subparsers(dest="token_cmd")
    token_set = token_sub.add_parser("set", help="Set active authentication token in local config")
    token_set.add_argument("token", help="Fereld API Key / Token")
    token_set.add_argument("--server", default=None, help="Fereld control plane URL")

    token_sub.add_parser("list", help="List all active API keys and RBAC roles")
    token_create_parser = token_sub.add_parser("create", help="Create a new scoped API key")
    token_create_parser.add_argument("name", help="Name/description for key")
    token_create_parser.add_argument("--role", default="member", choices=["admin", "member", "read_only"], help="Role permission")
    token_create_parser.add_argument("--org", default="default-org", help="Organization ID")
    token_revoke_parser = token_sub.add_parser("revoke", help="Revoke an API key")
    token_revoke_parser.add_argument("key_id", help="API Key ID to revoke")

    # fereld org
    org_parser = subparsers.add_parser("org", help="Manage multi-tenant organizations")
    org_sub = org_parser.add_subparsers(dest="org_cmd")
    org_sub.add_parser("list", help="List all organizations")
    org_create_p = org_sub.add_parser("create", help="Create a new organization")
    org_create_p.add_argument("name", help="Organization name")

    # fereld usage
    usage_parser = subparsers.add_parser("usage", help="Show compute usage per app")
    usage_parser.add_argument("--app", default=None, help="Filter usage by application name")

    # fereld launch jupyter [--port 8888] [--gpu apple] [--image python:3.10-slim]
    launch_parser = subparsers.add_parser("launch", help="Launch interactive developer services (e.g. jupyter)")
    launch_sub = launch_parser.add_subparsers(dest="launch_target")
    jupyter_parser = launch_sub.add_parser("jupyter", help="Launch one-click GPU Jupyter Lab notebook")
    jupyter_parser.add_argument("--port", type=int, default=8888, help="Port to forward jupyter notebook to")
    jupyter_parser.add_argument("--gpu", default="apple", help="GPU hardware device (apple, 4090, a100, true, false)")
    jupyter_parser.add_argument("--image", default="python:3.10-slim", help="Container base image")

    # fereld workflow
    wf_parser = subparsers.add_parser("workflow", help="Inspect DAG workflows and pipeline runs")
    wf_sub = wf_parser.add_subparsers(dest="wf_cmd")
    wf_sub.add_parser("list", help="List all workflow pipeline executions")
    wf_show = wf_sub.add_parser("show", help="Inspect a specific workflow execution")
    wf_show.add_argument("workflow_id", help="Workflow ID to inspect")

    # fereld metrics
    subparsers.add_parser("metrics", help="Display live Prometheus and OpenTelemetry cluster metrics")

    # fereld autoscale
    as_parser = subparsers.add_parser("autoscale", help="Manage cloud-bursting autoscaler")
    as_sub = as_parser.add_subparsers(dest="autoscale_cmd")
    as_sub.add_parser("status", help="Show autoscaler status and cloud workers")
    as_sub.add_parser("trigger", help="Trigger an immediate scaling evaluation")

    # fereld artifact
    art_parser = subparsers.add_parser("artifact", help="Manage content-addressable model artifacts")
    art_sub = art_parser.add_subparsers(dest="art_cmd")
    art_sub.add_parser("list", help="List registered model artifacts")
    art_show_p = art_sub.add_parser("show", help="Show artifact files and metadata")
    art_show_p.add_argument("name", help="Artifact name")
    art_show_p.add_argument("--version", default="latest", help="Artifact version")
    art_restore = art_sub.add_parser("restore", help="Verify and restore a complete artifact into a new directory")
    art_restore.add_argument("name")
    art_restore.add_argument("destination")
    art_restore.add_argument("--version", required=True, help="Artifact version tag")
    art_up_p = art_sub.add_parser("upload", help="Upload a file or directory into artifact hub")
    art_up_p.add_argument("name", help="Artifact name")
    art_up_p.add_argument("path", help="Local file or directory path")
    art_up_p.add_argument("--version", default="v1", help="Artifact version tag")

    # fereld cluster
    clust_parser = subparsers.add_parser("cluster", help="Manage cluster and high-availability nodes")
    clust_sub = clust_parser.add_subparsers(dest="clust_cmd")
    clust_sub.add_parser("ha", help="Show control plane HA clustering status and leader election")

    # fereld billing
    bill_parser = subparsers.add_parser("billing", help="Manage cloud credits and multi-tenant wallet")
    bill_sub = bill_parser.add_subparsers(dest="billing_cmd")
    bill_status_p = bill_sub.add_parser("status", help="Show wallet balance and recent transactions")
    bill_status_p.add_argument("--org", default="default-org", help="Organization ID")
    bill_topup_p = bill_sub.add_parser("topup", help="Add credits to wallet")
    bill_topup_p.add_argument("amount", type=float, help="Amount in USD to top up")
    bill_topup_p.add_argument("--org", default="default-org", help="Organization ID")

    # fereld llm
    llm_parser = subparsers.add_parser("llm", help="Manage OpenAI-compatible LLM serving engines")
    llm_sub = llm_parser.add_subparsers(dest="llm_cmd")
    llm_sub.add_parser("list", help="List registered LLM models")

    # fereld sandbox
    sb_parser = subparsers.add_parser("sandbox", help="Manage programmatic agentic sandboxes")
    sb_sub = sb_parser.add_subparsers(dest="sandbox_cmd")
    sb_list_p = sb_sub.add_parser("list", help="List active sandboxes")
    sb_list_p.add_argument("--app", default=None, help="Filter by application name")

    # fereld lora
    lora_parser = subparsers.add_parser("lora", help="Manage dynamic LoRA adapters")
    lora_sub = lora_parser.add_subparsers(dest="lora_cmd")
    lora_sub.add_parser("list", help="List registered LoRA adapters")

    # fereld domain
    dom_parser = subparsers.add_parser("domain", help="Manage custom vanity domains and automated TLS")
    dom_sub = dom_parser.add_subparsers(dest="domain_cmd")
    dom_sub.add_parser("list", help="List custom domains")
    dom_add_p = dom_sub.add_parser("add", help="Connect custom vanity domain")
    dom_add_p.add_argument("domain", help="Domain name (e.g. api.mycompany.com)")
    dom_add_p.add_argument("--app", required=True, help="Target application name")
    dom_add_p.add_argument("--endpoint", required=True, help="Target function or ASGI app")
    dom_rm_p = dom_sub.add_parser("remove", help="Disconnect custom domain")
    dom_rm_p.add_argument("domain", help="Domain name to remove")

    # fereld debug
    debug_parser = subparsers.add_parser("debug", help="Run script with interactive remote post-mortem debugger")
    debug_parser.add_argument("target", help="Script to debug (e.g. app.py)")

    add_host_parser(subparsers)
    add_import_parser(subparsers)
    return parser, dict(subparsers.choices)
