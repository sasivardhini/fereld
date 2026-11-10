import openmodal
import time

app = openmodal.App("model-serving")

# Stateful class with @openmodal.enter() lifecycle initialization
@app.cls(image="python:3.10-slim", gpu=False)
class LLMModel:
    def __init__(self, model_name: str = "Meta-Llama-3"):
        self.model_name = model_name
        self.weights_loaded = False

    @openmodal.enter()
    def load_heavy_weights(self):
        """Simulates loading 15GB model weights into GPU memory once."""
        print(f"🧠 Loading heavy weights for '{self.model_name}'...")
        time.sleep(1) # simulate weight loading
        self.weights_loaded = True
        print(f"✔ Weights successfully loaded in GPU memory!")

    @openmodal.method()
    def generate(self, prompt: str, max_tokens: int = 50):
        print(f"⚡ Generating response for prompt: '{prompt}'...")
        return {
            "model": self.model_name,
            "prompt": prompt,
            "completion": f"Generated token response for: {prompt.upper()}!",
            "warm_cache_active": self.weights_loaded
        }

if __name__ == "__main__":
    print("Testing Stateful Class Model with @openmodal.enter()...")
    model = LLMModel(model_name="Qwen-2.5-7B")

    # Invocations run the enter() lifecycle on initialization
    res = model.generate.remote("What is serverless compute?", max_tokens=100)
    print("\n🎉 Model Result:")
    print(res)

