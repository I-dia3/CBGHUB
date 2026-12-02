"""Background worker: ``python -m app.worker`` (Compose service ``worker``, same image as ``api``).

Claims ``index_jobs`` with ``FOR UPDATE SKIP LOCKED`` (several workers are
safe) and indexes synced projects incrementally. Logs ids and counts only.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket

import time

from app.ai import audits, indexer
from app.config import Settings
from app.logging import configure_logging
from app.main import build_context

log = logging.getLogger("cbg.worker")


async def main() -> None:
    configure_logging()
    settings = Settings()
    ctx = build_context(settings)
    embedder = ctx.embedder
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows dev shells
            pass
    log.info("worker started", extra={"cbg": {"worker": worker_id, "model_id": embedder.model_id}})
    housekept = 0.0
    try:
        while not stop.is_set():
            try:
                # Index jobs first; background reviews only when indexing is idle (Phase 04 §2.2).
                ran = await indexer.run_pending(ctx, embedder, worker_id, limit=10)
                if ran == 0:
                    ran = await audits.run_pending(ctx, worker_id, limit=2)
                if time.monotonic() - housekept > 3600:
                    housekept = time.monotonic()
                    await audits.housekeeping(ctx)
            except Exception:  # noqa: BLE001 - keep the worker alive; the job records its own failure
                log.exception("worker loop error")
                ran = 0
            if ran == 0:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=settings.cbg_worker_poll_seconds)
                except TimeoutError:
                    pass
    finally:
        await ctx.engine.dispose()
        log.info("worker stopped", extra={"cbg": {"worker": worker_id}})


if __name__ == "__main__":
    asyncio.run(main())
