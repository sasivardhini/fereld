"""
Example 20: Production Deployment App

Designed to be permanently deployed using:
    openmodal deploy examples/20_production_deploy_app.py
"""

import openmodal

app = openmodal.App(name="ai-service-prod")

@app.web_endpoint(method="POST")
def generate_prediction(data: dict) -> dict:
    prompt = data.get("prompt", "Hello world")
    return {
        "status": "success",
        "prompt": prompt,
        "prediction": f"Generated response for: '{prompt}'",
        "service": "OpenModal Serverless Inference"
    }

@app.function(schedule=openmodal.Period(seconds=120))
def health_monitor():
    import time
    print(f"💓 [Health Monitor] Periodic check at {time.strftime('%Y-%m-%d %H:%M:%S')}")
    return "healthy"

@app.function(cpu=2.0, memory="1Gi", retries=3)
def heavy_batch_processor(batch_id: str):
    print(f"⚡ Processing batch {batch_id} with 2 CPUs and 1Gi RAM...")
    return f"Batch {batch_id} completed successfully"

