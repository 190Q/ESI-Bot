import discord
from discord import app_commands
from discord.ui import View, Select
import os
import json
import sqlite3
import aiohttp
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from uuid import UUID
from utils.api_fetcher import fetch_guild_info
from utils.api_tracking_utils import apply_graid_fault_offset, extract_guild_raid_payload, has_guild_raid_total
from utils.aspects import (
    aspects_transaction,
    get_aspect_preferences,
    is_opted_out,
    normalise_uuid,
    toggle_aspect_preference,
    update_aspect_member,
)
from utils.inactivity import _load_username_index
from utils.player_resolver import resolve_player_identity
from utils.permissions import has_roles
from utils.paths import PROJECT_ROOT, DATA_DIR, DB_DIR
from utils import errors

API_TRACKING_FOLDER = DB_DIR / "api_tracking"

OWNER_ID = int(os.getenv('OWNER_ID')) if os.getenv('OWNER_ID') else 0
REQUIRED_ROLES = [
    OWNER_ID,
    554889169705500672
]

ASPECTS_FILE = DATA_DIR / "aspects.json"
ASPECT_WAIT = timedelta(days=7)
CITIZEN_ROLE_ID = 554889169705500672

RANK_PRIORITY = {'owner': 6, 'chief': 5, 'strategist': 4, 'captain': 3, 'recruiter': 2, 'recruit': 1}


def load_aspects_data():
    """Load aspects tracking data from JSON file."""
    try:
        if ASPECTS_FILE.exists():
            with open(ASPECTS_FILE, 'r') as f:
                return json.load(f)
    except Exception as e:
        print(f"[ASPECTS] Failed to load aspects data: {e}")
    return {"total_aspects": 22, "members": {}}


def save_aspects_data(data):
    """Save aspects tracking data to JSON file."""
    try:
        with open(ASPECTS_FILE, 'w') as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"[ASPECTS] Failed to save aspects data: {e}")
        raise


async def fetch_guild_data():
    """Fetch current guild data from Wynncraft API."""
    return await fetch_guild_info(
        "https://api.wynncraft.com/v3", "ESI", {}, log_prefix="[ASPECTS]", reuse_cache=True, timeout=15
    )


def get_latest_fault_offsets():
    """Load guild-raid fault offsets from the most recent API tracking database.
    
    Returns a dict mapping lowercase username -> offset value.
    """
    offsets = {}
    try:
        if not API_TRACKING_FOLDER.exists():
            return offsets
        
        # Collect all .db files
        db_files = []
        for day_folder in API_TRACKING_FOLDER.iterdir():
            if day_folder.is_dir() and day_folder.name.startswith("api_"):
                for db_file in day_folder.glob("ESI_*.db"):
                    db_files.append(db_file)
        
        if not db_files:
            return offsets
        
        # Sort newest first by modification time
        db_files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
        
        # Find the first DB that has a graid_fault_offsets table
        for db_file in db_files:
            try:
                conn = sqlite3.connect(str(db_file))
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='graid_fault_offsets'"
                )
                if cursor.fetchone():
                    cursor.execute("SELECT username, offset FROM graid_fault_offsets")
                    for row in cursor.fetchall():
                        if row[0] and row[1]:
                            offsets[row[0].lower()] = row[1]
                    conn.close()
                    break
                conn.close()
            except Exception:
                continue
    except Exception as e:
        print(f"[ASPECTS] Error loading fault offsets: {e}")
    return offsets


def extract_members_with_graids(guild_data):
    """Extract all members with their UUIDs and guildRaids from guild data.
    
    Subtracts any guild-raid fault offsets to avoid counting inflated API values.
    """
    members = {}
    if not guild_data or 'members' not in guild_data:
        return members
    
    # Load fault offsets
    fault_offsets = get_latest_fault_offsets()
    
    members_data = guild_data['members']
    for rank, rank_members in members_data.items():
        if rank == 'total':
            continue
        if isinstance(rank_members, dict):
            for username, member_info in rank_members.items():
                if isinstance(member_info, dict):
                    uuid = member_info.get('uuid', '')
                    graids_available = has_guild_raid_total(member_info)
                    total_graids = extract_guild_raid_payload(member_info)['total'] if graids_available else 0
                    offset = fault_offsets.get(username.lower(), 0)
                    total_graids, _ = apply_graid_fault_offset(total_graids, offset, username)
                    if uuid:
                        members[uuid] = {
                            'name': username,
                            'graids': total_graids,
                            'graids_available': graids_available,
                            'rank': rank,
                            'joined': member_info.get('joined')
                        }
    return members


