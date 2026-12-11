import asyncio
from dataclasses import dataclass, field

from .contracts import ApiError, Reply
from .storage import SQLiteStore, encode


@dataclass
class Pending:
    event: dict
    payload: str
    arrived: float
    future: asyncio.Future[Reply]


@dataclass
class SessionQueue:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    pending: dict[int, Pending] = field(default_factory=dict)
    next_seq: int = 1
    gap_ms: int = 0
    runner: asyncio.Task | None = None


class Sequencer:
    def __init__(self, store: SQLiteStore):
        self.store = store
        self.sessions: dict[str, SessionQueue] = {}

    async def submit(self, event: dict) -> Reply:
        loop = asyncio.get_running_loop()
        arrived = loop.time()
        queue = self.sessions.setdefault(event["session_id"], SessionQueue())
        seq = event["seq"]
        payload = encode(event, sorted_keys=True)
        async with queue.lock:
            admission = await asyncio.to_thread(self.store.admit, event, payload)
            if admission.reply is not None:
                return admission.reply
            queue.next_seq, queue.gap_ms = admission.next_seq, admission.gap_ms
            entry = queue.pending.get(seq)
            if entry is not None and entry.payload != payload:
                raise ApiError("PAYLOAD_MISMATCH", 409)
            if entry is None:
                entry = Pending(event, payload, arrived, loop.create_future())
                queue.pending[seq] = entry
            queue.wake.set()
            if queue.runner is None:
                queue.runner = asyncio.create_task(self._drain(queue))
        return await asyncio.shield(entry.future)

    async def _drain(self, queue: SessionQueue) -> None:
        loop = asyncio.get_running_loop()
        while True:
            async with queue.lock:
                if not queue.pending:
                    queue.runner = None
                    return
                head = queue.pending.get(queue.next_seq)
                later = {seq: entry.arrived for seq, entry in queue.pending.items() if seq > queue.next_seq}
                deadline = min(later.values()) + queue.gap_ms / 1000 if later else None
                if head is not None and (deadline is None or head.arrived <= deadline):
                    await self._commit(queue, queue.next_seq)
                    continue
                if deadline is not None and deadline <= loop.time():
                    # Only deliveries already waiting when the gap expired can close it.
                    await self._commit(queue, min(seq for seq, arrived in later.items() if arrived <= deadline))
                    continue
                queue.wake.clear()
            try:
                await asyncio.wait_for(queue.wake.wait(), timeout=max(0, deadline - loop.time()))
            except TimeoutError:
                pass

    async def _commit(self, queue: SessionQueue, seq: int) -> None:
        entry = queue.pending.pop(seq)
        try:
            reply = await asyncio.to_thread(self.store.commit, entry.event, entry.payload)
        except ApiError as exc:
            entry.future.set_result(exc.reply)
        except Exception as exc:
            entry.future.set_exception(exc)
        else:
            queue.next_seq = seq + 1
            entry.future.set_result(reply)
            skipped = [pending_seq for pending_seq in queue.pending if pending_seq < seq]
            for pending_seq in skipped:
                queue.pending.pop(pending_seq).future.set_result(Reply(409, {"error": "STALE_SEQ"}))
