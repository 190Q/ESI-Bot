#!/usr/bin/env python3
"""Send the bootcamp announcement once at 05:00 UTC on 12 December 2026."""

import argparse
import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import discord
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CHANNEL_ID = 555195480271880212
ROLE_ID = 554889169705500672
END_TIMESTAMP = 1797138000
SEND_AT = datetime.fromtimestamp(END_TIMESTAMP, UTC) - timedelta(hours=24)

MESSAGE = f"""<@&{ROLE_ID}>

# __Bootcamp Has Officially Started!__

For the next **24h**, until <t:{END_TIMESTAMP}:F>, our buddies in **PLHR** have agreed to be bootcamp partners with us! Our whole claim other than HQ and Conns will be vlow'd for them, and they will vlow some of their claim for us as well!

## All wars done in these 24 hours will count as a bonus towards the event payout!

Happy warring ⚔️"""


async def send_when_due(channel):
    await discord.utils.sleep_until(SEND_AT)
    if datetime.now(UTC) > SEND_AT + timedelta(minutes=5):
        raise RuntimeError("The scheduled time was missed by more than five minutes; nothing was sent.")

    message = await channel.send(
        MESSAGE,
        allowed_mentions=discord.AllowedMentions(
            everyone=False, users=False, roles=[discord.Object(id=ROLE_ID)], replied_user=False
        ),
    )
    print(f"Announcement sent to channel {CHANNEL_ID}; message ID: {message.id}.", flush=True)


async def run(token):
    async with discord.Client(intents=discord.Intents.none()) as client:
        await client.login(token)
        channel = await client.fetch_channel(CHANNEL_ID)
        if not isinstance(channel, discord.abc.Messageable):
            raise TypeError(f"Channel {CHANNEL_ID} does not support messages.")
        if datetime.now(UTC) >= SEND_AT:
            raise RuntimeError("The scheduled time has already passed; nothing was sent.")
        print(f"Connected as {client.user}. Waiting to send to channel {CHANNEL_ID}.", flush=True)
        await send_when_due(channel)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Print the announcement without sending it.")
    args = parser.parse_args()

    print(f"Scheduled for {SEND_AT:%d %B %Y at %H:%M UTC}.", flush=True)
    if args.dry_run:
        print(f"Channel: {CHANNEL_ID}\n\n{MESSAGE}\n\nDry run: nothing sent.")
        return
    if datetime.now(UTC) >= SEND_AT:
        raise SystemExit("The scheduled time has already passed; nothing was sent.")

    load_dotenv(PROJECT_ROOT / ".env")
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN not found in the environment or project .env.")
    try:
        asyncio.run(run(token))
    except (discord.DiscordException, OSError, RuntimeError, TypeError) as exc:
        raise SystemExit(f"Announcement failed: {exc}") from None


if __name__ == "__main__":
    main()
