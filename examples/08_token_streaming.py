"""
OpenModal Example 08: Real-Time LLM Token Streaming via remote_gen()
Demonstrates streaming yielded tokens in real time from a remote serverless container over WebSockets.
"""

import time
import openmodal

app = openmodal.App(name="llm-streaming-app")

@app.function(image="python:3.10-slim")
def generate_llm_response(prompt: str):
    """
    Simulates an LLM token generation stream inside the remote container.
    Yields tokens one by one with simulated inference latency.
    """
    print(f"🤖 [Remote Container] Generating completion for prompt: '{prompt}'...")
    tokens = [
        "OpenModal ", "is ", "a ", "lightning-fast, ", "zero-cost, ", 
        "bring-your-own-hardware ", "serverless ", "cloud ", "platform!\n",
        "It ", "supports ", "real-time ", "token ", "streaming, ",
        "warm ", "containers, ", "and ", "distributed ", "volumes."
    ]
    
    for token in tokens:
        time.sleep(0.08)  # Simulated token generation latency
        yield token

if __name__ == "__main__":
    print("=" * 65)
    print("🚀 [OpenModal] Testing Real-Time LLM Token Streaming (.remote_gen)")
    print("=" * 65)

    prompt = "Why choose OpenModal?"
    print(f"User Prompt: {prompt}\n")
    print("Streaming Response: ", end="", flush=True)

    start_time = time.time()
    token_count = 0

    # Consume the remote generator in real time
    for token in generate_llm_response.remote_gen(prompt):
        print(token, end="", flush=True)
        token_count += 1

    total_time = time.time() - start_time
    print("\n" + "=" * 65)
    print(f"✔ Stream Completed: Received {token_count} tokens in {total_time:.2f}s ({token_count / total_time:.1f} tokens/sec)")
    print("=" * 65)

