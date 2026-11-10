import openmodal
import time

app = openmodal.App("cron-pipeline")

# Automatically runs every 10 seconds in the background
@app.function(schedule=openmodal.Period(seconds=10))
def background_cleanup():
    import time
    import platform
    now = time.strftime('%Y-%m-%d %H:%M:%S')
    print(f"⏰ [Cron Worker] Automated job executed at {now} on {platform.node()}")
    return {"status": "cleaned", "executed_at": now}

if __name__ == "__main__":
    print("👉 Background cron job registered with OpenModal Control Plane!")
    print("The scheduler will trigger it automatically every 10 seconds.")
    print("Check the dashboard at http://localhost:8080/dashboard to view live cron stats!")

