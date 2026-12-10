import asyncio
import os
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

import aiohttp
import discord
from aiohttp import web
from aiohttp.test_utils import TestServer

from commands.tickets import application_polls


def poll(expires_at, finalised=False):
    result = discord.Poll(question="Test", duration=timedelta(hours=1))
    result._expiry = expires_at
    result._finalized = finalised
    return result


def record(number, channel_id, message_id, website_expiry):
    return {
        "id": str(UUID(int=number)),
        "poll_channel_id": str(channel_id),
        "poll_message_id": str(message_id),
        "poll_expires_at": website_expiry.isoformat(),
    }


class FakeChannel:
    def __init__(self, messages):
        self.messages = messages

    async def fetch_message(self, message_id):
        value = self.messages[message_id]
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(poll=value)


class FakeBot:
    def __init__(self, cached=None, fetched=None):
        self.cached = cached or {}
        self.fetched = fetched or {}
        self.fetch_channel = AsyncMock(side_effect=self.fetch)
        self.wait_until_ready = AsyncMock()
        self.loop = asyncio.get_running_loop()
        self._background_tasks = []

    def get_channel(self, channel_id):
        return self.cached.get(channel_id)

    async def fetch(self, channel_id):
        value = self.fetched[channel_id]
        if isinstance(value, Exception):
            raise value
        return value


class ApplicationPollTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.records = []
        self.posts = []
        self.headers = []
        self.get_status = 200
        self.post_status = 200
        self.removed = True
        self.posted = asyncio.Event()

        app = web.Application()
        app.router.add_get("/api/internal/application-polls", self.get_polls)
        app.router.add_post("/api/internal/application-polls/{id}/complete", self.complete_poll)
        self.server = TestServer(app)
        await self.server.start_server()
        self.url_patch = patch.object(
            application_polls,
            "POLL_URL",
            str(self.server.make_url("/api/internal/application-polls")),
        )
        self.url_patch.start()
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2))

    async def asyncTearDown(self):
        task = application_polls._task
        application_polls.teardown(None)
        if task:
            await asyncio.gather(task, return_exceptions=True)
        await self.session.close()
        self.url_patch.stop()
        await self.server.close()

    async def get_polls(self, request):
        self.headers.append(request.headers.get("X-ESI-Application-Token"))
        return web.json_response({"applications": self.records}, status=self.get_status)

    async def complete_poll(self, request):
        self.headers.append(request.headers.get("X-ESI-Application-Token"))
        self.posts.append((request.match_info["id"], await request.json()))
        self.posted.set()
        return web.json_response({"ok": True, "removed": self.removed}, status=self.post_status)

    async def test_only_actual_ended_polls_are_completed(self):
        now = datetime.now(UTC)
        past, future = now - timedelta(hours=1), now + timedelta(hours=1)
        self.records = [
            record(1, 11, 101, future),
            record(2, 11, 102, past),
            record(3, 11, 103, future),
            record(4, 11, 104, past),
            record(5, 11, 105, past),
            record(6, 12, 106, future),
            record(7, 13, 107, past),
            {"id": "invalid"},
        ]
        response = SimpleNamespace(status=404, reason="Not Found")
        cached = FakeChannel({
            101: poll(past),
            102: poll(future),
            103: poll(future, finalised=True),
            104: None,
            105: discord.NotFound(response, "Deleted"),
        })
        archived = FakeChannel({106: poll(past)})
        forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "No access")
        bot = FakeBot(cached={11: cached}, fetched={12: archived, 13: forbidden})

        await application_polls.run_poll_check(bot, self.session, "test-token")

        self.assertEqual(self.posts, [
            (self.records[0]["id"], {"poll_message_id": "101"}),
            (self.records[2]["id"], {"poll_message_id": "103"}),
            (self.records[5]["id"], {"poll_message_id": "106"}),
        ])
        self.assertEqual(self.headers, ["test-token"] * 4)
        self.assertEqual([call.args[0] for call in bot.fetch_channel.await_args_list], [12, 13])

    async def test_failed_requests_retry_and_stale_completion_is_safe(self):
        now = datetime.now(UTC)
        self.records = [record(1, 11, 101, now)]
        bot = FakeBot(cached={11: FakeChannel({101: poll(now - timedelta(seconds=1))})})

        self.get_status = 503
        await application_polls.run_poll_check(bot, self.session, "test-token")
        self.assertEqual(self.posts, [])

        self.get_status = 200
        self.post_status = 503
        await application_polls.run_poll_check(bot, self.session, "test-token")
        self.post_status = 200
        self.removed = False
        await application_polls.run_poll_check(bot, self.session, "test-token")
        self.assertEqual(self.posts, [
            (self.records[0]["id"], {"poll_message_id": "101"}),
            (self.records[0]["id"], {"poll_message_id": "101"}),
        ])

    async def test_setup_reconciles_on_start_and_cancels_on_reload(self):
        now = datetime.now(UTC)
        self.records = [record(1, 11, 101, now)]
        bot = FakeBot(cached={11: FakeChannel({101: poll(now - timedelta(seconds=1))})})

        with patch.dict(os.environ, {"ESI_APPLICATION_BOT_TOKEN": ""}):
            application_polls.setup(bot, None, None)
            self.assertEqual(bot._background_tasks, [])

        with patch.dict(os.environ, {"ESI_APPLICATION_BOT_TOKEN": "test-token"}):
            application_polls.setup(bot, None, None)
            first_task = application_polls._task
            await asyncio.wait_for(self.posted.wait(), timeout=2)
            self.assertEqual(len(self.posts), 1)

            self.posted.clear()
            application_polls.setup(bot, None, None)
            await asyncio.wait_for(self.posted.wait(), timeout=2)
            self.assertTrue(first_task.cancelled())
            self.assertEqual(len(self.posts), 2)
            self.assertEqual(bot.wait_until_ready.await_count, 2)

    async def test_disconnected_website_does_not_raise(self):
        bot = FakeBot()
        await self.server.close()
        await application_polls.run_poll_check(bot, self.session, "test-token")
        bot.fetch_channel.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
