# Sandbox runtimes

## gVisor preview

For programmatic CPU sandboxes, Fereld supports an explicit gVisor execution option on trusted Linux workers with the Docker runsc runtime installed. Follow the official installation instructions at https://gvisor.dev/docs/user_guide/install/ and production guidance. Verify the runtime independently with Docker before joining the worker. The control plane only chooses workers advertising the requested runtime. The worker verifies the runtime again at launch and inspects the created container. No default-runtime fallback is allowed.

```python
import fereld

with fereld.Sandbox.create(runtime="gvisor", image="python:3.10-slim", timeout=90) as sandbox:
    result = sandbox.exec("python", "-c", "print(6 * 7)")
    assert result.wait() == 0
    print(result.stdout.read())
```

The gVisor preview uses no container networking, drops Linux capabilities, requests no-new-privileges, runs as UID/GID 65534, and applies the sandbox CPU, memory and PID limits. Use compatible images and writable directories such as /tmp. Sandbox images are fetched by the trusted host, not by the isolated container.

The default runtime remains Docker for existing trusted workloads. The legacy function sandbox="microvm" flag is still Docker hardening, not a real VM; it does not select this programmatic gVisor runtime. gVisor is an application-kernel sandbox, not a MicroVM. This integration does not establish that the entire platform is safe for untrusted multi-tenant workloads: normal function execution, image builds, host access, credentials, quotas, lifecycle cleanup and network policy still require independent security validation. Use dedicated worker hosts and approved images. The runsc job in CI tests a real sandbox and checks the runtime, UID and network configuration; it is not a penetration test.

## Rootless Docker

The worker controls Docker, and access to a normal Docker daemon is root on that machine. [Rootless Docker](https://docs.docker.com/engine/security/rootless/) runs the daemon as an ordinary user, so root inside a task is only that user on the host. Use a dedicated user without access to anything else. A task that escapes its container still gets everything that user can reach.

Install rootless Docker for the user that runs the worker, then start the worker as that user:

```sh
export DOCKER_HOST=unix:///run/user/$(id -u)/docker.sock
docker info --format '{{.SecurityOptions}}'   # must include rootless
fereld worker join <invite>
```

CPU and memory limits need cgroup v2 with those controllers delegated to the user. systemd leaves out `cpu` by default, and the [Docker guide](https://docs.docker.com/engine/security/rootless/tips/#limiting-resources) shows how to add it. A task that asks for a limit the daemon cannot enforce fails with an error. The worker prints a warning when it starts if the number of processes cannot be limited.

CI runs tasks, limits and an interactive shell this way. GPUs, gVisor and hosted apps have not been tested on rootless Docker.
