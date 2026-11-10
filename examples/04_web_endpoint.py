import openmodal
import time

app = openmodal.App("inference-api")

# Define a public scale-to-zero Webhook / REST endpoint
@app.web_endpoint(method="POST")
def predict(prompt: str = "default prompt", temperature: float = 0.7):
    import platform
    import time

    print(f"⚡ [Webhook Invocation] Processing prompt: '{prompt}' (temp: {temperature})")
    
    # Simulate AI Model Inference
    return {
        "model": "openmodal-v1",
        "input_prompt": prompt,
        "temperature": temperature,
        "response": f"AI completion for: {prompt.upper()}!",
        "executed_on": platform.node(),
        "timestamp": time.time()
    }

if __name__ == "__main__":
    print("\n👉 Web endpoint is registered with the control plane!")
    print("You can test it via curl:")
    print("curl -X POST http://localhost:8080/web/inference-api/predict \\")
    print("     -H 'Content-Type: application/json' \\")
    print("     -d '{\"prompt\": \"Hello OpenModal AI!\", \"temperature\": 0.9}'")

