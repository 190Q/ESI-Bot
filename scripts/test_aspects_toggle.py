import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from commands.tracking import aspects
from utils import api_tracking_utils
from utils import aspects as aspect_preferences

UUID = "12345678-1234-1234-1234-123456789abc"
OTHER_UUID = "abcdefab-cdef-abcd-efab-cdefabcdefab"


class FakeTree:
    def __init__(self):
        self.commands = {}

    def command(self, *, name, description):
        def register(callback):
            self.commands[name] = callback
            return callback
        return register


def interaction(roles):
    return SimpleNamespace(
        guild=object(),
        user=SimpleNamespace(id=42, mention="<@42>", roles=[SimpleNamespace(id=role) for role in roles]),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), is_done=lambda: True),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


class AspectToggleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.aspects_file = self.root / "aspects.json"
        self.patches = [
            patch.object(aspect_preferences, "PREFERENCES_DB", self.root / "preferences.db"),
            patch.object(aspects, "ASPECTS_FILE", self.aspects_file),
            patch.object(aspects, "_load_username_index", return_value={"42": ("OldName", UUID.replace("-", "").upper())}),
            patch.object(aspects, "get_latest_fault_offsets", return_value={}),
            patch.object(api_tracking_utils, "get_latest_fault_offsets", return_value={}),
            patch.object(aspects, "fetch_guild_info", new_callable=AsyncMock),
        ]
        self.mocks = [item.start() for item in self.patches]
        for item in reversed(self.patches):
            self.addCleanup(item.stop)
        self.fetch_guild = self.mocks[-1]
        self.tree = FakeTree()
        aspects.setup(SimpleNamespace(tree=self.tree), None, None)
        self.toggle = self.tree.commands["aspects_toggle"]

    def guild_data(self, graids):
        return {
            "members": {
                "recruit": {
                    "NewName": {"uuid": UUID, "guildRaids": {"total": graids}},
                }
            }
        }

    def track(self, graids, other_graids):
        api_tracking_utils.update_aspects_from_guild_data(
            [
                {"uuid": UUID, "username": "NewName", "guildRaids": {"total": graids}},
                {"uuid": OTHER_UUID, "username": "Other", "guildRaids": {"total": other_graids}},
            ],
            self.aspects_file,
            self.root / "tracking",
        )

    async def test_toggle_preserves_existing_awards_and_blocks_both_registration_paths(self):
        self.track(10, 10)
        self.track(12, 12)
        before = json.loads(self.aspects_file.read_text())
        current_members = {
            UUID: {"name": "NewName", "graids": 12, "rank": "recruit"},
            OTHER_UUID: {"name": "Other", "graids": 12, "rank": "recruit"},
        }
        old_view = aspects.AspectsView(before, current_members)
        old_select = old_view.children[0]
        old_select._values = [UUID]

        self.fetch_guild.return_value = self.guild_data(14)
        await self.toggle(interaction([aspects.CITIZEN_ROLE_ID]))
        self.track(20, 14)
        data = json.loads(self.aspects_file.read_text())
        self.assertEqual(data["members"][UUID]["owed"], 2)
        self.assertEqual(data["members"][OTHER_UUID]["owed"], 2)

        with aspect_preferences.aspects_transaction() as conn:
            preferences = aspect_preferences.get_aspect_preferences(conn)
            aspects.update_aspects_data(data, {UUID: {"name": "NewName", "graids": 20}}, preferences)
            embed = aspects.build_aspects_embed(data, current_members, preferences)
            view = aspects.AspectsView(data, current_members, preferences)
        self.assertEqual(data["members"][UUID]["owed"], 2)
        self.assertNotIn("NewName", str(embed.to_dict()))
        self.assertNotIn(UUID, [option.value for child in view.children for option in child.options])

        old_interaction = interaction([])
        await old_select.callback(old_interaction)
        self.assertEqual(json.loads(self.aspects_file.read_text())["members"][UUID]["owed"], 2)
        self.assertIn("None", old_interaction.followup.send.await_args.args[0])

        self.fetch_guild.return_value = self.guild_data(20)
        await self.toggle(interaction([aspects.CITIZEN_ROLE_ID]))
        self.track(22, 14)
        data = json.loads(self.aspects_file.read_text())
        self.assertEqual(data["members"][UUID]["owed"], 3)
        self.assertEqual(data["members"][UUID]["baseline_graids"], 22)

    async def test_only_linked_citizens_can_toggle(self):
        with patch.object(aspects.errors.NO_PERMISSION, "send", new_callable=AsyncMock) as denied:
            await self.toggle(interaction([]))
            denied.assert_awaited_once()
        self.fetch_guild.assert_not_awaited()
        self.assertFalse((self.root / "preferences.db").exists())

        with patch.object(aspects, "_load_username_index", return_value={}), \
             patch.object(aspects.errors.NO_LINKED_ACCOUNT, "send", new_callable=AsyncMock) as unlinked:
            await self.toggle(interaction([aspects.CITIZEN_ROLE_ID]))
            unlinked.assert_awaited_once()
        self.fetch_guild.assert_not_awaited()

    async def test_legacy_link_resolves_uuid_and_preference_survives_restart(self):
        self.fetch_guild.return_value = self.guild_data(10)
        with patch.object(aspects, "_load_username_index", return_value={"42": ("NewName", None)}):
            await self.toggle(interaction([aspects.CITIZEN_ROLE_ID]))
        with aspect_preferences.aspects_transaction() as conn:
            self.assertTrue(aspect_preferences.is_opted_out(
                aspect_preferences.get_aspect_preferences(conn), UUID.replace("-", "").upper()
            ))
        self.track(14, 10)
        data = json.loads(self.aspects_file.read_text())
        self.assertNotIn(UUID, data["members"])

        self.fetch_guild.return_value = self.guild_data(20)
        await self.toggle(interaction([aspects.CITIZEN_ROLE_ID]))
        self.track(22, 10)
        data = json.loads(self.aspects_file.read_text())
        self.assertEqual(data["members"][UUID]["owed"], 1)
        self.assertEqual(data["members"][UUID]["baseline_graids"], 22)

    async def test_incomplete_raid_data_does_not_change_preference(self):
        self.fetch_guild.return_value = {"members": {"recruit": {"NewName": {"uuid": UUID}}}}
        with patch.object(aspects.errors.API_ERROR, "send", new_callable=AsyncMock) as api_error:
            await self.toggle(interaction([aspects.CITIZEN_ROLE_ID]))
            api_error.assert_awaited_once()
        self.assertFalse((self.root / "preferences.db").exists())

    async def test_rejoining_with_missing_raid_data_waits_for_a_valid_baseline(self):
        self.track(10, 10)
        self.fetch_guild.return_value = self.guild_data(12)
        await self.toggle(interaction([aspects.CITIZEN_ROLE_ID]))
        self.fetch_guild.return_value = {"members": {"total": 0}}
        await self.toggle(interaction([aspects.CITIZEN_ROLE_ID]))

        api_tracking_utils.update_aspects_from_guild_data(
            [{"uuid": UUID, "username": "NewName"}], self.aspects_file, self.root / "tracking"
        )
        with aspect_preferences.aspects_transaction() as conn:
            data = aspects.load_aspects_data()
            aspects.update_aspects_data(
                data, {UUID: {"name": "NewName", "graids": 0, "graids_available": False}},
                aspect_preferences.get_aspect_preferences(conn),
            )
        self.assertEqual(data["members"][UUID]["baseline_graids"], 12)

        self.track(30, 10)
        data = json.loads(self.aspects_file.read_text())
        self.assertEqual(data["members"][UUID]["owed"], 1)
        self.assertEqual(data["members"][UUID]["baseline_graids"], 30)


if __name__ == "__main__":
    unittest.main()
