import asyncio
import os
from datetime import UTC, datetime
from uuid import UUID

import aiohttp

POLL_URL = "http://127.0.0.1:5000/api/internal/application-polls"
CHECK_INTERVAL_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 10

_task = None


async def _website_request(session, method, url, token, **kwargs):
    try:
        async with session.request(
            method,
            url,
            headers={"X-ESI-Application-Token": token},
            allow_redirects=False,
            **kwargs,
        ) as response:
            if response.status != 200:
                print(f"[APPLICATION_POLLS] Website {method} failed with HTTP {response.status}")
                return None
            data = await response.json()
            if not isinstance(data, dict):
                print(f"[APPLICATION_POLLS] Website {method} returned invalid JSON")
                return None
            return data
    except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
        print(f"[APPLICATION_POLLS] Website {method} failed: {type(exc).__name__}: {exc}")
        return None


async def _poll_has_ended(bot, channel_id, message_id):
    try:
        channel = bot.get_channel(channel_id)
        if channel is None:
            channel = await bot.fetch_channel(channel_id)
        message = await channel.fetch_message(message_id)
        poll = message.poll
        if poll is None:
            print(f"[APPLICATION_POLLS] Message {message_id} in channel {channel_id} has no accessible poll")
            return False
        if poll.is_finalised():
            return True
        return poll.expires_at is not None and poll.expires_at <= datetime.now(UTC)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"[APPLICATION_POLLS] Could not check message {message_id} in channel {channel_id}: {exc}")
        return False


async def run_poll_check(bot, session, token):
    data = await _website_request(session, "GET", POLL_URL, token)
    if data is None:
        return
    applications = data.get("applications")
    if not isinstance(applications, list):
        print("[APPLICATION_POLLS] Website returned an invalid applications list")
        return

    for application in applications:
        try:
            application_id = str(application["id"])
            UUID(application_id)
            message_id = int(application["poll_message_id"])
            channel_id = int(application["poll_channel_id"])
            if message_id <= 0 or channel_id <= 0:
                raise ValueError("invalid Discord ID")
        except (KeyError, TypeError, ValueError):
            print("[APPLICATION_POLLS] Website returned an invalid poll record")
            continue

        if not await _poll_has_ended(bot, channel_id, message_id):
            continue

        result = await _website_request(
            session,
            "POST",
            f"{POLL_URL}/{application_id}/complete",
            token,
            json={"poll_message_id": str(message_id)},
        )
        if result is None:
            print(f"[APPLICATION_POLLS] Will retry application {application_id} for poll {message_id}")
            continue
        if result.get("ok") is not True or not isinstance(result.get("removed"), bool):
            print(f"[APPLICATION_POLLS] Invalid completion response for application {application_id}")
        elif result["removed"]:
            print(f"[APPLICATION_POLLS] Completed poll {message_id} for application {application_id}")


async def poll_loop(bot, token):
    await bot.wait_until_ready()
    while True:
        try:
            timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                await run_poll_check(bot, session, token)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[APPLICATION_POLLS] Check failed: {exc}")
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


def teardown(bot):
    global _task
    if _task is not None:
        _task.cancel()
        _task = None


def setup(bot, has_required_role, config):
    global _task
    teardown(bot)
    token = os.getenv("ESI_APPLICATION_BOT_TOKEN", "").strip()
    if not token:
        print("[APPLICATION_POLLS] ESI_APPLICATION_BOT_TOKEN is not configured; poll monitoring is disabled")
        return
    _task = bot.loop.create_task(poll_loop(bot, token))
    if hasattr(bot, "_background_tasks"):
        bot._background_tasks.append(_task)
    print("[OK] Loaded application poll monitor")
