import discord
from discord import app_commands
from discord.ui import Select, View, Modal, TextInput
import os
import sys
from pathlib import Path
from datetime import UTC, datetime, timedelta, timezone
import json
from uuid import UUID

# Add tickets directory to path for guild_queue imports
_TICKETS_DIR = str(Path(__file__).parent.parent / "tickets")
if _TICKETS_DIR not in sys.path:
    sys.path.insert(0, _TICKETS_DIR)

from utils.permissions import has_roles
from utils import errors
from guild_queue import (
    load_queue, save_queue, add_to_queue, remove_from_queue,
    get_queue_position, move_in_queue, switch_queue_type,
    _effective_position, VETERAN_ROLE_ID, get_guild_capacity,
    get_pending_invites, add_pending_invite, remove_pending_invite,
    get_capacity_override, set_capacity_override, clear_capacity_override,
    PENDING_INVITE_TTL_DAYS,
)

REQUIRED_ROLES = [
    int(os.getenv('OWNER_ID')) if os.getenv('OWNER_ID') else 0,
    1356674258390225076,  # Admin
    600185623474601995,   # Parliament
]

JUROR_ROLE_ID = 954566591520063510

ALLOWED_ROLES = REQUIRED_ROLES + [JUROR_ROLE_ID]
PENDING_INVITES_PER_PAGE = 20


def is_restricted_user(user):
    """Check if user only has juror access (can view but not manage)."""
    return not has_roles(user, REQUIRED_ROLES) and has_roles(user, [JUROR_ROLE_ID])


def _build_queue_embed():
    """Build the main queue overview embed."""
    queue = load_queue()
    vet = queue.get("veteran", [])
    norm = queue.get("normal", [])

    if not vet and not norm:
        embed = discord.Embed(
            title="📋 Guild Member Queue",
            description="The queue is empty.",
            color=0x808080,
            timestamp=datetime.now(timezone.utc),
        )
        _add_capacity_field(embed)
        embed.set_footer(text="0 total")
        return embed

    lines = []
    if vet:
        lines.append("**⭐ Veteran Queue**")
        for entry in vet:
            eff = _effective_position(queue, "veteran", entry["position"])
            ts = ""
            if entry.get("queued_at"):
                try:
                    dt = datetime.fromisoformat(entry["queued_at"])
                    ts = f" - <t:{int(dt.timestamp())}:R>"
                except Exception:
                    pass
            lines.append(f"`#{eff}` **{entry['username']}** (<@{entry['discord_id']}>){ts}")

    if norm:
        if vet:
            lines.append("")
        lines.append("**Normal Queue**")
        for entry in norm:
            eff = _effective_position(queue, "normal", entry["position"])
            ts = ""
            if entry.get("queued_at"):
                try:
                    dt = datetime.fromisoformat(entry["queued_at"])
                    ts = f" - <t:{int(dt.timestamp())}:R>"
                except Exception:
                    pass
            lines.append(f"`#{eff}` **{entry['username']}** (<@{entry['discord_id']}>){ts}")

    embed = discord.Embed(
        title="📋 Guild Member Queue",
        description="\n".join(lines),
        color=0x0099FF,
        timestamp=datetime.now(timezone.utc),
    )
    _add_capacity_field(embed)
    embed.set_footer(text=f"{len(vet)} veteran, {len(norm)} normal - {len(vet) + len(norm)} total")
    return embed


def _add_capacity_field(embed):
    """Add guild capacity info to an embed if available.

    ``effective_player_count`` (= ``player_count`` + ``pending_count``) is what
    the queue math actually uses, so display that here. When there are pending
    invites, add a breakdown line so staff understand why slots look reserved.
    """
    capacity = get_guild_capacity()
    player_count = capacity.get('player_count')
    pending_count = capacity.get('pending_count', 0) or 0
    effective_count = capacity.get('effective_player_count')
    if effective_count is None:
        effective_count = player_count
    max_slots = capacity.get('max_slots')
    if effective_count is None or max_slots is None:
        return

    slots = max_slots - effective_count
    breakdown = ""
    if pending_count > 0 and player_count is not None:
        guild_label = "simulated in guild" if capacity.get('capacity_overridden') else "in guild"
        breakdown = (
            f"\n({player_count} {guild_label} + {pending_count} pending "
            f"invite{'s' if pending_count != 1 else ''})"
        )
    if capacity.get('capacity_overridden'):
        breakdown += "\n⚠️ Capacity override active. See Capacity Override for details."
    if slots > 0:
        emoji = "🟢" if slots >= 5 else "🟡" if slots >= 1 else "🔴"
        embed.add_field(
            name="Guild Capacity",
            value=(
                f"{emoji} **{effective_count}/{max_slots}** - "
                f"{slots} slot{'s' if slots != 1 else ''} available{breakdown}"
            ),
            inline=False,
        )
    else:
        embed.add_field(
            name="Guild Capacity",
            value=f"🔴 **{effective_count}/{max_slots}** - Guild is full!{breakdown}",
            inline=False,
        )


def _build_player_options():
    """Return a list of SelectOption for every queued player (max 25)."""
    queue = load_queue()
    options = []
    for qt in ("veteran", "normal"):
        for entry in queue.get(qt, []):
            eff = _effective_position(queue, qt, entry["position"])
            label = f"#{eff} {entry['username']}"
            queue_label = "⭐ Veteran" if qt == "veteran" else "Normal"
            options.append(discord.SelectOption(
                label=label[:100],
                value=str(entry["discord_id"]),
                description=f"{queue_label} - Position #{eff}",
            ))
    return options[:25]


