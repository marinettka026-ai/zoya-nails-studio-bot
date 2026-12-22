"""Serialize booking mutations and reminders in the single bot process."""
import asyncio
from functools import wraps

booking_lock = asyncio.Lock()


def serialized_booking_mutation(func):
    @wraps(func)
    async def wrapped(*args, **kwargs):
        async with booking_lock:
            return await func(*args, **kwargs)
    return wrapped
