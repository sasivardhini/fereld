"""
Example 28: Parameterized Class CLI Runner (fereld run script.py::Class.method)
Demonstrates invoking stateful class methods directly from the CLI with flag type casting,
automatic @enter() weight initialization, and remote execution.
"""

import sys
import subprocess
import fereld

app = fereld.App("example-class-cli")

@app.cls()
class SentimentModel:
    @fereld.enter()
    def load_model(self):
        print("🧠 [SentimentModel @enter] Initializing neural weights into VRAM...", flush=True)
        self.model_loaded = True

    def classify(self, text: str, threshold: float = 0.5) -> dict:
        is_positive = "fereld" in text.lower() or "rocks" in text.lower()
        return {
            "text": text,
            "threshold": threshold,
            "is_positive": is_positive,
            "confidence": 0.98
        }

if __name__ == "__main__":
    print("🚀 Testing fereld run script.py::SentimentModel.classify via CLI...")
    cmd = [
        sys.executable, "-m", "fereld.cli", "run",
        "examples/28_cli_class_method.py::SentimentModel.classify",
        "--text", "Fereld rocks",
        "--threshold", "0.75"
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    print("--- CLI STDOUT ---")
    print(res.stdout)
    if res.stderr:
        print("--- CLI STDERR ---")
        print(res.stderr)

    assert res.returncode == 0, f"CLI command failed with code {res.returncode}"
    assert "Initializing neural weights into VRAM" in res.stdout
    assert "'confidence': 0.98" in res.stdout
    print("🎉 Example 28 (Parameterized Class CLI Runner) PASSED perfectly!")

