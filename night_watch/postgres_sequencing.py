import asyncio

from psycopg import OperationalError
from psycopg.errors import DeadlockDetected, LockNotAvailable, QueryCanceled, SerializationFailure
from psycopg_pool import PoolTimeout

from .contracts import ApiError, Reply
from .postgres_storage import PostgresStore


RETRYABLE_DB_ERRORS = (
    OperationalError, DeadlockDetected, LockNotAvailable, QueryCanceled, SerializationFailure, PoolTimeout,
)


class PostgresSequencer:
    def __init__(self, store: PostgresStore, *, timeout: float = 7.0, poll_interval: float = 0.05):
        self.store = store
        self.timeout = timeout
        self.poll_interval = poll_interval

    async def submit(self, event: dict) -> Reply:
        receipt = None
        try:
            async with asyncio.timeout(self.timeout):
                while True:
                    try:
                        if receipt is None:
                            delivery = await asyncio.to_thread(self.store.admit, event)
                            if delivery.reply is not None:
                                return delivery.reply
                            receipt = delivery.receipt
                        progress = await asyncio.to_thread(self.store.advance, event["session_id"], receipt)
                    except RETRYABLE_DB_ERRORS:
                        await asyncio.sleep(self.poll_interval)
                        continue
                    if progress.reply is not None:
                        return progress.reply
                    if progress.advanced:
                        await asyncio.sleep(0)
                    else:
                        await asyncio.sleep(self.poll_interval)
        except TimeoutError as exc:
            raise ApiError("DECISION_UNAVAILABLE", 503) from exc
