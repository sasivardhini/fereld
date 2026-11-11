"""
Example 49: Programmatic Agentic Sandboxes (openmodal.Sandbox).
Demonstrates Modal-style programmatic container creation, live command execution,
streamed stdout/stderr capture, and clean container termination.
"""
import time
import openmodal

def main():
    print("=" * 70)
    print("⚡ OpenModal Example 49: Programmatic Agentic Sandboxes (Sandbox.create)")
    print("=" * 70)

    # 1. Programmatically Create Sandbox Container
    print("\n1. Booting programmatic sandbox container (python:3.10-slim)...")
    start = time.time()
    sb = openmodal.Sandbox.create(
        image="python:3.10-slim",
        timeout=300,
        cpu=1.0,
        memory="2GiB"
    )
    boot_time = time.time() - start
    print(f"✔ Sandbox created successfully: {sb.sandbox_id} in {boot_time:.2f}s")

    try:
        # 2. Execute Shell Command
        print("\n2. Executing shell command inside sandbox: `uname -a`...")
        proc1 = sb.exec("uname", "-a")
        stdout1 = proc1.stdout.read().strip()
        exit_code1 = proc1.wait()
        print(f"✔ Exit Code: {exit_code1}")
        print(f"✔ Sandbox Kernel: {stdout1}")
        assert exit_code1 == 0
        assert "Linux" in stdout1

        # 3. Execute Python Code with Stdout & Stderr Capture
        print("\n3. Executing Python script inside sandbox with stdout/stderr capture...")
        py_code = (
            "import sys, platform\n"
            "print(f'Hello from Python {platform.python_version()} inside sandbox!')\n"
            "sys.stderr.write('Diagnostic warning trace on stderr.\\n')\n"
        )
        proc2 = sb.exec("python", "-c", py_code)
        stdout2 = proc2.stdout.read().strip()
        stderr2 = proc2.stderr.read().strip()
        exit_code2 = proc2.wait()

        print(f"✔ Exit Code: {exit_code2}")
        print(f"✔ Captured Stdout: {stdout2}")
        print(f"✔ Captured Stderr: {stderr2}")
        assert exit_code2 == 0
        assert "inside sandbox" in stdout2
        assert "Diagnostic warning" in stderr2

        # 4. Context Manager Verification
        print("\n4. Testing context manager auto-termination...")
        with openmodal.Sandbox.create(image="python:3.10-slim") as sb2:
            proc3 = sb2.exec("python", "-c", "print(42 * 2)")
            val = proc3.stdout.read().strip()
            print(f"✔ Ephemeral sandbox computation: {val}")
            assert val == "84"
        print("✔ Ephemeral sandbox exited & auto-terminated cleanly!")

    finally:
        # 5. Terminate primary sandbox
        print("\n5. Terminating primary sandbox...")
        sb.terminate()
        print(f"✔ Sandbox {sb.sandbox_id} terminated.")

    print("=" * 70)
    print("🎉 Example 49 passed successfully!\n")

if __name__ == "__main__":
    main()

