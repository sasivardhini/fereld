import os
import time
import uuid
import json
import urllib.request
import urllib.error
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from .config import config

class StepNode:
    """Represents a single step in a DAG workflow pipeline."""
    def __init__(self, func: Any, args: tuple = (), kwargs: dict = None, name: Optional[str] = None, retries: int = 1):
        self.step_id = f"step-{uuid.uuid4().hex[:8]}"
        self.func = func
        self.args = list(args)
        self.kwargs = dict(kwargs or {})
        self.name = name or getattr(func, "name", getattr(func, "__name__", "step"))
        self.retries = retries
        self.result: Any = None
        self.duration: float = 0.0
        self.status: str = "PENDING"  # PENDING, RUNNING, COMPLETED, FAILED

    def get_dependencies(self) -> List["StepNode"]:
        """Finds any StepNodes passed as arguments or keyword arguments."""
        deps: List[StepNode] = []
        for a in self.args:
            if isinstance(a, StepNode) and a not in deps:
                deps.append(a)
        for v in self.kwargs.values():
            if isinstance(v, StepNode) and v not in deps:
                deps.append(v)
        return deps

    def resolve_inputs(self) -> Tuple[tuple, dict]:
        """Replaces StepNode references in args/kwargs with their evaluated results."""
        resolved_args = []
        for a in self.args:
            if isinstance(a, StepNode):
                resolved_args.append(a.result)
            else:
                resolved_args.append(a)

        resolved_kwargs = {}
        for k, v in self.kwargs.items():
            if isinstance(v, StepNode):
                resolved_kwargs[k] = v.result
            else:
                resolved_kwargs[k] = v

        return tuple(resolved_args), resolved_kwargs