def _build_ticket_options():
    """Return SelectOptions for queued players that have linked forwarded applications."""
    from ticket_handler import load_forwarded_apps
    queue = load_queue()
    apps = load_forwarded_apps()

    # Build lookup: discord_id -> (msg_id, app_data)
    user_tickets = {}
    for msg_id, app_data in apps.items():
        uid = app_data.get('user_id')
        if uid and uid not in user_tickets:
            user_tickets[uid] = (msg_id, app_data)

    options = []
    for qt in ("veteran", "normal"):
        for entry in queue.get(qt, []):
            did = entry["discord_id"]
            if did in user_tickets:
                msg_id, app_data = user_tickets[did]
                eff = _effective_position(queue, qt, entry["position"])
                status = app_data.get('status', 'pending')
                status_emoji = {'pending': '\u23f3', 'accepted': '\u2705', 'denied': '\u274c'}.get(status, '\u23f3')
                label = f"#{eff} {entry['username']}"
                desc = f"{status_emoji} {app_data.get('app_type', 'Unknown')} \u2014 {status}"
                options.append(discord.SelectOption(
                    label=label[:100],
                    value=msg_id,
                    description=desc[:100],
                ))
    return options[:25]


def _build_ticket_detail_embed(app_data, guild):
    """Build a ticket detail embed for queue context."""
    from manage_tickets import EmbedBuilder
    from ticket_handler import calculate_threshold

    threshold = app_data.get('threshold', calculate_threshold(guild))
    approve_voters = app_data.get('approve_voters', [])
    deny_voters = app_data.get('deny_voters', [])

    embed = EmbedBuilder.build_ticket_embed(app_data, guild, "Ticket Details")

    approve_field = EmbedBuilder.build_vote_display(approve_voters, threshold, "Approve")
    deny_field = EmbedBuilder.build_vote_display(deny_voters, threshold, "Deny")

    embed.add_field(**approve_field)
    embed.add_field(**deny_field)
    EmbedBuilder.add_queue_field(embed, app_data)
    embed.set_footer(text="Application submitted")

    return embed


async def _set_queue_locked(discord_id, locked, bot=None, message_id=None):
    """Set or clear queue_locked on a user's forwarded app. Optionally re-edit the message."""
    try:
        from ticket_handler import load_forwarded_apps, save_forwarded_apps, ApplicationMixedView
        apps = load_forwarded_apps()

        # If a specific message_id is provided, target that ticket directly
        if message_id:
            msg_id = str(message_id)
            app_data = apps.get(msg_id)
            if not app_data:
                print(f"[QUEUE CMD] Ticket {msg_id} not found in forwarded apps")
                return
        else:
            # Fall back to searching by discord_id
            app_data = None
            msg_id = None
            for mid, adata in apps.items():
                if adata.get('user_id') == discord_id:
                    app_data = adata
                    msg_id = mid
                    break
            if not app_data:
                return

        if app_data.get('queue_locked') == locked:
            return
        app_data['queue_locked'] = locked
        save_forwarded_apps(apps)

        # If unlocking, try to re-enable the accept button
        if not locked and bot:
            try:
                ch = bot.get_channel(app_data['channel_id'])
                if ch:
                    msg = await ch.fetch_message(app_data['message_id'])
                    if msg:
                        threshold = app_data.get('threshold', 5)
                        approve_count = app_data.get('approve_count', 0)
                        deny_count = app_data.get('deny_count', 0)
                        show_approve = approve_count >= threshold or app_data.get('approve_notified', False)
                        show_deny = deny_count >= threshold or app_data.get('deny_notified', False)
                        view = ApplicationMixedView(
                            app_data, approve_count, deny_count,
                            show_approve_action=show_approve,
                            show_deny_action=show_deny,
                            threshold=threshold,
                        )
                        await msg.edit(view=view)
                        print(f"[QUEUE CMD] Updated accept button for msg {msg_id}")
            except Exception as e:
                print(f"[QUEUE CMD] Failed to edit message view: {e}")
    except Exception as e:
        print(f"[QUEUE CMD] Failed to update queue_locked: {e}")


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

