import discord
from discord import app_commands
from discord.ext import tasks
import os
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from utils.permissions import has_roles
from utils import errors

REQUIRED_ROLES = [
    int(os.getenv('OWNER_ID')) if os.getenv('OWNER_ID') else 0,
    1356674258390225076 # Admin
]

# Path to the JSON file (shared with standalone tracker)
BASE_DIR = Path(__file__).resolve().parent.parent.parent
DATA_FILE = BASE_DIR / "data/guild_territories.json"
BLACKLIST_FILE = BASE_DIR / "config/claim_blacklist.json"

notification_channel_id = 1056604456877297746  # Hardcoded channel
FFA_THREAD_ID = 1578330980282798160
bot = None
notifications_enabled = False  # Toggle for sending notifications


def load_data_file():
    """Load data from the shared JSON file written by the standalone tracker"""
    try:
        if DATA_FILE.exists():
            with open(DATA_FILE, "r") as f:
                return json.load(f)
    except Exception as e:
        print(f"[CLAIM NOTIFY] Failed to read data file: {e}")
    return None


def save_notification_settings():
    """Save notification enabled/disabled state back to the shared JSON file"""
    try:
        if DATA_FILE.exists():
            with open(DATA_FILE, "r") as f:
                data = json.load(f)
            data["notifications_enabled"] = notifications_enabled
            data["notification_channel_id"] = notification_channel_id
            with open(DATA_FILE, "w") as f:
                json.dump(data, f, indent=4)
    except Exception as e:
        print(f"[CLAIM NOTIFY] Failed to save notification settings: {e}")


async def send_claim_notification(channel, event_info):
    """Send Discord notification for a territory change"""
    try:
        event_type = event_info.get("type", "")
        territory = event_info.get("territory", "Unknown")
        from_guild = event_info.get("from_guild", "Unknown")
        to_guild = event_info.get("to_guild", "Unknown")
        held_for = event_info.get("held_for", "Unknown")
        
        # Calculate cooldown end (10 minutes from now)
        cooldown_end = datetime.now(timezone.utc) + timedelta(minutes=10)
        cooldown_timestamp = f"<t:{int(cooldown_end.timestamp())}:R>"
        
        if event_type == "Territory Lost":
            embed = discord.Embed(
                title="🔴 Territory Lost",
                color=0xFF0000,
                timestamp=datetime.now(timezone.utc)
            )
            embed.description = f"**{territory}**\n{from_guild} -> {to_guild}\nHeld for: **{held_for}**\nOff cooldown {cooldown_timestamp}"
        elif event_type == "Territory Captured":
            embed = discord.Embed(
                title="🟢 Territory Captured",
                color=0x00FF00,
                timestamp=datetime.now(timezone.utc)
            )
            embed.description = f"**{territory}**\n{from_guild} -> {to_guild}\nHeld for: **{held_for}**\nOff cooldown {cooldown_timestamp}"
        else:
            return True
        
        await channel.send(embed=embed)
        return True
    except Exception as e:
        print(f"[CLAIM NOTIFY] Failed to send notification: {e}")
        return False


def teardown(bot_instance):
    """Cleanup function called before reload"""
    if hasattr(bot_instance, '_claim_watcher_task') and bot_instance._claim_watcher_task is not None:
        if bot_instance._claim_watcher_task.is_running():
            print("[TEARDOWN] Stopping claim notification watcher...")
            bot_instance._claim_watcher_task.stop()
            print("[TEARDOWN] Claim notification watcher stopped")
        bot_instance._claim_watcher_task = None


