import fereld
import time

app = fereld.App("inference-api")

# Define a public scale-to-zero Webhook / REST endpoint
@app.web_endpoint(method="POST")
def predict(prompt: str = "default prompt", temperature: float = 0.7):
    import platform

    print(f"[Webhook Invocation] Processing prompt: '{prompt}' (temp: {temperature})")

    # Simulate AI Model Inference
    return {
        "model": "fereld-v1",
        "input_prompt": prompt,
        "temperature": temperature,
        "response": f"AI completion for: {prompt.upper()}!",
        "executed_on": platform.node(),
        "timestamp": time.time()
    }

if __name__ == "__main__":
    print("\nWeb endpoint is registered with the control plane!")
    print("You can test it via curl:")
    print(f"curl -X POST {fereld.config.control_plane_url}/web/inference-api/predict \\")
    print("     -H 'Content-Type: application/json' \\")
    print("     -d '{\"prompt\": \"Hello Fereld AI!\", \"temperature\": 0.9}'")