class QueueMainView(View):
    """Main view with action buttons for queue management."""
    def __init__(self, bot, restricted=False):
        super().__init__(timeout=None)
        self.bot = bot
        self.restricted = restricted

        queue = load_queue()
        has_players = bool(queue.get("veteran") or queue.get("normal"))

        if not restricted:
            add_btn = discord.ui.Button(label="Add Player", style=discord.ButtonStyle.success, emoji="\u2795")
            add_btn.callback = self.add_callback
            self.add_item(add_btn)

            remove_btn = discord.ui.Button(label="Remove Player", style=discord.ButtonStyle.danger, emoji="\u2796", disabled=not has_players)
            remove_btn.callback = self.remove_callback
            self.add_item(remove_btn)

            move_btn = discord.ui.Button(label="Move Player", style=discord.ButtonStyle.primary, emoji="\u2195\ufe0f", disabled=not has_players)
            move_btn.callback = self.move_callback
            self.add_item(move_btn)

            switch_btn = discord.ui.Button(label="Switch Queue", style=discord.ButtonStyle.secondary, emoji="\U0001f504", disabled=not has_players)
            switch_btn.callback = self.switch_callback
            self.add_item(switch_btn)

        has_tickets = bool(_build_ticket_options()) if has_players else False
        tickets_btn = discord.ui.Button(label="View Tickets", style=discord.ButtonStyle.secondary, emoji="\U0001f3ab", disabled=not has_tickets)
        tickets_btn.callback = self.tickets_callback
        self.add_item(tickets_btn)

        pending_btn = discord.ui.Button(label="Pending Invites", style=discord.ButtonStyle.secondary, emoji="📨")
        pending_btn.callback = self.pending_callback
        self.add_item(pending_btn)

        capacity_btn = discord.ui.Button(label="Capacity Override", style=discord.ButtonStyle.secondary, emoji="⚙️")
        capacity_btn.callback = self.capacity_callback
        self.add_item(capacity_btn)

    async def add_callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(AddPlayerModal(self.bot))

    async def remove_callback(self, interaction: discord.Interaction):
        options = _build_player_options()
        if not options:
            await errors.send_custom_error(interaction, "Queue Empty", "The queue is empty.")
            return
        embed = _build_queue_embed()
        embed.title = "➖ Remove Player"
        embed.description = "Select a player to remove from the queue.\n\n" + (embed.description or "")
        view = QueuePlayerSelectView(self.bot, action="remove")
        await interaction.response.edit_message(embed=embed, view=view)

    async def move_callback(self, interaction: discord.Interaction):
        options = _build_player_options()
        if not options:
            await errors.send_custom_error(interaction, "Queue Empty", "The queue is empty.")
            return
        embed = _build_queue_embed()
        embed.title = "↕️ Move Player"
        embed.description = "Select a player to move.\n\n" + (embed.description or "")
        view = QueuePlayerSelectView(self.bot, action="move")
        await interaction.response.edit_message(embed=embed, view=view)

    async def switch_callback(self, interaction: discord.Interaction):
        options = _build_player_options()
        if not options:
            await errors.send_custom_error(interaction, "Queue Empty", "The queue is empty.")
            return
        embed = _build_queue_embed()
        embed.title = "🔄 Switch Queue"
        embed.description = "Select a player to switch between veteran ↔ normal.\n\n" + (embed.description or "")
        view = QueuePlayerSelectView(self.bot, action="switch")
        await interaction.response.edit_message(embed=embed, view=view)

    async def tickets_callback(self, interaction: discord.Interaction):
        ticket_options = _build_ticket_options()
        if not ticket_options:
            await errors.send_custom_error(interaction, "No Tickets", "No queued players have linked tickets.")
            return
        embed = _build_queue_embed()
        embed.title = "🎫 View Tickets"
        embed.description = "Select a queued player's ticket to view details.\n\n" + (embed.description or "")
        view = QueueTicketSelectView(self.bot, restricted=self.restricted)
        await interaction.response.edit_message(embed=embed, view=view)

    async def pending_callback(self, interaction: discord.Interaction):
        view = PendingInvitesView(self.bot, restricted=self.restricted)
        await interaction.response.edit_message(embed=view.build_embed(), view=view)

    async def capacity_callback(self, interaction: discord.Interaction):
        if not has_roles(interaction.user, ALLOWED_ROLES):
            await errors.NO_PERMISSION.send(interaction)
            return
        from manage_tickets import is_bot_owner
        view = QueueCapacityOverrideView(self.bot, owner=is_bot_owner(interaction.user))
        await interaction.response.edit_message(embed=view.build_embed(), view=view)


async def _refresh_capacity_tickets(interaction, previous_capacity):
    try:
        from manage_tickets import _available_guild_slots, _rerender_top_queue_tickets
        previous = _available_guild_slots(previous_capacity)
        current = _available_guild_slots(get_guild_capacity())
        await _rerender_top_queue_tickets(interaction, max(previous, current))
        return True
    except (OSError, discord.HTTPException, KeyError, TypeError, ValueError) as exc:
        print(f"[QUEUE CMD] Failed to refresh tickets after capacity change: {exc}")
        return False


