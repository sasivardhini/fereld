# gVisor sandbox runtime preview

For programmatic CPU sandboxes, Fereld supports an explicit gVisor execution option on trusted Linux workers with the Docker runsc runtime installed. Follow the official installation instructions at https://gvisor.dev/docs/user_guide/install/ and production guidance. Verify the runtime independently with Docker before joining the worker. The control plane only chooses workers advertising the requested runtime. The worker verifies the runtime again at launch and inspects the created container. No default-runtime fallback is allowed.

```python
import fereld

with fereld.Sandbox.create(runtime="gvisor", image="python:3.10-slim", timeout=90) as sandbox:
    result = sandbox.exec("python", "-c", "print(6 * 7)")
    assert result.wait() == 0
    print(result.stdout.read())
```

The gVisor preview uses no container networking, drops Linux capabilities, requests no-new-privileges, runs as UID/GID 65534, and applies the sandbox CPU, memory and PID limits. Use compatible images and writable directories such as /tmp. Sandbox images are fetched by the trusted host, not by the isolated container.

The default runtime remains Docker for existing trusted workloads. The function flag sandbox="microvm" selects a Kata Containers or Firecracker Docker runtime and fails closed if neither is installed on the worker; it does not select this programmatic gVisor runtime. Kata and Firecracker have not been tested on a KVM host and are experimental. gVisor is an application-kernel sandbox, not a MicroVM. This integration does not establish that the entire platform is safe for untrusted multi-tenant workloads: normal function execution, image builds, host access, credentials, quotas, lifecycle cleanup and network policy still require independent security validation. Use dedicated worker hosts and approved images. The runsc job in CI tests a real sandbox and checks the runtime, UID and network configuration; it is not a penetration test.