def update_aspects_data(aspects_data, current_members, preferences=None):
    """Update aspects data with current member graid info.
    
    For new members: set baseline to current graids (no retroactive aspects).
    For existing members: calculate new aspects earned since baseline, add to owed.
    Total owed across all members is capped at 120.
    """
    changed = False
    
    # Clamp total_aspects to the max of 120
    if aspects_data['total_aspects'] > 120:
        aspects_data['total_aspects'] = 120
        changed = True
    
    for uuid, member in current_members.items():
        if not member.get('graids_available', True):
            continue
        if update_aspect_member(
            aspects_data, uuid, member['name'], member['graids'], preferences or {}, pool_limit=120
        ):
            changed = True
    
    if changed:
        save_aspects_data(aspects_data)
    
    return aspects_data


def get_aspect_eligibility_time(joined):
    if not isinstance(joined, str):
        return None
    try:
        joined_at = datetime.fromisoformat(joined.replace('Z', '+00:00'))
        if joined_at.utcoffset() is not None:
            return joined_at + ASPECT_WAIT
    except (ValueError, OverflowError):
        pass
    return None


def add_waiting_members_field(embed, waiting):
    title = "Joined Less Than 7 Days Ago"
    limit = min(1024, 6000 - len(embed) - len(title))
    value = "No members owed aspects are still waiting."
    if waiting:
        lines = []
        for index, (eligible_at, name) in enumerate(sorted(waiting), start=1):
            line = f"**{name}** can receive aspects <t:{int(eligible_at.timestamp())}:R>"
            remaining = len(waiting) - index
            next_value = "\n".join([*lines, line])
            if remaining:
                next_value += f"\n…and {remaining} more"
            if len(next_value) > limit:
                lines.append(f"…and {remaining + 1} more")
                break
            lines.append(line)
        value = "\n".join(lines)

    if len(value) <= limit and len(embed.fields) < 25:
        embed.insert_field_at(len(embed.fields) - 1, name=title, value=value, inline=False)


def build_aspects_embed(aspects_data, current_members, preferences=None):
    """Build the embed showing aspect information."""
    now = datetime.now(timezone.utc)
    embed = discord.Embed(
        title="Guild Raid Aspects",
        description=f"**Total Aspects Available:** {aspects_data['total_aspects']}\n*(2 graids = 1 aspect)*",
        color=0x5865f2,
        timestamp=now
    )
    
    # Build member list sorted by owed, then rank, then alphabetically
    member_entries = []
    waiting = []
    total_owed = 0
    
    for uuid, member in current_members.items():
        if is_opted_out(preferences or {}, uuid):
            continue
        stored = aspects_data['members'].get(uuid, {})
        owed = stored.get('owed', 0)
        if owed <= 0:
            continue
        total_owed += owed

        eligible_at = get_aspect_eligibility_time(member.get('joined'))
        if eligible_at is not None and now < eligible_at:
            waiting.append((eligible_at, member['name']))
            continue
        
        member_entries.append({
            'name': member['name'],
            'owed': owed,
            'rank': member.get('rank', 'recruit')
        })
    
    member_entries.sort(key=lambda x: (-x['owed'], -RANK_PRIORITY.get(x['rank'], 0), x['name'].lower()))
    
    # Members owed aspects
    owed_lines = []
    for entry in member_entries:
        rank_label = entry['rank'].capitalize()
        owed_lines.append(
            f"**{entry['name']}** [{rank_label}]: {entry['owed']} aspect{'s' if entry['owed'] != 1 else ''}"
        )
    
    if owed_lines:
        # Split into fields if too long (Discord field limit: 1024 chars)
        field_text = ""
        field_num = 0
        for line in owed_lines:
            if len(field_text) + len(line) + 1 > 1024:
                field_name = "Members Owed Aspects" if field_num == 0 else "\u200b"
                embed.add_field(name=field_name, value=field_text.strip(), inline=False)
                field_text = ""
                field_num += 1
            field_text += line + "\n"
        
        if field_text.strip():
            field_name = "Members Owed Aspects" if field_num == 0 else "\u200b"
            embed.add_field(name=field_name, value=field_text.strip(), inline=False)
    else:
        value = "No members are ready to receive aspects." if waiting else "No members are currently owed aspects."
        embed.add_field(name="Members Owed Aspects", value=value, inline=False)
    
    embed.add_field(
        name="Summary",
        value=f"**Total Owed:** {total_owed} aspect{'s' if total_owed != 1 else ''}\n"
              f"**Total Pool:** {aspects_data['total_aspects']} aspect{'s' if aspects_data['total_aspects'] != 1 else ''}\n"
              f"**Members Tracked:** {sum(not is_opted_out(preferences or {}, uuid) for uuid in aspects_data['members'])}",
        inline=False
    )
    add_waiting_members_field(embed, waiting)
    
    return embed