class QueueCapacityOverrideView(View):
    def __init__(self, bot, owner=False):
        super().__init__(timeout=None)
        self.bot = bot

        back_btn = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary, emoji="◀️")
        back_btn.callback = self.back_callback
        self.add_item(back_btn)

        if owner:
            set_btn = discord.ui.Button(label="Set Override", style=discord.ButtonStyle.primary)
            set_btn.callback = self.set_callback
            self.add_item(set_btn)

            clear_btn = discord.ui.Button(
                label="Clear Override", style=discord.ButtonStyle.danger,
                disabled=get_capacity_override() is None,
            )
            clear_btn.callback = self.clear_callback
            self.add_item(clear_btn)

    def build_embed(self, notice=None):
        override = get_capacity_override()
        active = override is not None and "open_slots" in override
        lines = []
        if notice:
            lines.append(notice)
        if active:
            lines.append(f"**Status:** Active - `{override['open_slots']}` simulated in-game slot(s) before pending invites.")
            source = override.get("source")
            if source:
                lines.append(f"**Last set using:** {discord.utils.escape_markdown(str(source))[:150]}")
            else:
                lines.append("**Last set using:** Not recorded for this override.")
            actor = override.get("set_by")
            if isinstance(actor, int) and actor > 0:
                lines.append(f"**Last set by:** <@{actor}>")
            raw_set_at = override.get("set_at")
            if isinstance(raw_set_at, str):
                try:
                    set_at = datetime.fromisoformat(raw_set_at)
                except ValueError:
                    set_at = None
                if set_at:
                    if set_at.tzinfo is None:
                        set_at = set_at.replace(tzinfo=UTC)
                    lines.append(f"**Last set:** {discord.utils.format_dt(set_at, 'R')}")
        else:
            lines.append("**Status:** Off - using the tracked guild capacity.")
        lines.append(
            "**How it activates:** The bot owner can set it here, or use "
            "**Set Capacity Override**, **Open +1 Slot**, or **Force Guild Full** "
            "in `/manage_tickets` → a ticket → **Debug**. It does not activate "
            "automatically when the guild is full. It clears when guild membership "
            "or capacity changes, or when cleared manually. "
            "A manually created `data/guild_capacity_override.json` with an "
            "`open_slots` value also enables it."
        )
        lines.append(
            "The override is for testing; pending invites still reserve slots. "
            "Changing it here refreshes ticket controls but does not send slot notifications. "
            "Only the bot owner can change it."
        )
        embed = discord.Embed(
            title="⚙️ Capacity Override",
            description="\n\n".join(lines),
            color=0xFFA500 if active else 0x0099FF,
            timestamp=datetime.now(UTC),
        )
        _add_capacity_field(embed)
        return embed

    async def interaction_check(self, interaction: discord.Interaction):
        if not has_roles(interaction.user, ALLOWED_ROLES):
            await errors.NO_PERMISSION.send(interaction)
            return False
        return True

    async def back_callback(self, interaction: discord.Interaction):
        view = QueueMainView(self.bot, restricted=is_restricted_user(interaction.user))
        await interaction.response.edit_message(embed=_build_queue_embed(), view=view)

    async def set_callback(self, interaction: discord.Interaction):
        from manage_tickets import is_bot_owner
        if not is_bot_owner(interaction.user):
            await errors.NO_PERMISSION.send(interaction)
            return
        override = get_capacity_override() or {}
        await interaction.response.send_modal(
            QueueCapacityOverrideModal(self.bot, str(override.get("open_slots", 0)))
        )

    async def clear_callback(self, interaction: discord.Interaction):
        from manage_tickets import is_bot_owner
        if not is_bot_owner(interaction.user):
            await errors.NO_PERMISSION.send(interaction)
            return
        previous = get_guild_capacity()
        await interaction.response.defer()
        if clear_capacity_override():
            refreshed = await _refresh_capacity_tickets(interaction, previous)
            notice = "✅ Capacity override cleared. Tracked guild capacity is now in use."
            if not refreshed:
                notice += " Some ticket controls could not be refreshed."
        elif get_capacity_override() is None:
            notice = "The capacity override was already cleared."
        else:
            notice = "❌ Could not clear the capacity override."
        view = QueueCapacityOverrideView(self.bot, owner=True)
        await interaction.edit_original_response(embed=view.build_embed(notice), view=view)


