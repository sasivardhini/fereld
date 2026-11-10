"""
Example 22: Ephemeral CLI Runner & @app.local_entrypoint()

Run directly from terminal using:
    openmodal run examples/22_cli_entrypoint.py --count 5 --tag "AI-Batch"
Or target specific remote function:
    openmodal run examples/22_cli_entrypoint.py::square_compute --num 9
"""

import openmodal

app = openmodal.App(name="cli-runner-demo")

@app.function()
def square_compute(num: int) -> int:
    print(f"🔢 [Remote Compute] Squaring {num} remotely...")
    return num * num

@app.local_entrypoint()
def main(count: int = 4, tag: str = "Default-Run"):
    print(f"🚀 [Local Entrypoint] Running with count={count}, tag='{tag}'...")
    print("Calling square_compute.remote(count)...")
    result = square_compute.remote(count)
    print(f"✔ Remote Result: {count}^2 = {result}")
    return {"tag": tag, "input": count, "squared": result}