class GiveAspectsSelect(Select):
    """Select menu to pick members and give them 1 aspect each."""
    
    def __init__(self, members_chunk, aspects_data, current_members, chunk_index):
        options = []
        for uuid, name, graids, owed, rank in members_chunk:
            rank_label = rank.capitalize()
            label = f"{name} [{rank_label}]"
            if len(label) > 100:
                label = label[:97] + "..."
            
            desc = f"Owed: {owed} aspect{'s' if owed != 1 else ''}"
            if len(desc) > 100:
                desc = desc[:97] + "..."
            
            options.append(discord.SelectOption(
                label=label,
                value=uuid,
                description=desc
            ))
        
        placeholder = f"Select members to clear owed aspects ({chunk_index + 1})"
        
        super().__init__(
            placeholder=placeholder,
            options=options,
            min_values=1,
            max_values=min(len(options), 25),
            custom_id=f"aspects_give_{chunk_index}"
        )
        self.aspects_data = aspects_data
        self.current_members = current_members
    
    async def callback(self, interaction: discord.Interaction):
        selected_ids = self.values[:]
        await interaction.response.defer()
        try:
            with aspects_transaction() as conn:
                preferences = get_aspect_preferences(conn)
                self.aspects_data = load_aspects_data()
                cleared_names = []
                total_cleared = 0
                for uuid in selected_ids:
                    if is_opted_out(preferences, uuid):
                        continue
                    if uuid in self.aspects_data['members']:
                        owed = self.aspects_data['members'][uuid].get('owed', 0)
                        if owed > 0:
                            self.aspects_data['total_aspects'] = max(0, self.aspects_data['total_aspects'] - owed)
                            total_cleared += owed
                            self.aspects_data['members'][uuid]['owed'] = 0
                            cleared_names.append(f"{self.aspects_data['members'][uuid]['name']} ({owed})")

                if cleared_names:
                    save_aspects_data(self.aspects_data)
                updated_embed = build_aspects_embed(self.aspects_data, self.current_members, preferences)
                updated_view = AspectsView(self.aspects_data, self.current_members, preferences)
        except (sqlite3.Error, OSError) as exc:
            print(f"[ASPECTS] Failed to clear aspects: {exc}")
            await errors.DATABASE_ERROR.send(interaction)
            return
        
        await interaction.edit_original_response(embed=updated_embed, view=updated_view)
        if not cleared_names:
            await interaction.followup.send(
                "None of the selected members are currently eligible for aspects.", ephemeral=True
            )
            return

        names_str = ", ".join(cleared_names)
        await interaction.followup.send(
            f"✅ Cleared owed aspects for: **{names_str}**\n"
            f"Total cleared: **{total_cleared}** aspect{'s' if total_cleared != 1 else ''}\n"
            f"Remaining pool: **{self.aspects_data['total_aspects']}** aspects",
            ephemeral=True
        )