class PendingInvitesView(View):
    def __init__(self, bot, restricted=False, page=0, removing=False):
        super().__init__(timeout=None)
        self.bot = bot
        self.restricted = restricted
        self.invites = get_pending_invites()
        self.entries = list(self.invites.items())
        self.removing = removing and not restricted and bool(self.entries)
        self.pages = max(1, (len(self.entries) + PENDING_INVITES_PER_PAGE - 1) // PENDING_INVITES_PER_PAGE)
        self.page = max(0, min(page, self.pages - 1))
        start = self.page * PENDING_INVITES_PER_PAGE
        self.page_entries = self.entries[start:start + PENDING_INVITES_PER_PAGE]

        back_btn = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary, emoji="◀️")
        back_btn.callback = self.back_callback
        self.add_item(back_btn)

        if not restricted:
            add_btn = discord.ui.Button(label="Add Invite", style=discord.ButtonStyle.success, emoji="➕")
            add_btn.callback = self.add_callback
            self.add_item(add_btn)

            remove_btn = discord.ui.Button(
                label="Cancel Removal" if self.removing else "Remove Invite",
                style=discord.ButtonStyle.secondary if self.removing else discord.ButtonStyle.danger,
                disabled=not self.entries,
            )
            remove_btn.callback = self.remove_callback
            self.add_item(remove_btn)

        if self.pages > 1:
            previous_btn = discord.ui.Button(label="Previous", style=discord.ButtonStyle.secondary, disabled=self.page == 0)
            previous_btn.callback = self.previous_callback
            self.add_item(previous_btn)

            next_btn = discord.ui.Button(label="Next", style=discord.ButtonStyle.secondary, disabled=self.page == self.pages - 1)
            next_btn.callback = self.next_callback
            self.add_item(next_btn)

        if self.removing and self.page_entries:
            select = Select(
                placeholder="Select a pending invite to remove...",
                options=[
                    discord.SelectOption(
                        label=(entry.get("username") or "Unknown")[:100],
                        value=discord_id,
                        description=f"Discord ID: {discord_id}"[:100],
                    )
                    for discord_id, entry in self.page_entries
                ],
            )
            select.callback = self.select_callback
            self.add_item(select)

    def build_embed(self, notice=None):
        description = (
            "These are tracked slot reservations, not live in-game invites. "
            "Adding or removing one does not send or revoke an invite.\n\n"
        )
        if notice:
            description = f"{notice}\n\n" + description
        if self.removing:
            description += "**Select an invite below to remove its reservation.**\n\n"

        if self.page_entries:
            for discord_id, entry in self.page_entries:
                username = discord.utils.escape_markdown((entry.get("username") or "Unknown")[:32])
                invited_at = datetime.fromisoformat(entry["invited_at"])
                if invited_at.tzinfo is None:
                    invited_at = invited_at.replace(tzinfo=UTC)
                expires_at = invited_at + timedelta(days=PENDING_INVITE_TTL_DAYS)
                description += (
                    f"**{username}** (<@{discord_id}>)\n"
                    f"Recorded {discord.utils.format_dt(invited_at, 'R')} · "
                    f"expires {discord.utils.format_dt(expires_at, 'R')}\n"
                )
        else:
            description += "There are no pending invites."

        embed = discord.Embed(
            title="📨 Pending Invites",
            description=description,
            color=0x0099FF,
            timestamp=datetime.now(UTC),
        )
        _add_capacity_field(embed)
        embed.set_footer(text=f"{len(self.entries)} pending - Page {self.page + 1}/{self.pages}")
        return embed

    async def interaction_check(self, interaction: discord.Interaction):
        if not has_roles(interaction.user, ALLOWED_ROLES):
            await errors.NO_PERMISSION.send(interaction)
            return False
        return True

    async def back_callback(self, interaction: discord.Interaction):
        view = QueueMainView(self.bot, restricted=is_restricted_user(interaction.user))
        await interaction.response.edit_message(embed=_build_queue_embed(), view=view)

    async def add_callback(self, interaction: discord.Interaction):
        if not has_roles(interaction.user, REQUIRED_ROLES):
            await errors.NO_PERMISSION.send(interaction)
            return
        await interaction.response.send_modal(AddPendingInviteModal(self.bot))

    async def remove_callback(self, interaction: discord.Interaction):
        if not has_roles(interaction.user, REQUIRED_ROLES):
            await errors.NO_PERMISSION.send(interaction)
            return
        view = PendingInvitesView(self.bot, page=self.page, removing=not self.removing)
        await interaction.response.edit_message(embed=view.build_embed(), view=view)

    async def previous_callback(self, interaction: discord.Interaction):
        view = PendingInvitesView(self.bot, restricted=is_restricted_user(interaction.user), page=self.page - 1, removing=self.removing)
        await interaction.response.edit_message(embed=view.build_embed(), view=view)

    async def next_callback(self, interaction: discord.Interaction):
        view = PendingInvitesView(self.bot, restricted=is_restricted_user(interaction.user), page=self.page + 1, removing=self.removing)
        await interaction.response.edit_message(embed=view.build_embed(), view=view)

    async def select_callback(self, interaction: discord.Interaction):
        if not has_roles(interaction.user, REQUIRED_ROLES):
            await errors.NO_PERMISSION.send(interaction)
            return
        discord_id = interaction.data["values"][0]
        current = get_pending_invites().get(discord_id)
        if current and current == self.invites.get(discord_id) and remove_pending_invite(discord_id):
            notice = f"✅ Removed the pending reservation for <@{discord_id}>."
        else:
            notice = "The selected reservation has changed or expired. Nothing was removed."
        view = PendingInvitesView(self.bot, page=self.page, removing=True)
        await interaction.response.edit_message(embed=view.build_embed(notice), view=view)


class QueuePlayerSelectView(View):
    """View with a player select dropdown and a back button."""
    def __init__(self, bot, action: str):
        super().__init__(timeout=None)
        self.bot = bot
        self.action = action

        back_btn = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary, emoji="◀️")
        back_btn.callback = self.back_callback
        self.add_item(back_btn)

        options = _build_player_options()
        if options:
            select = Select(
                placeholder="Select a player...",
                min_values=1,
                max_values=1,
                options=options,
            )
            select.callback = self.select_callback
            self.add_item(select)

    async def back_callback(self, interaction: discord.Interaction):
        embed = _build_queue_embed()
        view = QueueMainView(self.bot)
        await interaction.response.edit_message(embed=embed, view=view)

    async def select_callback(self, interaction: discord.Interaction):
        discord_id = int(interaction.data['values'][0])

        if self.action == "remove":
            await self._do_remove(interaction, discord_id)
        elif self.action == "move":
            await self._do_move_prompt(interaction, discord_id)
        elif self.action == "switch":
            await self._do_switch(interaction, discord_id)

    async def _do_remove(self, interaction: discord.Interaction, discord_id: int):
        existing = get_queue_position(discord_id)
        removed = remove_from_queue(discord_id)
        if removed:
            await _set_queue_locked(discord_id, False, self.bot)
            pos_text = f" (was position **#{existing[0]}** in **{existing[1]}**)" if existing else ""
            embed = _build_queue_embed()
            embed.title = "✅ Player Removed"
            embed.description = f"<@{discord_id}> removed from the queue{pos_text}.\n\n" + (embed.description or "")
        else:
            embed = _build_queue_embed()
            embed.title = "❌ Not Found"
            embed.description = f"<@{discord_id}> is not in the queue.\n\n" + (embed.description or "")

        view = QueueMainView(self.bot)
        await interaction.response.edit_message(embed=embed, view=view)

    async def _do_move_prompt(self, interaction: discord.Interaction, discord_id: int):
        await interaction.response.send_modal(MovePositionModal(self.bot, discord_id))

    async def _do_switch(self, interaction: discord.Interaction, discord_id: int):
        result = switch_queue_type(discord_id)
        if result:
            eff_pos, new_qt, old_qt = result
            embed = _build_queue_embed()
            embed.title = "✅ Queue Switched"
            embed.description = (
                f"<@{discord_id}> moved from **{old_qt}** → **{new_qt}** queue "
                f"(now position **#{eff_pos}**).\n\n" + (embed.description or "")
            )
        else:
            embed = _build_queue_embed()
            embed.title = "❌ Not Found"
            embed.description = f"<@{discord_id}> is not in the queue.\n\n" + (embed.description or "")

        view = QueueMainView(self.bot)
        await interaction.response.edit_message(embed=embed, view=view)


