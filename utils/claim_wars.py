"""Match changes in ESI war counts to recent claim notifications."""

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone

from utils.paths import DB_DIR


WAR_TRACKING_DB = DB_DIR / "claim_wars.db"
RETENTION_SECONDS = 3600
CLAIM_POLL_GRACE_SECONDS = 15


@contextmanager
def connect():
    WAR_TRACKING_DB.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(WAR_TRACKING_DB)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS war_samples (
                sampled_at REAL PRIMARY KEY,
                players TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS pending_claim_posts (
                message_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL,
                event_key TEXT NOT NULL,
                claimed_at REAL NOT NULL,
                embed TEXT NOT NULL
            )
        """)
        yield db


def record_war_sample(sampled_at, guild_members):
    players = {}
    for member in guild_members:
        global_data = member.get("globalData")
        if not isinstance(global_data, dict):
            continue
        uuid = member.get("uuid")
        username = member.get("username")
        wars = global_data.get("wars")
        if isinstance(wars, float) and wars.is_integer():
            wars = int(wars)
        if uuid and username and isinstance(wars, int) and wars >= 0:
            players[uuid] = (username, wars)
    if not players:
        return

    with connect() as db:
        db.execute("INSERT OR REPLACE INTO war_samples VALUES (?, ?)", (sampled_at, json.dumps(players)))
        cutoff = sampled_at - RETENTION_SECONDS
        db.execute("DELETE FROM war_samples WHERE sampled_at < ?", (cutoff,))


def claim_key(event):
    return json.dumps((event["timestamp"], event["type"], event["territory"]))


def parse_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return timestamp.timestamp() if timestamp.tzinfo is not None else None


def claim_time(event):
    for field in ("claimed_at", "timestamp"):
        timestamp = parse_timestamp(event.get(field))
        if timestamp is not None:
            return timestamp
    return None


def remember_claim_post(event, channel_id, message_id, embed):
    claimed_at = claim_time(event)
    cutoff = datetime.now(timezone.utc).timestamp() - RETENTION_SECONDS
    if claimed_at is None or claimed_at < cutoff:
        return
    with connect() as db:
        db.execute("DELETE FROM pending_claim_posts WHERE claimed_at < ?", (cutoff,))
        db.execute(
            "INSERT OR IGNORE INTO pending_claim_posts VALUES (?, ?, ?, ?, ?)",
            (message_id, channel_id, claim_key(event), claimed_at, json.dumps(embed)),
        )


def assign_players(before, after, claims):
    """Use each player's delta once, spreading their appearances across claims."""
    rosters = {claim: [] for claim in claims}
    changes = [
        (username, wars - before[uuid][1])
        for uuid, (username, wars) in after.items()
        if uuid in before and wars > before[uuid][1]
    ]
    for username, delta in sorted(changes, key=lambda player: (-player[1], player[0].casefold())):
        # Prefer the smallest rosters, with chronological order breaking ties.
        for claim in sorted(claims, key=lambda claim: len(rosters[claim]))[:delta]:
            rosters[claim].append(username)
    return rosters


def get_ffa_war_counts(history, ffa_territories):
    """Count player appearances matched to FFA claims in the latest sample interval."""
    if not history or not ffa_territories or not WAR_TRACKING_DB.exists():
        return {}

    ffa_territories = {territory.casefold() for territory in ffa_territories}
    with connect() as db:
        samples = db.execute(
            "SELECT sampled_at, players FROM war_samples ORDER BY sampled_at DESC LIMIT 2"
        ).fetchall()
    if len(samples) < 2:
        return {}

    (end, after), (start, before) = samples
    claims = {}
    ffa_claims = set()
    for event in history:
        if not event or event.get("type") not in ("Territory Captured", "Territory Lost"):
            continue
        territory = event.get("territory")
        if not isinstance(territory, str) or not event.get("timestamp"):
            continue
        claimed_at = claim_time(event)
        if claimed_at is None or not start < claimed_at <= end:
            continue
        key = claim_key(event)
        claims[key] = claimed_at
        if territory.casefold() in ffa_territories:
            ffa_claims.add(key)

    if not ffa_claims:
        return {}

    ordered_claims = sorted(claims, key=lambda key: (claims[key], key))
    rosters = assign_players(json.loads(before), json.loads(after), ordered_claims)
    counts = {}
    for claim in ffa_claims:
        for username in rosters[claim]:
            name = username.casefold()
            counts[name] = counts.get(name, 0) + 1
    return counts


def get_claim_post_edits(history, last_claim_check, channel_id):
    checked_at = parse_timestamp(last_claim_check)
    if checked_at is None or not WAR_TRACKING_DB.exists():
        return []

    now = datetime.now(timezone.utc).timestamp()
    with connect() as db:
        pending = db.execute(
            "SELECT message_id, event_key, claimed_at, embed FROM pending_claim_posts "
            "WHERE channel_id = ? AND claimed_at >= ?",
            (channel_id, now - RETENTION_SECONDS),
        ).fetchall()
        if not pending:
            return []
        # Give the claim poll time to report ownership changes near the sample boundary.
        samples = db.execute(
            "SELECT sampled_at, players FROM war_samples WHERE sampled_at <= ? ORDER BY sampled_at",
            (min(checked_at, now) - CLAIM_POLL_GRACE_SECONDS,),
        ).fetchall()

    claims = {event_key: claimed_at for _, event_key, claimed_at, _ in pending}
    for event in history:
        if event and event.get("type") in ("Territory Captured", "Territory Lost"):
            claimed_at = claim_time(event)
            if claimed_at is not None and event.get("timestamp") and event.get("territory"):
                claims[claim_key(event)] = claimed_at
    ordered_claims = sorted(claims, key=lambda key: (claims[key], key))

    rosters = {}
    for (start, before), (end, after) in zip(samples, samples[1:]):
        in_window = [key for key in ordered_claims if start < claims[key] <= end]
        if in_window:
            rosters.update(assign_players(json.loads(before), json.loads(after), in_window))

    return [
        (message_id, json.loads(embed), rosters[event_key])
        for message_id, event_key, _, embed in pending
        if event_key in rosters
    ]


def complete_claim_post_edits(message_ids):
    with connect() as db:
        db.executemany("DELETE FROM pending_claim_posts WHERE message_id = ?", ((mid,) for mid in message_ids))