class Workflow:
    """Orchestrates directed acyclic graph (DAG) pipelines with dependency tracking and step retries."""
    def __init__(self, app: Any, name: Optional[str] = None, retries: int = 2):
        self.app = app
        self.name = name or f"wf-{uuid.uuid4().hex[:8]}"
        self.retries = retries

    @staticmethod
    def _recovery_deadline() -> float:
        # How long a running workflow waits out a control-plane restart before giving up.
        return time.time() + float(os.getenv("FERELD_WORKFLOW_RECOVERY_SECONDS", "300"))

    def _notify_control_plane(self, path: str, method: str = "POST", data: Optional[dict] = None) -> dict:
        url = f"{config.control_plane_url}{path}"
        headers = {
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "Fereld-SDK"
        }
        body = json.dumps(data).encode("utf-8") if data is not None else None
        deadline = self._recovery_deadline()
        delay = 0.5
        while True:
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=5) as res:
                    return json.loads(res.read().decode())
            except urllib.error.HTTPError as e:
                if e.code not in (502, 503, 504) or time.time() >= deadline:
                    raise
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                if time.time() >= deadline:
                    raise
            # These status updates are idempotent, so they are re-sent until the control plane is back.
            time.sleep(delay)
            delay = min(delay * 2, 5.0)

    def _run_step(self, node: "StepNode", call_args: tuple, call_kwargs: dict) -> Any:
        """Runs one step. A control-plane outage before the step was submitted is waited out and
        does not use up the step's retries; the step's earlier, committed steps are never re-run."""
        from .function import ControlPlaneUnavailable

        deadline = self._recovery_deadline()
        delay = 0.5
        while True:
            try:
                if hasattr(node.func, "remote"):
                    return node.func.remote(*call_args, **call_kwargs)
                if callable(node.func):
                    return node.func(*call_args, **call_kwargs)
                raise ValueError(f"Step function {node.func} is not callable")
            except ControlPlaneUnavailable as e:
                if time.time() >= deadline:
                    raise
                print(f"    Control plane unavailable while starting '{node.name}' ({str(e).splitlines()[0]}); waiting...")
                time.sleep(delay)
                delay = min(delay * 2, 5.0)

    def run_dag(self, terminal_nodes: Any) -> Any:
        """Executes the DAG of steps in topological dependency order."""
        workflow_id = f"wf-{uuid.uuid4().hex[:8]}"
        start_time = time.time()

        # Collect all reachable StepNodes
        all_nodes: Set[StepNode] = set()

        def _traverse(node: Any):
            if isinstance(node, StepNode):
                if node not in all_nodes:
                    all_nodes.add(node)
                    for dep in node.get_dependencies():
                        _traverse(dep)
            elif isinstance(node, (list, tuple)):
                for item in node:
                    _traverse(item)
            elif isinstance(node, dict):
                for v in node.values():
                    _traverse(v)

        _traverse(terminal_nodes)
        if not all_nodes or len({node.name for node in all_nodes}) != len(all_nodes):
            raise ValueError("A workflow must contain steps with distinct names")

        # Topological sorting (Kahn's algorithm)
        in_degree: Dict[StepNode, int] = {node: len(node.get_dependencies()) for node in all_nodes}
        dependents: Dict[StepNode, List[StepNode]] = {node: [] for node in all_nodes}
        for node in all_nodes:
            for dep in node.get_dependencies():
                dependents[dep].append(node)

        # Register workflow with control plane
        self._notify_control_plane("/v1/workflows", method="POST", data={
            "workflow_id": workflow_id,
            "name": self.name,
            "app_name": self.app.name,
            "status": "RUNNING"
        })

        total_steps = len(all_nodes)
        print(f"\n\033[35m[Fereld Workflow: {self.name}]\033[0m Starting DAG execution ({total_steps} step{'s' if total_steps != 1 else ''}) [ID: {workflow_id[:10]}]...")

        completed_count = 0
        queue = [n for n, deg in in_degree.items() if deg == 0]

        while queue:
            current_node = queue.pop(0)
            completed_count += 1
            node_name = current_node.name

            # Resolve upstream results into arguments
            call_args, call_kwargs = current_node.resolve_inputs()

            step_start = time.time()
            current_node.status = "RUNNING"
            print(f"  (Step {completed_count}/{total_steps}) Executing \033[1m{node_name}\033[0m...")

            self._notify_control_plane(
                f"/v1/workflows/{workflow_id}/steps/{node_name}",
                method="PATCH",
                data={"status": "RUNNING"}
            )

            # Step execution with retries
            success = False
            last_err = None
            for attempt in range(1, current_node.retries + 2):
                try:
                    res = self._run_step(current_node, call_args, call_kwargs)

                    current_node.result = res
                    current_node.status = "COMPLETED"
                    current_node.duration = round(time.time() - step_start, 2)
                    success = True
                    break
                except Exception as e:
                    last_err = e
                    if attempt <= current_node.retries:
                        print(f"    Step '{node_name}' failed ({e}). Retrying ({attempt}/{current_node.retries})...")
                        time.sleep(0.5)

            if not success:
                current_node.status = "FAILED"
                self._notify_control_plane(
                    f"/v1/workflows/{workflow_id}/steps/{node_name}",
                    method="PATCH",
                    data={
                        "status": "FAILED",
                        "duration_seconds": round(time.time() - step_start, 2),
                        "error": str(last_err)
                    }
                )
                self._notify_control_plane(
                    f"/v1/workflows/{workflow_id}/complete",
                    method="PATCH",
                    data={"status": "FAILED"}
                )
                raise RuntimeError(f"Workflow '{self.name}' step '{node_name}' failed after {current_node.retries + 1} attempts: {last_err}")

            # Notify step completion
            res_preview = str(current_node.result)[:200]
            self._notify_control_plane(
                f"/v1/workflows/{workflow_id}/steps/{node_name}",
                method="PATCH",
                data={
                    "status": "COMPLETED",
                    "duration_seconds": current_node.duration,
                    "result_json": json.dumps(res_preview)
                }
            )
            print(f"  (Step {completed_count}/{total_steps}) \033[32m{node_name}\033[0m completed in {current_node.duration}s")

            # Unlock dependents
            for downstream in dependents[current_node]:
                in_degree[downstream] -= 1
                if in_degree[downstream] == 0:
                    queue.append(downstream)

        if completed_count != total_steps:
            raise ValueError(f"Workflow '{self.name}' contains an unresolved dependency cycle")

        # Mark workflow complete
        total_duration = round(time.time() - start_time, 2)
        self._notify_control_plane(
            f"/v1/workflows/{workflow_id}/complete",
            method="PATCH",
            data={"status": "COMPLETED"}
        )
        print(f"\033[32mWorkflow '{self.name}' ({workflow_id[:10]}) COMPLETED successfully in {total_duration}s!\033[0m\n")

        # Resolve terminal node result
        if isinstance(terminal_nodes, StepNode):
            return terminal_nodes.result
        elif isinstance(terminal_nodes, (list, tuple)):
            return [n.result if isinstance(n, StepNode) else n for n in terminal_nodes]
        elif isinstance(terminal_nodes, dict):
            return {k: (v.result if isinstance(v, StepNode) else v) for k, v in terminal_nodes.items()}
        return terminal_nodes

class WorkflowFunction:
    """Wrapper for @app.workflow() decorated functions."""
    def __init__(self, app: Any, fn: Callable, name: Optional[str] = None):
        self.app = app
        self.fn = fn
        self.name = name or fn.__name__
        self.workflow = Workflow(app, name=self.name)

    def __call__(self, *args, **kwargs) -> Any:
        return self.run(*args, **kwargs)

    def run(self, *args, **kwargs) -> Any:
        terminal_nodes = self.fn(*args, **kwargs)
        return self.workflow.run_dag(terminal_nodes)

    def remote(self, *args, **kwargs) -> Any:
        return self.run(*args, **kwargs)