class QueueTicketSelectView(View):
    """Select a queued player's ticket to view."""
    def __init__(self, bot, restricted=False):
        super().__init__(timeout=None)
        self.bot = bot
        self.restricted = restricted

        back_btn = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary, emoji="\u25c0\ufe0f")
        back_btn.callback = self.back_callback
        self.add_item(back_btn)

        options = _build_ticket_options()
        if options:
            select = Select(
                placeholder="Select a ticket...",
                min_values=1,
                max_values=1,
                options=options,
            )
            select.callback = self.select_callback
            self.add_item(select)

    async def back_callback(self, interaction: discord.Interaction):
        embed = _build_queue_embed()
        view = QueueMainView(self.bot, restricted=self.restricted)
        await interaction.response.edit_message(embed=embed, view=view)

    async def select_callback(self, interaction: discord.Interaction):
        msg_id = interaction.data['values'][0]
        from ticket_handler import load_forwarded_apps
        apps = load_forwarded_apps()
        app_data = apps.get(msg_id)
        if not app_data:
            await errors.NOT_FOUND.send(interaction, reason="Ticket not found.")
            return

        embed = _build_ticket_detail_embed(app_data, interaction.guild)
        view = QueueTicketDetailView(self.bot, msg_id, interaction.guild, restricted=self.restricted)
        await interaction.response.edit_message(embed=embed, view=view)


class QueueTicketDetailView(View):
    """Ticket detail view accessed from queue management."""
    def __init__(self, bot, message_id, guild, restricted=False):
        super().__init__(timeout=None)
        self.bot = bot
        self.message_id = message_id
        self.guild = guild
        self.restricted = restricted

        # Back to ticket selector
        back_btn = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary, emoji="\u25c0\ufe0f")
        back_btn.callback = self.back_callback
        self.add_item(back_btn)

        # Jump to message
        from ticket_handler import load_forwarded_apps
        apps = load_forwarded_apps()
        app_data = apps.get(message_id)
        if app_data:
            jump_btn = discord.ui.Button(
                label="Jump to Message",
                url=f"https://discord.com/channels/{guild.id}/{app_data['channel_id']}/{app_data['message_id']}",
                emoji="\U0001f517"
            )
            self.add_item(jump_btn)

        if not restricted:
            # Toggle buttons
            toggle_btn = discord.ui.Button(label="Toggle Buttons", style=discord.ButtonStyle.secondary, emoji="\U0001f501")
            toggle_btn.callback = self.toggle_buttons_callback
            self.add_item(toggle_btn)

            # Reload application
            reload_btn = discord.ui.Button(label="Reload Application", style=discord.ButtonStyle.success, emoji="\U0001f6e0\ufe0f")
            reload_btn.callback = self.reload_callback
            self.add_item(reload_btn)

    async def back_callback(self, interaction: discord.Interaction):
        ticket_options = _build_ticket_options()
        if ticket_options:
            embed = _build_queue_embed()
            embed.title = "\U0001f3ab View Tickets"
            embed.description = "Select a queued player's ticket to view details.\n\n" + (embed.description or "")
            view = QueueTicketSelectView(self.bot, restricted=self.restricted)
        else:
            embed = _build_queue_embed()
            view = QueueMainView(self.bot, restricted=self.restricted)
        await interaction.response.edit_message(embed=embed, view=view)

    async def toggle_buttons_callback(self, interaction: discord.Interaction):
        from ticket_handler import (
            load_forwarded_apps, save_forwarded_apps,
            ApplicationMixedView, ApplicationVoteView, calculate_threshold
        )
        apps = load_forwarded_apps()
        app_data = apps.get(self.message_id)
        if not app_data:
            await errors.NOT_FOUND.send(interaction, reason="Ticket not found.")
            return

        await interaction.response.defer()

        try:
            channel = interaction.guild.get_channel(app_data['channel_id'])
            if not channel:
                channel = interaction.guild.get_thread(app_data['channel_id'])
            if not channel:
                await errors.NOT_FOUND.send(interaction, reason="Channel not found.")
                return

            message = await channel.fetch_message(app_data['message_id'])

            current_state = app_data.get('buttons_enabled', True)
            new_state = not current_state

            apps[self.message_id]['buttons_enabled'] = new_state
            if new_state and 'status' in apps[self.message_id]:
                del apps[self.message_id]['status']
            save_forwarded_apps(apps)

            apps = load_forwarded_apps()
            app_data = apps[self.message_id]

            threshold = app_data.get('threshold', calculate_threshold(interaction.guild))
            approve_count = app_data.get('approve_count', 0)
            deny_count = app_data.get('deny_count', 0)

            approve_met = approve_count >= threshold or app_data.get('approve_notified', False)
            deny_met = deny_count >= threshold or app_data.get('deny_notified', False)

            if approve_met or deny_met:
                new_view = ApplicationMixedView(
                    app_data, approve_count, deny_count,
                    show_approve_action=approve_met,
                    show_deny_action=deny_met,
                    threshold=threshold
                )
            else:
                new_view = ApplicationVoteView(
                    app_data, approve_count, deny_count, threshold
                )

            if not new_state:
                for item in new_view.children:
                    item.disabled = True

            await message.edit(view=new_view)

            # Refresh the detail embed
            embed = _build_ticket_detail_embed(app_data, interaction.guild)
            state_text = "enabled" if new_state else "disabled"
            embed.add_field(name="\u2705 Action", value=f"Buttons **{state_text}**.", inline=False)
            view = QueueTicketDetailView(self.bot, self.message_id, self.guild, restricted=self.restricted)
            await interaction.edit_original_response(embed=embed, view=view)

        except Exception as e:
            await errors.UNEXPECTED_ERROR.send(interaction)

    async def reload_callback(self, interaction: discord.Interaction):
        from ticket_handler import load_forwarded_apps, save_forwarded_apps, calculate_threshold
        from manage_tickets import VoteManager

        apps = load_forwarded_apps()
        app_data = apps.get(self.message_id)
        if not app_data:
            await errors.NOT_FOUND.send(interaction, reason="Ticket not found.")
            return

        await interaction.response.defer()

        try:
            threshold = app_data.get('threshold', calculate_threshold(interaction.guild))
            approve_count = app_data.get('approve_count', 0)
            deny_count = app_data.get('deny_count', 0)

            if approve_count < threshold and deny_count < threshold:
                if 'status' in app_data:
                    del app_data['status']
                apps[self.message_id] = app_data
                save_forwarded_apps(apps)

            await VoteManager.update_message_view(interaction, app_data)

            # Refresh the detail embed
            apps = load_forwarded_apps()
            app_data = apps.get(self.message_id, app_data)
            embed = _build_ticket_detail_embed(app_data, interaction.guild)
            embed.add_field(name="\u2705 Action", value="Application reloaded.", inline=False)
            view = QueueTicketDetailView(self.bot, self.message_id, self.guild, restricted=self.restricted)
            await interaction.edit_original_response(embed=embed, view=view)

        except Exception as e:
            await errors.UNEXPECTED_ERROR.send(interaction)


