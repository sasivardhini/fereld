"""Deterministic workflow definitions loaded by the Temporal worker."""
import asyncio

from temporalio import workflow


@workflow.defn
class OpenModalTimerWorkflow:
    @workflow.run
    async def run(self, durations: list[int]) -> list[int]:
        for seconds in durations:
            await asyncio.sleep(seconds)
        return durations


async def main() -> None:
    import signal
    from .agent_platform import TemporalWorkflowAdapter

    worker = await TemporalWorkflowAdapter.create_temporal_worker()
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, shutdown.set)
    async with worker:
        await shutdown.wait()


if __name__ == "__main__":
    asyncio.run(main())
