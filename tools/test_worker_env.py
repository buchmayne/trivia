"""Safety regressions for the worker launcher; no Podman or database needed."""

from contextlib import ExitStack
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from tools import worker_env as cli


class SafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.primary = self.root / "repo"
        self.registry = self.root / "registry"
        self.registry.mkdir(mode=0o700)
        self.worker = dict(
            version=3,
            id="alice",
            path=str(cli.worker_path(self.primary, "alice")),
            branch="worker/alice",
            port=18100,
            ref="a" * 40,
            token="b" * 64,
            container="c" * 64,
            cluster="123",
            python="3.13.18",
            resources={},
            ready=False,
        )

    def test_private_read_rejects_symlink_and_broad_mode(self):
        target = self.root / "private"
        link = self.root / "link"
        cli.private_write(target, "local fixture")
        link.symlink_to(target)
        self.assertEqual(cli.private_read(target), "local fixture")
        with self.assertRaises(OSError):
            cli.private_read(link)
        target.chmod(0o644)
        with self.assertRaises(cli.WorkerError):
            cli.private_read(target)

    def test_manifest_does_not_accept_replacement_path_or_resource(self):
        cli.save(self.registry, self.worker)
        self.assertEqual(cli.load(self.registry, self.primary, "alice"), self.worker)
        for override in (
            {"path": str(self.primary)},
            {"branch": "dev"},
            {"resources": {"trivia_dev": {"phase": "present", "identity": "6"}}},
        ):
            with self.subTest(override=override):
                cli.save(self.registry, {**self.worker, **override})
                with self.assertRaises(cli.WorkerError):
                    cli.load(self.registry, self.primary, "alice")

    def test_port_probe_and_registry_claim(self):
        with socket.socket() as server:
            server.bind((cli.HOST, 0))
            server.listen()
            port = server.getsockname()[1]
            with self.assertRaisesRegex(cli.WorkerError, "Port probe failed"):
                cli.free_port(port)
        cli.save(self.registry, self.worker)
        with self.assertRaisesRegex(cli.WorkerError, "Port belongs to another worker"):
            cli.select_port(self.registry, self.primary, self.worker["port"])

    def test_replacement_database_blocks_cleanup_before_any_mutation(self):
        dev, _ = cli.db_names(self.worker)
        self.worker["resources"] = {
            "worktree": {"phase": "present", "identity": "1:2:3:4"},
            dev: {"phase": "present", "identity": "5"},
        }
        with (
            ExitStack() as stack,
            patch.object(cli, "check_cluster", return_value=self.worker["container"]),
            patch.object(cli, "postgres_lock"),
            patch.object(cli, "worktree_identity", return_value="1:2:3:4"),
            patch.object(cli, "db_identity", return_value="6"),
            patch.object(cli, "git") as git,
            patch.object(cli, "admin") as admin,
        ):
            with self.assertRaisesRegex(cli.WorkerError, "identity changed"):
                cli.destroy(stack, self.registry, self.primary, self.worker, True)
            git.assert_not_called()
            admin.assert_not_called()

    def test_interrupted_removal_accepts_absence_but_not_replacement(self):
        cli.journal(self.registry, self.worker, "worktree", "deleting", "1:2:3:4")
        with (
            ExitStack() as stack,
            patch.object(cli, "worktree_identity", return_value="1:2:3:5"),
        ):
            with self.assertRaisesRegex(cli.WorkerError, "identity changed"):
                cli.destroy(stack, self.registry, self.primary, self.worker, True)
        with (
            ExitStack() as stack,
            patch.object(cli, "worktree_identity", return_value=None),
        ):
            cli.destroy(stack, self.registry, self.primary, self.worker, True)
        self.assertFalse((self.registry / "alice.json").exists())

    def test_git_marker_and_lock_are_checked(self):
        self.primary.mkdir()
        cli.git("init", "-q", cwd=self.primary)
        cli.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "fixture",
            cwd=self.primary,
        )
        path = Path(self.worker["path"])
        cli.git(
            "worktree",
            "add",
            "-b",
            self.worker["branch"],
            str(path),
            "HEAD",
            cwd=self.primary,
        )
        with self.assertRaisesRegex(cli.WorkerError, "ownership marker missing"):
            cli.worktree_identity(self.primary, self.worker)
        expected = cli.worktree_identity(self.primary, self.worker, stamp=True)
        self.assertEqual(
            cli.worktree_identity(self.primary, self.worker, teardown=True), expected
        )
        cli.git("worktree", "lock", str(path), cwd=self.primary)
        with self.assertRaisesRegex(cli.WorkerError, "Git-locked"):
            cli.worktree_identity(self.primary, self.worker, teardown=True)


if __name__ == "__main__":
    unittest.main()