# ---------------------------------------------------------------------------
# Modals
# ---------------------------------------------------------------------------

class QueueCapacityOverrideModal(Modal, title="Set Capacity Override"):
    open_slots_input = TextInput(
        label="In-game slots before pending invites",
        placeholder="0 = full before pending invites",
        required=True,
        max_length=4,
    )

    def __init__(self, bot, default_value):
        super().__init__()
        self.bot = bot
        self.open_slots_input.default = default_value

    async def on_submit(self, interaction: discord.Interaction):
        from manage_tickets import is_bot_owner
        if not is_bot_owner(interaction.user):
            await errors.NO_PERMISSION.send(interaction)
            return
        raw = self.open_slots_input.value.strip()
        if not raw.isascii() or not raw.isdecimal():
            await errors.INVALID_INPUT.send(interaction, reason="Enter a non-negative number of in-game slots.")
            return

        previous = get_guild_capacity()
        await interaction.response.defer()
        try:
            set_capacity_override(
                int(raw), source="/manage_queue: Set Override", set_by=interaction.user.id
            )
        except OSError:
            await errors.UNEXPECTED_ERROR.send(interaction)
            return
        refreshed = await _refresh_capacity_tickets(interaction, previous)
        notice = f"✅ Capacity override set to `{int(raw)}` in-game slot(s) before pending invites."
        if not refreshed:
            notice += " Some ticket controls could not be refreshed."
        view = QueueCapacityOverrideView(self.bot, owner=True)
        await interaction.edit_original_response(embed=view.build_embed(notice), view=view)


