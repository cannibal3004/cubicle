import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException

from app.routers import bots as bots_router
from app.routers.chat import trusted_for
from app.services import bot_mounts
from app.services import storage_service as storage_module
from app.services.computer_provider import ComputerProviderError
from app.services.docker_computer_provider import DockerComputerProvider
from app.services.llm_tools import COMPUTER_TOOLS, describe_tools
from app.services.storage_service import StorageService

from tests.test_docker_computer_provider import FakeDockerCommand

ROOTS = "/mnt/user/media, /mnt/user/backups/ ,/,relative,/mnt/user/media"
ADMIN = SimpleNamespace(state=SimpleNamespace(user={"id": "local-user", "username": "jamie", "role": "owner"}))
MEMBER = SimpleNamespace(state=SimpleNamespace(user={"id": "local-user", "username": "bob", "role": "member"}))


def roots(value=ROOTS):
    return mock.patch.object(bot_mounts.settings, "COMPUTER_MOUNT_ROOTS", value)


class CleanTests(unittest.TestCase):
    def test_the_allowed_roots_are_absolute_folders_other_than_slash(self):
        with roots():
            self.assertEqual(bot_mounts.roots(), ["/mnt/user/media", "/mnt/user/backups"])

    def test_a_folder_inside_a_root_is_kept_read_only_by_default(self):
        with roots():
            cleaned = bot_mounts.clean([{"name": "Movies", "host_path": "/mnt/user/media/movies/"}, {"name": "drop", "host_path": "/mnt/user/backups", "writable": True}])
        self.assertEqual(cleaned, [{"name": "movies", "host_path": "/mnt/user/media/movies", "writable": False},
                                   {"name": "drop", "host_path": "/mnt/user/backups", "writable": True}])

    def test_anything_else_is_refused(self):
        bad = {
            "not one of the folders": {"name": "etc", "host_path": "/etc"},
            "not one of the folders this": {"name": "sneaky", "host_path": "/mnt/user/media-other"},
            "not allowed": {"name": "up", "host_path": "/mnt/user/media/../../../etc"},
            "characters": {"name": "comma", "host_path": "/mnt/user/media/a,dst=/etc"},
            "absolute": {"name": "rel", "host_path": "media"},
            "lowercase letters": {"name": "../x", "host_path": "/mnt/user/media"},
            "true or false": {"name": "w", "host_path": "/mnt/user/media", "writable": "yes"},
        }
        with roots():
            for message, entry in bad.items():
                with self.subTest(message), self.assertRaisesRegex(bot_mounts.MountError, message):
                    bot_mounts.clean([entry])
            with self.assertRaisesRegex(bot_mounts.MountError, "a name of its own"):
                bot_mounts.clean([{"name": "a", "host_path": "/mnt/user/media"}, {"name": "a", "host_path": "/mnt/user/backups"}])
            with self.assertRaisesRegex(bot_mounts.MountError, "at most 8"):
                bot_mounts.clean([{"name": f"m{i}", "host_path": "/mnt/user/media"} for i in range(9)])
        with roots(""), self.assertRaisesRegex(bot_mounts.MountError, "COMPUTER_MOUNT_ROOTS"):
            bot_mounts.clean([{"name": "a", "host_path": "/mnt/user/media"}])

    def test_a_root_taken_out_of_the_env_drops_its_folders_at_the_next_start(self):
        bot = {"id": "bot-1", "mounts": [{"name": "media", "host_path": "/mnt/user/media"}, {"name": "drop", "host_path": "/mnt/user/backups", "writable": True}]}
        with roots("/mnt/user/backups"):
            self.assertEqual([m.name for m in bot_mounts.for_bot(bot)], ["drop"])

    def test_docker_args_env_and_back(self):
        mounts = [bot_mounts.Mount("media", "/mnt/user/media"), bot_mounts.Mount("drop", "/mnt/user/backups/drop", True)]
        self.assertEqual(bot_mounts.docker_args(mounts), [
            "--mount", "type=bind,src=/mnt/user/media,dst=/mnt/media,readonly",
            "--mount", "type=bind,src=/mnt/user/backups/drop,dst=/mnt/drop",
            "--env", "CUBICLE_MOUNTS=/mnt/media:ro,/mnt/drop:rw",
        ])
        self.assertEqual(bot_mounts.parse_env("/mnt/media:ro,/mnt/drop:rw"), [{"path": "/mnt/media", "writable": False}, {"path": "/mnt/drop", "writable": True}])
        self.assertEqual(bot_mounts.docker_args([]), [])


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.docker = FakeDockerCommand()
        self.wanted = [bot_mounts.Mount("media", "/mnt/user/media")]
        self.provider = DockerComputerProvider(
            image="cubicle-computer:test", workspace_root=self.root / "computers", seccomp_profile=self.root / "none.json",
            start_timeout=0.5, docker_command=self.docker, shared_dir="", mounts=lambda bot_id: list(self.wanted),
        )

        async def ready(_record):
            return {"status": "healthy"}

        self.provider._wait_until_ready = ready

    def tearDown(self):
        self.temp.cleanup()

    async def test_the_bots_folders_are_mounted_and_noted_on_its_status(self):
        status = self.provider.get_or_create("bot-1")
        started = await self.provider.start(status.computer_id)
        args = self.docker.run_args()
        self.assertIn("type=bind,src=/mnt/user/media,dst=/mnt/media,readonly", args)
        self.assertIn("CUBICLE_MOUNTS=/mnt/media:ro", args)
        self.assertEqual(started.mounts, [{"path": "/mnt/media", "writable": False}])
        stopped = await self.provider.stop(status.computer_id)
        self.assertEqual(stopped.mounts, [])

    async def test_a_missing_folder_is_named(self):
        def docker(args, timeout):
            if args[0] == "run":
                raise ComputerProviderError("Docker command failed: docker: Error response from daemon: invalid mount config for type \"bind\": bind source path does not exist: /mnt/user/media.")
            return self.docker(args, timeout)

        self.provider._docker_command = docker
        status = self.provider.get_or_create("bot-1")
        with self.assertRaisesRegex(ComputerProviderError, "server folder /mnt/user/media given to this bot does not exist"):
            await self.provider.start(status.computer_id)

    async def test_an_adopted_computer_keeps_its_folders_on_its_status(self):
        status = self.provider.get_or_create("bot-1")
        self.provider._runtimes.clear()
        self.docker.containers = [("c1", "cubicle-computer-x", "running", status.computer_id, "bot-1")]
        self.docker.inspect = {"c1": "COMPUTER_TOKEN=t\nPORT=3000\nCUBICLE_MOUNTS=/mnt/media:ro\n"}

        async def request(record, method, route, payload=None, timeout=None):
            return {"status": "healthy"}

        self.provider._request = request
        self.assertEqual(await self.provider.adopt_running(), [status.computer_id])
        self.assertEqual(self.provider.describe("bot-1").mounts, [{"path": "/mnt/media", "writable": False}])


class SettingsAndTurnTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.storage = StorageService(Path(self.temp.name))
        self.patch = mock.patch.object(storage_module, "storage_service", self.storage)
        self.patch.start()
        self.bot = self.storage.get_bots()[0]
        self.roots = roots()
        self.roots.start()
        self.admin_owner = mock.patch.object(bot_mounts, "owner_is_admin", lambda: True)
        self.admin_owner.start()

    def tearDown(self):
        self.admin_owner.stop()
        self.roots.stop()
        self.patch.stop()
        self.temp.cleanup()

    def put(self, request, mounts):
        return asyncio.run(bots_router.set_mounts(self.bot["id"], bots_router.MountsInput(mounts=mounts), request))

    def test_only_an_admin_on_their_own_bot_sets_them(self):
        with self.assertRaises(HTTPException) as refused:
            self.put(MEMBER, [{"name": "media", "host_path": "/mnt/user/media"}])
        self.assertEqual(refused.exception.status_code, 403)
        with mock.patch("app.routers.bots.acting_for_owner", lambda: False), self.assertRaises(HTTPException):
            self.put(ADMIN, [{"name": "media", "host_path": "/mnt/user/media"}])
        with self.assertRaises(HTTPException) as outside:
            self.put(ADMIN, [{"name": "root", "host_path": "/etc"}])
        self.assertEqual(outside.exception.status_code, 422)
        view = self.put(ADMIN, [{"name": "media", "host_path": "/mnt/user/media/movies"}])
        self.assertEqual(view["mounts"], [{"name": "media", "path": "/mnt/media", "writable": False, "active": True, "host_path": "/mnt/user/media/movies"}])
        self.assertEqual(view["roots"], ["/mnt/user/media", "/mnt/user/backups"])
        self.assertFalse(view["restart_needed"])  # the computer is not running
        # Anyone else with the bot sees which folders, not where they are on the server.
        seen = asyncio.run(bots_router.get_mounts(self.bot["id"], MEMBER))
        self.assertEqual((seen["can_edit"], seen["roots"], seen["mounts"][0].get("host_path")), (False, [], None))

    def test_the_bots_own_settings_save_cannot_set_them(self):
        asyncio.run(bots_router.update_bot(self.bot["id"], bots_router.BotUpdate(name="Renamed")))
        bots = self.storage.get_bots()
        bots[0]["mounts"] = []
        self.storage.save_bots(bots)
        update = bots_router.BotUpdate(name="Again")
        object.__setattr__(update, "mounts", [{"name": "root", "host_path": "/"}])
        asyncio.run(bots_router.update_bot(self.bot["id"], update))
        self.assertEqual(self.storage.get_bots()[0].get("mounts"), [])
        self.assertNotIn("mounts", bots_router.EDITABLE_FIELDS)

    def test_a_write_into_a_writable_folder_always_asks(self):
        self.put(ADMIN, [{"name": "drop", "host_path": "/mnt/user/backups", "writable": True}, {"name": "media", "host_path": "/mnt/user/media"}])
        bot = {**self.storage.get_bots()[0], "trusted_tools": ["write_file", "read_file"]}
        specs = [SimpleNamespace(name="write_file"), SimpleNamespace(name="read_file")]
        self.assertFalse(trusted_for(bot, "write_file", {"path": "/mnt/drop/notes.txt", "content": "x"}, specs))
        self.assertFalse(trusted_for(bot, "write_file", {"path": "/mnt/drop/../drop/a.txt", "content": "x"}, specs))
        self.assertEqual(trusted_for(bot, "write_file", {"path": "/workspace/notes.txt", "content": "x"}, specs), "trusted")
        self.assertEqual(trusted_for(bot, "read_file", {"path": "/mnt/drop/notes.txt"}, specs), "trusted")
        self.assertIsNone(bot_mounts.write_target(bot, "write_file", {"path": "/mnt/media/a.txt"}))  # read-only: the driver refuses it

    def test_the_bot_is_told_about_its_folders(self):
        self.put(ADMIN, [{"name": "media", "host_path": "/mnt/user/media"}, {"name": "drop", "host_path": "/mnt/user/backups", "writable": True}])
        line = bot_mounts.describe(bot_mounts.mounts_for(self.bot["id"]))
        self.assertIn("/mnt/media (read-only); /mnt/drop (read and write)", line)
        self.assertIn("always asks the user first", line)
        prompt = describe_tools(COMPUTER_TOOLS, mounts_line=line)
        self.assertIn("- Server folders: /mnt/media", prompt)
        with mock.patch.object(bot_mounts, "owner_is_admin", lambda: False):
            self.assertEqual(bot_mounts.mounts_for(self.bot["id"]), [])


if __name__ == "__main__":
    unittest.main()