def setup(bot_instance, has_required_role, config):
    """Setup function for bot integration"""
    global bot, notifications_enabled
    
    bot = bot_instance
    ffa_territories = set(json.loads(BLACKLIST_FILE.read_text(encoding="utf-8")))
    last_notified = dict.fromkeys((notification_channel_id, FFA_THREAD_ID))

    def set_notification_baseline(history):
        timestamp = history[-1].get("timestamp") if history else None
        last_notified.update(dict.fromkeys(last_notified, timestamp))
    
    # Stop existing watcher if running
    if hasattr(bot, '_claim_watcher_task') and bot._claim_watcher_task is not None:
        if bot._claim_watcher_task.is_running():
            print("[RELOAD] Stopping existing claim notification watcher...")
            bot._claim_watcher_task.stop()
    
    # Load notification settings and set baseline from existing history
    data = load_data_file()
    if data:
        notifications_enabled = data.get("notifications_enabled", False)
        history = data.get("history", [])
        # Set baseline to latest history entry so we don't re-notify old events on startup
        set_notification_baseline(history)
        print(f"[OK] Claim notifier ready (notifications: {'enabled' if notifications_enabled else 'disabled'}, {len(history)} history entries)")
    else:
        print("[OK] Claim notifier ready (no data file found, waiting for standalone tracker)")
    
    # Background task to watch the shared JSON file for new history entries
    @tasks.loop(seconds=5)
    async def claim_notification_watcher():
        """Watch the shared JSON file for new history entries and send notifications"""
        if not notifications_enabled:
            return
        
        try:
            data = load_data_file()
            if not data:
                return
            
            history = data.get("history", [])
            if not history:
                return
            
            if last_notified[notification_channel_id] is None:
                set_notification_baseline(history)
                return

            pending = {channel_id: [] for channel_id in last_notified}
            for event in history:
                channel_id = FFA_THREAD_ID if event.get("territory") in ffa_territories else notification_channel_id
                timestamp = event.get("timestamp")
                if timestamp and timestamp > last_notified[channel_id]:
                    pending[channel_id].append(event)

            for channel_id, events in pending.items():
                if not events:
                    continue
                try:
                    channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
                except discord.HTTPException as e:
                    print(f"[CLAIM NOTIFY] Could not open channel {channel_id}: {e}")
                    continue
                for event in events:
                    if not await send_claim_notification(channel, event):
                        break
                    last_notified[channel_id] = event["timestamp"]
                    print(f"[CLAIM NOTIFY] Sent: {event.get('type')} - {event.get('territory')}")
            
        except Exception as e:
            print(f"[CLAIM NOTIFY] Error: {e}")
            import traceback
            traceback.print_exc()
    
    @claim_notification_watcher.before_loop
    async def before_claim_watcher():
        await bot.wait_until_ready()
    
    # Start watcher and store on bot object (survives reloads)
    bot._claim_watcher_task = claim_notification_watcher
    bot._claim_watcher_task.start()
    print("[OK] Started claim notification watcher (checking file every 5 seconds)")
    
    @bot.tree.command(
        name="claim_tracker",
        description="Toggle territory tracking notifications for ESI"
    )
    async def claim_tracker_toggle(interaction: discord.Interaction):
        """Command to toggle territory tracking notifications"""
        global notifications_enabled

        if not has_roles(interaction.user, REQUIRED_ROLES) and REQUIRED_ROLES:
            await errors.NO_PERMISSION.send(interaction)
            return
        
        # Toggle notifications
        notifications_enabled = not notifications_enabled
        
        if notifications_enabled:
            # Set baseline so we only notify for events that happen after enabling
            data = load_data_file()
            set_notification_baseline(data.get("history", []) if data else [])
            
            embed = discord.Embed(
                title="Claim Tracker Enabled",
                description=f"Claims go to <#{notification_channel_id}>. FFA claims go to <#{FFA_THREAD_ID}>.",
                color=0x00FF00,
                timestamp=datetime.now(timezone.utc)
            )
        else:
            embed = discord.Embed(
                title="Claim Tracker Disabled",
                description="Notifications have been disabled",
                color=0xFF0000,
                timestamp=datetime.now(timezone.utc)
            )
        
        save_notification_settings()
        await interaction.response.send_message(embed=embed)
        print(f"[OK] Claim tracker notifications {'enabled' if notifications_enabled else 'disabled'}")
    
    print("[OK] Loaded claim tracking commands")
