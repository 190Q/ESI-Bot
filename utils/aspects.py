import sqlite3
from contextlib import closing, contextmanager

from utils.paths import DB_DIR

PREFERENCES_DB = DB_DIR / "aspect_preferences.db"


def normalise_uuid(value):
    return str(value).strip().lower().replace("-", "")


@contextmanager
def aspects_transaction():
    PREFERENCES_DB.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(PREFERENCES_DB, timeout=10)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS aspect_preferences ("
            "uuid TEXT PRIMARY KEY, opted_out INTEGER NOT NULL, "
            "version INTEGER NOT NULL, resume_graids INTEGER)"
        )
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def get_aspect_preferences(conn):
    return {
        uuid: (bool(opted_out), version, resume_graids)
        for uuid, opted_out, version, resume_graids in conn.execute(
            "SELECT uuid, opted_out, version, resume_graids FROM aspect_preferences"
        )
    }


def toggle_aspect_preference(conn, uuid, current_graids):
    uuid = normalise_uuid(uuid)
    row = conn.execute(
        "SELECT opted_out, version FROM aspect_preferences WHERE uuid = ?", (uuid,)
    ).fetchone()
    opted_out = not bool(row[0]) if row else True
    version = row[1] + 1 if row else 1
    conn.execute(
        "INSERT OR REPLACE INTO aspect_preferences (uuid, opted_out, version, resume_graids) "
        "VALUES (?, ?, ?, ?)",
        (uuid, opted_out, version, None if opted_out else current_graids),
    )
    return opted_out


def is_opted_out(preferences, uuid):
    return preferences.get(normalise_uuid(uuid), (False, 0, None))[0]


def update_aspect_member(data, uuid, name, graids, preferences, *, pool_limit=None):
    opted_out, version, resume_graids = preferences.get(
        normalise_uuid(uuid), (False, 0, None)
    )
    stored = data["members"].get(uuid)
    if opted_out:
        return False

    changed = False
    if stored is None:
        stored = {
            "name": name,
            "baseline_graids": resume_graids if version and resume_graids is not None else graids,
            "owed": 0,
        }
        if version:
            stored["preference_version"] = version
        data["members"][uuid] = stored
        changed = True
    else:
        if stored.get("name") != name:
            stored["name"] = name
            changed = True
        if stored.get("preference_version", 0) != version:
            stored["baseline_graids"] = resume_graids if resume_graids is not None else graids
            stored["preference_version"] = version
            changed = True

    baseline = stored.get("baseline_graids", graids)
    new_aspects = (graids - baseline) // 2
    if new_aspects > 0:
        stored["owed"] = stored.get("owed", 0) + new_aspects
        total = data["total_aspects"] + new_aspects
        data["total_aspects"] = min(pool_limit, total) if pool_limit is not None else total
        stored["baseline_graids"] = baseline + new_aspects * 2
        changed = True
    return changed
