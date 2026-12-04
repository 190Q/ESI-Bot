"""Short-lived reuse of Wynncraft responses within a process."""

import asyncio
from collections import OrderedDict
from copy import deepcopy
from email.utils import parsedate_to_datetime
from time import monotonic, time

import aiohttp


class RecentResponses:
    def __init__(self, max_entries=128):
        self.max_entries = max_entries
        self.entries = OrderedDict()

    def get(self, key):
        entry = self.entries.get(key)
        if entry is None:
            return None
        expires_at, payload = entry
        if expires_at <= monotonic():
            del self.entries[key]
            return None
        self.entries.move_to_end(key)
        return deepcopy(payload)

    def remember(self, key, payload, seconds):
        if seconds <= 0 or not isinstance(payload, dict) or not payload or payload.get("error"):
            return
        self.entries[key] = (monotonic() + seconds, deepcopy(payload))
        self.entries.move_to_end(key)
        if len(self.entries) > self.max_entries:
            self.entries.popitem(last=False)


def freshness_seconds(headers, *, limit, default=0):
    directives = {}
    for directive in headers.get("Cache-Control", "").split(","):
        name, _, value = directive.partition("=")
        directives[name.strip().lower()] = value.strip().strip('"')
    if "no-store" in directives or "no-cache" in directives or headers.get("Vary") == "*":
        return 0

    durations = []
    if "max-age" in directives:
        try:
            age = max(0, int(headers.get("Age", "0")))
            durations.append(int(directives["max-age"]) - age)
        except ValueError:
            return 0
    if headers.get("Expires"):
        try:
            durations.append(parsedate_to_datetime(headers["Expires"]).timestamp() - time())
        except (TypeError, ValueError, OverflowError):
            return 0
    return max(0, min(limit, min(durations, default=default)))


_responses = RecentResponses()
_in_flight = {}


async def request_cached_json(url, *, headers, timeout, max_age, default_age=0):
    """Share an in-flight GET and reuse successful JSON for the same request."""
    header_key = tuple(sorted((name.lower(), value) for name, value in headers.items()))
    key = (url, header_key, max_age, default_age)
    cached = _responses.get(key)
    if cached is not None:
        return 200, cached

    async def request():
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                async with session.get(url, headers=headers) as response:
                    if response.status not in (200, 300):
                        return response.status, None
                    payload = await response.json(content_type=None)
                    if response.status == 200:
                        seconds = freshness_seconds(response.headers, limit=max_age, default=default_age)
                        _responses.remember(key, payload, seconds)
                    return response.status, payload
        finally:
            _in_flight.pop(key, None)

    task = _in_flight.get(key)
    if task is None:
        task = asyncio.create_task(request())
        _in_flight[key] = task
        # A cancelled caller does not cancel the shared HTTP request.
        task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
    status, payload = await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    return status, deepcopy(payload)


async def request_full_player(identifier, *, headers, timeout):
    url = f"https://api.wynncraft.com/v3/player/{identifier}?fullResult"
    return await request_cached_json(url, headers=headers, timeout=timeout, max_age=30, default_age=30)