class AspectsView(View):
    """View with select menus for giving aspects to members."""
    
    def __init__(self, aspects_data, current_members, preferences=None):
        super().__init__(timeout=300)
        
        # Build sorted member list for selectors (only members owed aspects)
        member_list = []
        for uuid, member in current_members.items():
            if is_opted_out(preferences or {}, uuid):
                continue
            stored = aspects_data['members'].get(uuid, {})
            owed = stored.get('owed', 0)
            if owed > 0:
                rank = member.get('rank', 'recruit')
                member_list.append((uuid, member['name'], member['graids'], owed, rank))
        
        # Sort by owed (desc), then rank (desc), then name (asc)
        member_list.sort(key=lambda x: (-x[3], -RANK_PRIORITY.get(x[4], 0), x[1].lower()))
        
        # Split into chunks of 25 (Discord select limit)
        # Max 5 action rows per view
        chunk_size = 25
        max_selects = 5
        for i in range(0, min(len(member_list), chunk_size * max_selects), chunk_size):
            chunk = member_list[i:i + chunk_size]
            if chunk:
                select = GiveAspectsSelect(chunk, aspects_data, current_members, i // chunk_size)
                self.add_item(select)


def setup(bot, has_required_role, config):
    """Aspects Command"""

    @bot.tree.command(name="aspects_toggle", description="Opt in or out of guild raid aspects")
    @app_commands.guild_only()
    async def aspects_toggle(interaction: discord.Interaction):
        if not interaction.guild or not any(
            role.id == CITIZEN_ROLE_ID for role in getattr(interaction.user, "roles", ())
        ):
            await errors.NO_PERMISSION.send(interaction)
            return

        username, linked_uuid = _load_username_index().get(str(interaction.user.id), (None, None))
        if not username and not linked_uuid:
            await errors.NO_LINKED_ACCOUNT.send(interaction)
            return

        await interaction.response.defer(ephemeral=True)
        try:
            guild_data = await asyncio.wait_for(
                fetch_guild_info("https://api.wynncraft.com/v3", "ESI", {}, log_prefix="[ASPECTS]"),
                timeout=15,
            )
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            print(f"[ASPECTS] Failed to fetch guild data: {exc}")
            await errors.API_ERROR.send(interaction)
            return
        if not isinstance(guild_data, dict) or not isinstance(guild_data.get("members"), dict):
            await errors.API_ERROR.send(interaction)
            return

        current_members = extract_members_with_graids(guild_data)
        try:
            linked_uuid = str(UUID(str(linked_uuid))) if linked_uuid else None
        except ValueError:
            linked_uuid = None
        if not linked_uuid and username:
            linked_uuid = next(
                (uuid for uuid, member in current_members.items() if member["name"].casefold() == username.casefold()),
                None,
            )
            if not linked_uuid:
                linked_uuid, _, _ = await asyncio.to_thread(resolve_player_identity, username)
        try:
            linked_uuid = str(UUID(str(linked_uuid)))
        except ValueError:
            await errors.UUID_NOT_FOUND.send(interaction, user=interaction.user.mention)
            return

        current = next(
            ((uuid, member) for uuid, member in current_members.items()
             if normalise_uuid(uuid) == normalise_uuid(linked_uuid)),
            None,
        )
        if current and not current[1]["graids_available"]:
            await errors.API_ERROR.send(interaction)
            return
        try:
            with aspects_transaction() as conn:
                preferences = get_aspect_preferences(conn)
                if current:
                    aspects_data = load_aspects_data()
                    if current[0] in aspects_data["members"] and update_aspect_member(
                        aspects_data, current[0], current[1]["name"], current[1]["graids"], preferences
                    ):
                        save_aspects_data(aspects_data)
                opted_out = toggle_aspect_preference(conn, linked_uuid, current[1]["graids"] if current else None)
        except (sqlite3.Error, OSError) as exc:
            print(f"[ASPECTS] Failed to toggle aspects: {exc}")
            await errors.DATABASE_ERROR.send(interaction)
            return

        if opted_out:
            message = (
                "You have opted out of receiving guild raid aspects. "
                "Any aspects already owed will be kept until you opt back in."
            )
        else:
            message = (
                "You have opted back in to receiving guild raid aspects. "
                "Raids completed while opted out will not earn aspects."
            )
        await interaction.followup.send(message, ephemeral=True)
    
    @bot.tree.command(
        name="aspects",
        description="View and manage guild raid aspects (2 graids = 1 aspect)"
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def aspects(interaction: discord.Interaction):
        """View and manage guild raid aspects"""
        
        # Check permissions
        if interaction.guild:
            if not has_roles(interaction.user, REQUIRED_ROLES) and REQUIRED_ROLES:
                await errors.NO_PERMISSION.send(interaction)
                return
        
        await interaction.response.defer(ephemeral=True)
        
        try:
            # Fetch current guild data
            guild_data = await fetch_guild_data()
            if not guild_data:
                await errors.API_ERROR.send(interaction)
                return
            
            # Extract members with graid data
            current_members = extract_members_with_graids(guild_data)
            
            if not current_members:
                await errors.NO_DATA_AVAILABLE.send(
                    interaction, reason="No members were found in the guild data."
                )
                return
            
            with aspects_transaction() as conn:
                preferences = get_aspect_preferences(conn)
                aspects_data = load_aspects_data()
                aspects_data = update_aspects_data(aspects_data, current_members, preferences)
                embed = build_aspects_embed(aspects_data, current_members, preferences)
                view = AspectsView(aspects_data, current_members, preferences)
            
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        
        except Exception as e:
            await errors.UNEXPECTED_ERROR.send(interaction)
            print(f"[ASPECTS] Error in aspects command: {e}")
            import traceback
            traceback.print_exc()
    
    print("[OK] Loaded aspects command")