class AddPendingInviteModal(Modal, title="Add Pending Invite"):
    discord_id_input = TextInput(
        label="Discord User ID",
        placeholder="e.g. 123456789012345678",
        required=True,
        max_length=20,
    )
    username_input = TextInput(
        label="Wynncraft Username",
        placeholder="e.g. PlayerName",
        required=True,
        max_length=32,
    )
    uuid_input = TextInput(
        label="Minecraft UUID (optional)",
        required=False,
        max_length=36,
    )

    def __init__(self, bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        if not has_roles(interaction.user, REQUIRED_ROLES):
            await errors.NO_PERMISSION.send(interaction)
            return

        discord_id = self.discord_id_input.value.strip()
        username = self.username_input.value.strip()
        uuid_text = self.uuid_input.value.strip()
        if not discord_id.isascii() or not discord_id.isdecimal() or int(discord_id) <= 0 or not username:
            await errors.INVALID_INPUT.send(interaction, reason="Enter a valid Discord User ID and Wynncraft username.")
            return

        uuid = None
        if uuid_text:
            try:
                uuid = str(UUID(uuid_text))
            except ValueError:
                await errors.INVALID_INPUT.send(interaction, reason="Enter a valid Minecraft UUID or leave it blank.")
                return

        invites = get_pending_invites()
        if str(int(discord_id)) in invites:
            await errors.send_custom_error(interaction, "Already Pending", "This Discord user already has a pending invite. Remove it first to change it.")
            return
        if any(
            (entry.get("username") or "").casefold() == username.casefold()
            or (uuid and (entry.get("uuid") or "").replace("-", "").lower() == uuid.replace("-", ""))
            for entry in invites.values()
        ):
            await errors.send_custom_error(interaction, "Already Pending", "This player already has a pending invite under another Discord user.")
            return

        discord_id = int(discord_id)
        if not add_pending_invite(username, uuid, discord_id):
            await errors.send_custom_error(interaction, "Already in Guild", "This player is already in the guild.")
            return
        page = len(invites) // PENDING_INVITES_PER_PAGE
        view = PendingInvitesView(self.bot, page=page)
        await interaction.response.edit_message(
            embed=view.build_embed(f"✅ Added a pending reservation for <@{discord_id}>."),
            view=view,
        )


class AddPlayerModal(Modal, title="Add Player to Queue"):
    discord_id_input = TextInput(
        label="Discord User ID",
        placeholder="e.g. 123456789012345678",
        required=True,
        max_length=20,
    )
    username_input = TextInput(
        label="Wynncraft Username",
        placeholder="e.g. PlayerName",
        required=True,
        max_length=32,
    )
    queue_type_input = TextInput(
        label="Queue Type (veteran / normal / auto)",
        placeholder="auto",
        required=False,
        default="auto",
        max_length=10,
    )
    ticket_id_input = TextInput(
        label="Ticket Message ID (optional)",
        placeholder="e.g. 1234567890123456789",
        required=False,
        max_length=25,
    )

    def __init__(self, bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        # Parse discord ID
        try:
            discord_id = int(self.discord_id_input.value.strip())
        except ValueError:
            await errors.INVALID_INPUT.send(interaction, reason="Invalid Discord User ID.")
            return

        username = self.username_input.value.strip()
        qt_raw = (self.queue_type_input.value or "auto").strip().lower()
        ticket_id = self.ticket_id_input.value.strip() if self.ticket_id_input.value else None

        # Validate ticket ID if provided
        if ticket_id:
            from ticket_handler import load_forwarded_apps
            apps = load_forwarded_apps()
            if ticket_id not in apps:
                await errors.NOT_FOUND.send(
                    interaction,
                    reason=f"Ticket with message ID `{ticket_id}` not found in forwarded applications.",
                )
                return

        # Check if already queued
        existing = get_queue_position(discord_id)
        if existing:
            pos, qt = existing
            embed = _build_queue_embed()
            embed.title = "❌ Already Queued"
            embed.description = (
                f"<@{discord_id}> is already in the **{qt}** queue at position **#{pos}**.\n\n"
                + (embed.description or "")
            )
            view = QueueMainView(self.bot)
            await interaction.response.edit_message(embed=embed, view=view)
            return

        # Determine veteran status
        if qt_raw in ("veteran", "vet", "v"):
            is_vet = True
        elif qt_raw in ("normal", "norm", "n"):
            is_vet = False
        else:
            # Auto-detect from roles
            member = interaction.guild.get_member(discord_id)
            is_vet = member is not None and any(r.id == VETERAN_ROLE_ID for r in member.roles)

        pos, qt = add_to_queue(username, None, discord_id, is_veteran=is_vet)
        await _set_queue_locked(discord_id, True, message_id=ticket_id)

        embed = _build_queue_embed()
        embed.title = "✅ Player Added"
        ticket_text = f"\nLinked to ticket `{ticket_id}`." if ticket_id else ""
        embed.description = (
            f"**{username}** (<@{discord_id}>) added to the **{qt}** queue at position **#{pos}**.{ticket_text}\n\n"
            + (embed.description or "")
        )
        view = QueueMainView(self.bot)
        await interaction.response.edit_message(embed=embed, view=view)


class MovePositionModal(Modal, title="Move Player"):
    position_input = TextInput(
        label="New position (within their queue, 1 = first)",
        placeholder="e.g. 1",
        required=True,
        max_length=5,
    )

    def __init__(self, bot, discord_id: int):
        super().__init__()
        self.bot = bot
        self.discord_id = discord_id

    async def on_submit(self, interaction: discord.Interaction):
        try:
            new_pos = int(self.position_input.value.strip())
        except ValueError:
            await errors.INVALID_INPUT.send(interaction, reason="Position must be a number.")
            return

        if new_pos < 1:
            await errors.INVALID_INPUT.send(interaction, reason="Position must be at least 1.")
            return

        result = move_in_queue(self.discord_id, new_pos)
        if result:
            eff_pos, qt = result
            embed = _build_queue_embed()
            embed.title = "✅ Player Moved"
            embed.description = (
                f"<@{self.discord_id}> moved to position **#{eff_pos}** in the **{qt}** queue.\n\n"
                + (embed.description or "")
            )
        else:
            embed = _build_queue_embed()
            embed.title = "❌ Not Found"
            embed.description = f"<@{self.discord_id}> is not in the queue.\n\n" + (embed.description or "")

        view = QueueMainView(self.bot)
        await interaction.response.edit_message(embed=embed, view=view)


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

def setup(bot, has_required_role, config):
    """Setup function for bot integration"""

    @bot.tree.command(
        name="manage_queue",
        description="Manage the guild member waiting queue"
    )
    async def manage_queue(interaction: discord.Interaction):
        """Manage queue command with interactive buttons"""

        if not has_roles(interaction.user, ALLOWED_ROLES):
            await errors.NO_PERMISSION.send(interaction)
            return

        restricted = is_restricted_user(interaction.user)
        embed = _build_queue_embed()
        view = QueueMainView(bot, restricted=restricted)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    print("[OK] Loaded manage_queue command")
