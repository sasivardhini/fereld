import fereld
import time

app = fereld.App("cron-pipeline")

# Automatically runs every 1 hour in the background
@app.function(schedule=fereld.Period(hours=1))
def background_cleanup():
    import platform
    now = time.strftime('%Y-%m-%d %H:%M:%S')
    print(f"[Cron Worker] Automated job executed at {now} on {platform.node()}")
    return {"status": "cleaned", "executed_at": now}

if __name__ == "__main__":
    print("Background cron job registered with Fereld Control Plane!")
    print("The scheduler will trigger it automatically every hour.")
    print(f"Check the dashboard at {fereld.config.control_plane_url}/dashboard to view live cron stats!")

