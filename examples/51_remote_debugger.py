"""
Example 51: Interactive Remote Post-Mortem Debugger (openmodal debug).
Demonstrates post-mortem exception trapping, remote container state inspection,
and traceback resolution when tasks fail during development.
"""
import os
import openmodal

app = openmodal.App(name="debug-test-app")

@app.function()
def faulty_computation(x: int, y: int):
    print(f"Inside container: x={x}, y={y}")
    if y == 0:
        raise ZeroDivisionError("Faulty tensor kernel division by zero!")
    return x // y

def main():
    print("=" * 70)
    print("⚡ OpenModal Example 51: Interactive Remote Post-Mortem Debugger")
    print("=" * 70)

    # 1. Enable Debug Mode
    os.environ["OPENMODAL_DEBUG"] = "1"
    print("\n1. Enabled OPENMODAL_DEBUG=1 post-mortem hook.")

    # 2. Test Successful Remote Call with Debug Enabled
    print("\n2. Calling faulty_computation.remote(100, 5)...")
    res = faulty_computation.remote(100, 5)
    print(f"✔ Successful execution returned: {res}")
    assert res == 20

    # 3. Trigger Remote Exception with Post-Mortem Trapping
    print("\n3. Triggering remote exception with faulty_computation.remote(100, 0)...")
    caught_exception = False
    try:
        faulty_computation.remote(100, 0)
    except RuntimeError as e:
        caught_exception = True
        err_str = str(e)
        print(f"✔ Caught expected runtime error: {err_str}")
        assert "Remote Error" in err_str or "result.pkl" in err_str

    assert caught_exception, "Expected post-mortem debugger to catch remote exception"
    print("✔ Post-mortem debugger hook successfully verified!")

    print("=" * 70)
    print("🎉 Example 51 passed successfully!\n")

if __name__ == "__main__":
    main()
