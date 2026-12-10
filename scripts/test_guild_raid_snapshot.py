import sqlite3
import unittest

from utils.api_tracking_utils import (
    extract_guild_raid_payload,
    save_player_and_raid_stats,
)


class GuildRaidSnapshotTests(unittest.TestCase):
    def test_breakdowns_distinguish_missing_data_from_zero(self):
        members = [
            {
                "username": "Complete",
                "uuid": "a",
                "guildRaids": {
                    "total": 10,
                    "list": {"Nest of the Grootslangs": 2, "The Nameless Anomaly": 5, "The Wartorn Palace": 3},
                },
            },
            {"username": "Empty", "uuid": "b", "guildRaids": {"total": 0, "list": {}}},
            {"username": "Missing", "uuid": "c", "guildRaids": {"total": 7}},
            {"username": "Malformed", "uuid": "d", "guildRaids": {"total": 7, "list": None}},
            {"username": "Scalar", "uuid": "e", "guildRaids": 7},
            {"username": "Absent", "uuid": "f"},
            {
                "username": "Nested",
                "uuid": "g",
                "globalData": {"guildRaids": {"total": 1, "list": {"The Canyon Colossus": 1}}},
            },
        ]

        with sqlite3.connect(":memory:") as conn:
            save_player_and_raid_stats(conn.cursor(), [], members)
            rows = {
                row[0]: row[1:]
                for row in conn.execute(
                    "SELECT username, total_graids, canyon_colossus, orphions_nexus, "
                    "grootslangs, nameless_anomaly, wartorn_palace FROM guild_raid_stats"
                )
            }

        self.assertEqual(rows["Complete"], (10, 0, 0, 2, 5, 3))
        self.assertEqual(rows["Empty"], (0, 0, 0, 0, 0, 0))
        self.assertEqual(rows["Nested"], (1, 1, 0, 0, 0, 0))
        for name in ("Missing", "Malformed", "Scalar"):
            self.assertEqual(rows[name], (7, None, None, None, None, None))
        self.assertEqual(rows["Absent"], (0, None, None, None, None, None))
        self.assertEqual(extract_guild_raid_payload(members[2]), {"total": 7, "list": {}})


if __name__ == "__main__":
    unittest.main()
