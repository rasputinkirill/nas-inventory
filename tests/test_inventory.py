import io
from contextlib import nullcontext
from dataclasses import replace
import logging
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, mock_open, patch

import inventory


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.remote = self.root / "remote.git"
        self.repo = self.root / "repo"
        self.mount = self.root / "nas"
        self.movies = self.mount / "Movies"
        self.music = self.mount / "Music"
        self.movies.mkdir(parents=True)
        self.music.mkdir()
        self.git("init", "--bare", "--initial-branch=main", self.remote, cwd=self.root)
        self.git("clone", self.remote, self.repo, cwd=self.root)
        self.git("config", "user.name", "Inventory test")
        self.git("config", "user.email", "inventory@example.invalid")
        self.config = inventory.Config(self.repo, self.mount, (
            inventory.Source(PurePosixPath("Movies"), "Movies.txt"),
            inventory.Source(PurePosixPath("Music"), "Music.txt"),
        ))
        self.mock_mount = self.enterContext(patch.object(inventory, "cifs_mount", return_value=("1", "utf8")))
        self.mock_directory_mount = self.enterContext(patch.object(inventory, "directory_mount_id", return_value="1"))

    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", *args], cwd=cwd or self.repo, stderr=subprocess.PIPE,
        ).decode("utf-8").strip()

    def saved(self):
        return (
            self.git("rev-parse", "HEAD"),
            *((self.repo / name).read_bytes() for name in ("Movies.txt", "Music.txt", inventory.SUMMARY)),
        )

    def test_initial_and_unchanged(self):
        (self.movies / "Empty").mkdir()
        (self.movies / ".hidden").mkdir()
        (self.movies / ".hidden" / "кино.mkv").touch()
        (self.movies / ".file").touch()
        (self.movies / "Z & film.mkv").touch()
        inventory.run(self.config)
        first = self.saved()
        self.assertEqual(first[1].decode(), (
            "Movies/\n├── .hidden/\n│   └── кино.mkv\n├── Empty/\n"
            "├── .file\n└── Z & film.mkv\n"
        ))
        self.assertEqual(first[2], b"Music/\n")
        self.assertIn(b"Movies: 3 files, 2 directories", first[3])
        self.assertIn(b"Scan status: SUCCESS", first[3])
        self.assertEqual(set(self.git("show", "--format=", "--name-only", "HEAD").splitlines()),
                         {"Movies.txt", "Music.txt", inventory.SUMMARY})
        inventory.run(self.config)
        self.assertEqual(self.saved(), first)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_add_remove_rename(self):
        inventory.run(self.config)
        (self.movies / "folder").mkdir()
        (self.movies / "folder" / "old").touch()
        inventory.run(self.config)
        self.assertIn(b"old", self.saved()[1])
        (self.movies / "folder" / "old").rename(self.movies / "folder" / "new")
        (self.movies / "folder").rename(self.movies / "renamed")
        inventory.run(self.config)
        self.assertIn("└── renamed/\n    └── new".encode(), self.saved()[1])
        shutil.rmtree(self.movies / "renamed")
        inventory.run(self.config)
        self.assertEqual(self.saved()[1], b"Movies/\n")
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "4")

    def test_default_snapshot_for_nested_source(self):
        (self.movies / "Archive").mkdir()
        path = self.root / "config.toml"
        settings = f"""repository = "{self.repo.as_posix()}"
mount = "{self.mount.as_posix()}"

[[sources]]
directory = "Movies/Archive"

[[sources]]
directory = "Music"
snapshot = "Audio.txt"
"""
        path.write_text(settings, encoding="utf-8")
        inventory.run(inventory.load_config(path))
        self.assertEqual((self.repo / "Archive.txt").read_bytes(), b"Archive/\n")
        self.assertEqual((self.repo / "Audio.txt").read_bytes(), b"Music/\n")

        path.write_text(settings.replace("Audio.txt", "Archive.txt"), encoding="utf-8")
        with self.assertRaisesRegex(inventory.InventoryError, "distinct filenames"):
            inventory.load_config(path)

    def test_symlinks_are_leaves(self):
        try:
            (self.movies / "link").symlink_to(self.music, target_is_directory=True)
            (self.movies / "dangling").symlink_to(self.mount / "missing")
        except OSError as error:
            self.skipTest(f"symlink creation unavailable: {error}")
        (self.music / "outside").touch()
        inventory.run(self.config)
        self.assertEqual(self.saved()[1].decode(), "Movies/\n├── dangling\n└── link\n")

    def test_unavailable_mount_and_mount_changes_preserve_previous_run(self):
        inventory.run(self.config)
        previous = self.saved()
        self.mount.rename(self.root / "offline")
        with self.assertRaises(OSError):
            inventory.run(self.config)
        self.assertEqual(self.saved(), previous)
        (self.root / "offline").rename(self.mount)
        self.mock_mount.side_effect = inventory.InventoryError("NAS path is not on an active CIFS mount")
        with self.assertRaisesRegex(inventory.InventoryError, "CIFS"):
            inventory.run(self.config)
        self.assertEqual(self.saved(), previous)
        self.mock_mount.side_effect = [("1", "utf8"), ("2", "utf8")]
        with self.assertRaisesRegex(inventory.InventoryError, "mount changed"):
            inventory.run(self.config)
        self.assertEqual(self.saved(), previous)

    def test_second_source_failure_preserves_all_committed_and_working_files(self):
        inventory.run(self.config)
        previous = self.saved()
        (self.movies / "new").touch()
        (self.music / "unreadable").mkdir()
        real_open = inventory.directory_handle

        def open_directory(path, parent=None):
            if path == "unreadable":
                raise PermissionError("test read failure")
            return real_open(path, parent)

        with patch.object(inventory, "directory_handle", side_effect=open_directory):
            with self.assertRaisesRegex(inventory.InventoryError, "Music: unreadable: PermissionError"):
                inventory.run(self.config)
        self.assertEqual(self.saved(), previous)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.music.rename(self.mount / "missing")
        with self.assertRaisesRegex(inventory.InventoryError, r"Music: \.: FileNotFoundError, errno=2"):
            inventory.run(self.config)
        self.assertEqual(self.saved(), previous)

    def test_cifs_encoding_errors_and_unknown_encoding(self):
        inventory.run(self.config)
        previous = self.saved()
        self.mock_mount.return_value = ("1", "cp1251")
        with self.assertRaisesRegex(inventory.InventoryError, "incompatible.*iocharset=utf8"):
            inventory.run(self.config)
        self.assertEqual(self.saved(), previous)
        self.mock_mount.return_value = ("1", None)
        with self.assertLogs(inventory.LOG, "WARNING") as logs:
            inventory.run(self.config)
        self.assertIn("encoding could not be determined", logs.output[0])
        self.assertEqual(self.saved(), previous)

    def test_unicode_and_bounded_suspicious_name_warnings(self):
        for name in ("кино.txt", "漢字🎵.txt", "single-question.txt"):
            (self.movies / name).touch()
        with self.assertNoLogs(inventory.LOG, "WARNING"):
            inventory.run(self.config)
        for name in ("кино.txt", "漢字🎵.txt"):
            self.assertIn(name, self.saved()[1].decode())
        for number in range(12):
            (self.movies / f"bad-�-{number}").touch()
        with self.assertLogs(inventory.LOG, "INFO") as logs:
            inventory.run(self.config)
        self.assertFalse(any(record.levelno >= logging.WARNING for record in logs.records))
        report = self.saved()[3].decode()
        self.assertEqual(report.count("Movies/bad-�-"), 10)
        self.assertIn("2 additional suspicious filename notices omitted", report)

        self.mock_mount.return_value = ("1", None)
        (self.movies / "changed").touch()
        with self.assertLogs(inventory.LOG, "WARNING"):
            inventory.run(self.config)
        report = self.saved()[3].decode()
        self.assertEqual(report.count("WARNING Movies/bad-�-"), 10)
        self.assertIn("WARNING 2 additional suspicious filename warnings omitted", report)

    @unittest.skipUnless(os.name == "posix", "requires byte filenames")
    def test_undecoded_bytes_warn_even_with_confirmed_utf8(self):
        with open(os.fsencode(self.movies) + b"/bad-\xff", "wb"):
            pass
        with self.assertLogs(inventory.LOG, "WARNING") as logs:
            inventory.run(self.config)
        self.assertIn(r"Movies/bad-\udcff", logs.output[0])
        self.assertIn(rb"WARNING Movies/bad-\udcff", self.saved()[3])

    def test_missing_nested_directory_has_safe_diagnostics(self):
        inventory.run(self.config)
        previous = self.saved()
        (self.movies / "nested").mkdir()
        real_open = inventory.directory_handle

        def open_directory(path, parent=None):
            if path == "nested":
                raise FileNotFoundError(2, "missing", "/secret\npath")
            return real_open(path, parent)

        with patch.object(inventory, "directory_handle", side_effect=open_directory):
            with self.assertRaisesRegex(inventory.InventoryError,
                                        "Movies: nested: FileNotFoundError, errno=2.*iocharset=utf8") as error:
                inventory.run(self.config)
        self.assertNotIn("secret", str(error.exception))
        self.assertEqual(self.saved(), previous)

    def test_duplicate_entries_abort_publication(self):
        inventory.run(self.config)
        previous = self.saved()
        entry = Mock(name="entry")
        entry.name = "ambiguous"
        entry.is_dir.return_value = False
        real_scandir = os.scandir

        def scandir(path):
            current = os.fstat(path) if isinstance(path, int) else Path(path).stat()
            if os.path.samestat(current, self.movies.stat()):
                return nullcontext(iter((entry, entry)))
            return real_scandir(path)

        with patch.object(os, "scandir", side_effect=scandir):
            with self.assertRaisesRegex(inventory.InventoryError, "Movies: duplicate entry at ambiguous"):
                inventory.run(self.config)
        self.assertEqual(self.saved(), previous)

    def test_local_changes_outside_inventory_are_preserved(self):
        inventory.run(self.config)
        (self.repo / "README.md").write_text("staged", encoding="utf-8")
        self.git("add", "README.md")
        (self.repo / "README.md").write_text("working", encoding="utf-8")
        (self.music / "new").touch()
        inventory.run(self.config)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "README.md")
        self.assertEqual(self.git("diff", "--name-only"), "README.md")
        self.assertEqual(set(self.git("show", "--format=", "--name-only").splitlines()),
                         {"Music.txt", inventory.SUMMARY})

    def test_stage_created_during_publication_is_preserved(self):
        inventory.run(self.config)
        (self.movies / "new").touch()
        (self.repo / "user.txt").touch()
        real_run = inventory.Git.run

        def run(git, *args, **kwargs):
            if args[0] == "update-ref":
                self.git("add", "user.txt")
            return real_run(git, *args, **kwargs)

        with patch.object(inventory.Git, "run", run):
            inventory.run(self.config)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "user.txt")
        self.assertNotIn("user.txt", self.git("show", "--format=", "--name-only").splitlines())

    def test_existing_unmanaged_file_and_empty_directory_are_rejected(self):
        (self.repo / "README.md").write_text("keep this", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-m", "Add readme")
        head = self.git("rev-parse", "HEAD")
        (self.repo / "folder.txt").mkdir()
        for name in ("README.md", "folder.txt"):
            config = replace(self.config, sources=(replace(self.config.sources[0], snapshot=name),))
            with self.subTest(name=name), self.assertRaises(inventory.InventoryError):
                inventory.run(config)
            self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "keep this")
        self.assertTrue((self.repo / "folder.txt").is_dir())
        self.assertEqual(self.git("for-each-ref", "refs/heads", cwd=self.remote), "")

    def test_existing_snapshot_from_legacy_commit_can_be_updated(self):
        real_run = inventory.Git.run

        def run(git, *args, **kwargs):
            if args[0] == "commit-tree":
                args = args[:-2]
            return real_run(git, *args, **kwargs)

        with patch.object(inventory.Git, "run", run):
            inventory.run(self.config)
        legacy = self.saved()[0]
        self.assertNotIn(inventory.COMMIT_TRAILER, self.git("show", "-s", "--format=%B"))
        (self.movies / "new").touch()
        inventory.run(self.config)
        self.assertIn(b"new", self.saved()[1])
        self.assertEqual(self.git("rev-parse", "HEAD^"), legacy)

    def test_inherited_git_environment_cannot_redirect_the_clone(self):
        other = self.root / "other"
        self.git("clone", self.remote, other, cwd=self.root)
        with patch.dict(os.environ, {
            "GIT_DIR": str(other / ".git"),
            "GIT_WORK_TREE": str(other),
            "GIT_COMMON_DIR": str(other / ".git"),
            "GIT_OBJECT_DIRECTORY": str(other / ".git" / "objects"),
            "GIT_INDEX_FILE": str(other / ".git" / "index"),
        }):
            inventory.run(self.config)
        self.assertEqual(self.git("for-each-ref", "refs/heads", cwd=other), "")
        self.assertEqual(self.git("rev-parse", "main", cwd=self.remote), self.saved()[0])

    def test_incompatible_attributes_stop_before_publication(self):
        (self.repo / ".gitattributes").write_text("Movies.txt ident\n", encoding="utf-8")
        if os.name != "nt":
            (self.movies / "$Id: edition $").touch()
        with self.assertRaisesRegex(inventory.InventoryError, "attribute ident"):
            inventory.run(self.config)
        self.assertFalse((self.repo / "Movies.txt").exists())
        self.assertEqual(self.git("for-each-ref", "refs/heads"), "")

    def test_overlong_snapshot_reports_the_source(self):
        name = "a" * 252
        source = inventory.Source(PurePosixPath(name), name + ".txt")
        with self.assertRaisesRegex(inventory.InventoryError, "snapshot name is too long for " + name):
            inventory.run(replace(self.config, sources=(source,)))

    @unittest.skipUnless(sys.platform == "linux", "requires Linux mount descriptors")
    def test_crossing_nested_mount_preserves_previous_run(self):
        inventory.run(self.config)
        previous = self.saved()
        wrong_mount = self.movies / "Nested"
        wrong_mount.mkdir()
        info = wrong_mount.stat()

        def mount_id(fd):
            target = os.fstat(fd)
            return "2" if (info.st_dev, info.st_ino) == (target.st_dev, target.st_ino) else "1"

        self.mock_directory_mount.side_effect = mount_id
        with self.assertRaisesRegex(inventory.InventoryError, "crosses the CIFS mount"):
            inventory.run(self.config)
        self.assertEqual(self.saved(), previous)
        config = replace(self.config, sources=(
            inventory.Source(PurePosixPath("Movies/Nested"), "Nested.txt"),
        ))
        with self.assertRaisesRegex(inventory.InventoryError, "crosses the CIFS mount"):
            inventory.run(config)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux directory descriptors")
    def test_deep_tree(self):
        import resource

        current = self.movies
        paths = []
        try:
            for _ in range(1100):
                current = current / "d"
                current.mkdir()
                paths.append(current)
            (current / "leaf").touch()
            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            resource.setrlimit(resource.RLIMIT_NOFILE, (32 if soft < 0 else min(soft, 32), hard))
            try:
                with inventory.directory_handle(self.movies) as directory:
                    stream = io.StringIO()
                    self.assertEqual(inventory.render_tree(directory, "Movies", stream, "1"), (1, 1100))
                    self.assertTrue(stream.getvalue().endswith("└── leaf\n"))
            finally:
                resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        finally:
            (current / "leaf").unlink(missing_ok=True)
            for path in reversed(paths):
                path.rmdir()

    def test_tracking_lock_after_remote_acceptance_is_reported(self):
        inventory.run(self.config)
        initial = self.saved()[0]
        (self.movies / "new").touch()
        lock = self.repo / ".git" / "refs" / "remotes" / "origin" / "main.lock"
        real_start = subprocess.Popen

        def start(args, **kwargs):
            if args[args.index("--literal-pathspecs") + 1] == "push":
                lock.touch()
            return real_start(args, **kwargs)

        with patch.object(inventory.subprocess, "Popen", start):
            with self.assertRaises(inventory.InventoryError):
                inventory.run(self.config)
        saved = self.saved()
        self.assertNotEqual(initial, saved[0])
        self.assertEqual(self.git("rev-parse", "main", cwd=self.remote), saved[0])
        self.assertEqual(self.git("rev-parse", "origin/main"), initial)
        with self.assertRaisesRegex(inventory.InventoryError, "Git lock exists"):
            inventory.run(self.config)
        lock.unlink()
        inventory.run(self.config)
        self.assertEqual(self.saved(), saved)
        self.assertEqual(self.git("rev-parse", "origin/main"), saved[0])

    def test_push_checks_only_first_matching_tracking_ref(self):
        self.git("config", "--add", "remote.origin.fetch", "+refs/heads/main:refs/remotes/extra/main")
        inventory.run(self.config)
        head = self.saved()[0]
        self.assertEqual(self.git("rev-parse", "origin/main"), head)
        self.assertEqual(self.git("for-each-ref", "refs/remotes/extra"), "")
        inventory.run(self.config)
        self.assertEqual(self.saved()[0], head)

    def install_ref_kill_hook(self, ref):
        hooks = self.root / "configured-hooks"
        hooks.mkdir()
        self.git("config", "core.hooksPath", hooks)
        hook = hooks / "reference-transaction"
        hook.write_text(
            "#!/bin/sh\n"
            f'if test "$1" = prepared && grep -q " {ref}$"; then\n'
            '    kill -KILL "$PPID"\n'
            "fi\n",
            encoding="ascii",
        )
        hook.chmod(0o700)
        return hook

    @unittest.skipUnless(sys.platform == "linux", "requires Linux Git ref locks and SIGKILL")
    def test_sigkill_during_update_ref_recovers_owned_locks(self):
        inventory.run(self.config)
        old = self.saved()
        (self.movies / "new").touch()
        hook = self.install_ref_kill_hook("refs/heads/main")
        with self.assertRaisesRegex(inventory.InventoryError, "git update-ref failed"):
            inventory.run(self.config)
        git_dir = self.repo / ".git"
        self.assertTrue((git_dir / "refs/heads/main.lock").is_file())
        self.assertTrue((git_dir / "HEAD.lock").is_file())
        self.assertEqual(self.saved(), old)
        hook.unlink()
        inventory.run(self.config)
        self.assertFalse((git_dir / "refs/heads/main.lock").exists())
        self.assertFalse((git_dir / "HEAD.lock").exists())
        self.assertIn(b"new", self.saved()[1])
        self.assertEqual(self.git("rev-parse", "HEAD^"), old[0])

    @unittest.skipUnless(sys.platform == "linux", "requires Linux Git ref locks and SIGKILL")
    def test_sigkill_after_remote_acceptance_recovers_tracking_lock(self):
        inventory.run(self.config)
        old = self.saved()[0]
        (self.movies / "new").touch()
        hook = self.install_ref_kill_hook("refs/remotes/origin/main")
        with self.assertRaisesRegex(inventory.InventoryError, "git push failed"):
            inventory.run(self.config)
        lock = self.repo / ".git" / "refs/remotes/origin/main.lock"
        self.assertTrue(lock.is_file())
        saved = self.saved()
        self.assertEqual(self.git("rev-parse", "main", cwd=self.remote), saved[0])
        self.assertEqual(self.git("rev-parse", "origin/main"), old)
        hook.unlink()
        inventory.run(self.config)
        self.assertFalse(lock.exists())
        self.assertEqual(self.saved(), saved)
        self.assertEqual(self.git("rev-parse", "origin/main"), saved[0])

    @unittest.skipUnless(sys.platform == "linux", "requires Linux Git ref locks and SIGKILL")
    def test_recovery_keeps_a_replacement_lock(self):
        inventory.run(self.config)
        old = self.saved()
        (self.movies / "new").touch()
        hook = self.install_ref_kill_hook("refs/heads/main")
        with self.assertRaisesRegex(inventory.InventoryError, "git update-ref failed"):
            inventory.run(self.config)
        lock = self.repo / ".git" / "refs/heads/main.lock"
        replacement = lock.with_suffix(".temporary")
        replacement.write_bytes(b"lock from another operation")
        os.replace(replacement, lock)
        hook.unlink()
        with self.assertRaisesRegex(inventory.InventoryError, "Git lock exists"):
            inventory.run(self.config)
        self.assertEqual(lock.read_bytes(), b"lock from another operation")
        self.assertEqual(self.saved(), old)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("cc"), "requires Linux and a C compiler")
    def test_sigkill_before_ref_registration_and_during_index_write(self):
        library = self.root / "kill_git_lock.so"
        subprocess.run(["cc", "-shared", "-fPIC", "-o", library,
                        Path(__file__).with_name("kill_git_lock.c"), "-ldl"], check=True)
        inventory.run(self.config)
        real_start = subprocess.Popen
        for operation, name in (
            ("update-ref", "refs/heads/main.lock"),
            ("push", "refs/remotes/origin/main.lock"),
            ("reset", "index.lock"),
        ):
            with self.subTest(operation=operation):
                old = self.saved()[0]
                (self.movies / operation).touch()
                relative = ".git/" + name
                lock = self.repo / relative

                def start(args, **kwargs):
                    if args[args.index("--literal-pathspecs") + 1] == operation:
                        kwargs["env"].update(
                            LD_PRELOAD=str(library),
                            NAS_TEST_REPOSITORY=str(self.repo.resolve()),
                            NAS_TEST_LOCK_PATH=relative,
                        )
                        if operation == "reset":
                            kwargs["env"]["NAS_TEST_KILL_ON_WRITE"] = "1"
                    return real_start(args, **kwargs)

                with patch.object(inventory.subprocess, "Popen", start):
                    with self.assertRaisesRegex(inventory.InventoryError, f"git {operation} failed .* -9"):
                        inventory.run(self.config)
                self.assertTrue(lock.is_file())
                operation_dir = self.repo / ".git" / inventory.GIT_OPERATION
                self.assertFalse((operation_dir / "pins" / name).exists())
                if operation == "reset":
                    self.assertGreater(lock.stat().st_size, 0)
                local = self.saved()[0]
                remote = self.git("rev-parse", "main", cwd=self.remote)
                self.assertEqual(remote, local if operation == "push" else old)
                if operation == "update-ref":
                    self.assertEqual(local, old)
                inventory.run(self.config)
                self.assertFalse(lock.exists())
                self.assertEqual(self.git("rev-parse", "HEAD^"), old)
                self.assertIn(operation.encode(), self.saved()[1])
                self.assertEqual(self.git("rev-parse", "origin/main"), self.saved()[0])

    def test_failed_push_is_retried_without_new_commit(self):
        inventory.run(self.config)
        old = self.saved()
        offline = self.root / "offline.git"
        self.remote.rename(offline)
        (self.movies / "new").touch()
        with self.assertRaisesRegex(inventory.InventoryError, "git push failed"):
            inventory.run(self.config)
        saved = self.saved()
        self.assertNotEqual(saved[0], old[0])
        self.assertEqual(self.git("rev-parse", "main", cwd=offline), old[0])
        self.remote = offline.rename(self.remote)
        inventory.run(self.config)
        self.assertEqual(self.saved(), saved)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.remote), saved[0])

    def test_thresholds(self):
        config = inventory.Config(self.repo, self.mount, self.config.sources, commit_limit=1, size_limit=1)
        with self.assertLogs(inventory.LOG, logging.WARNING) as output:
            inventory.run(config)
        self.assertTrue(any("Commit count" in line for line in output.output))
        self.assertTrue(any("Repository size" in line for line in output.output))
        self.assertEqual(self.saved()[1], b"Movies/\n")

    def test_run_lock(self):
        lock = self.repo / ".git" / "nas-inventory.lock"
        with inventory.exclusive_run(lock):
            with self.assertRaisesRegex(inventory.InventoryError, "run lock"):
                inventory.run(self.config)
        inventory.run(self.config)

    @unittest.skipUnless(sys.platform == "linux", "requires inherited flock")
    def test_live_git_inherits_lock_after_python_is_killed(self):
        script = """
from pathlib import Path
import sys
import inventory

repo = Path(sys.argv[1])
git = inventory.Git(inventory.Config(repo, repo, ()))
with inventory.exclusive_run(repo / '.git' / 'nas-inventory.lock') as lock:
    git.lock_fd = lock
    git.run('-c', 'alias.hold=!touch .git/started; while test ! -e .git/release; do sleep 0.02; done', 'hold')
"""
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", script, str(self.repo)],
            cwd=Path(inventory.__file__).parent, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            marker = self.repo / ".git" / "started"
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline and process.poll() is None:
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            process.kill()
            process.wait(timeout=5)
            with self.assertRaisesRegex(inventory.InventoryError, "run lock"):
                inventory.run(self.config)
        finally:
            (self.repo / ".git" / "release").touch()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        deadline = time.monotonic() + 5
        while True:
            try:
                inventory.run(self.config)
                break
            except inventory.InventoryError as error:
                if "run lock" not in str(error) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux process groups")
    def test_real_git_timeout_releases_child_lock(self):
        git = inventory.Git(replace(self.config, git_timeout=1))
        with inventory.exclusive_run(self.repo / ".git" / "nas-inventory.lock") as lock:
            git.lock_fd = lock
            with self.assertRaisesRegex(inventory.InventoryError, "timed out after 1s"):
                git.run("-c", "alias.hold=!touch .git/started; sleep 30", "hold")
        self.assertTrue((self.repo / ".git" / "started").exists())
        inventory.run(self.config)

    def test_git_timeouts_preserve_history(self):
        inventory.run(self.config)
        old = self.saved()
        (self.movies / "new").touch()
        original = subprocess.Popen

        def timeout_at(operation, seconds):
            def start(args, **kwargs):
                if args[args.index("--literal-pathspecs") + 1] == operation:
                    process = original(
                        [sys.executable, "-c", "import time; time.sleep(30)"], **kwargs,
                    )

                    def communicate(timeout):
                        self.assertEqual(timeout, seconds)
                        raise subprocess.TimeoutExpired(args, timeout)

                    process.communicate = communicate
                    return process
                return original(args, **kwargs)
            return start

        with patch.object(inventory.subprocess, "Popen", side_effect=timeout_at("hash-object", 60)):
            with self.assertRaisesRegex(inventory.InventoryError, "timed out after 60s"):
                inventory.run(self.config)
        self.assertEqual(self.saved(), old)
        with patch.object(inventory.subprocess, "Popen", side_effect=timeout_at("push", 240)):
            with self.assertRaisesRegex(inventory.InventoryError, "timed out after 240s"):
                inventory.run(self.config)
        new = self.saved()
        self.assertNotEqual(new[0], old[0])
        inventory.run(self.config)
        self.assertEqual(self.saved(), new)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.remote), new[0])

    def test_process_exit_during_scan_and_publication(self):
        inventory.run(self.config)
        old = self.saved()
        (self.movies / "new").touch()
        (self.music / "new").touch()
        script = """
import os
from pathlib import Path
import sys
from unittest.mock import patch
import inventory

repo, mount = map(Path, sys.argv[1:3])
phase = sys.argv[3]
sources = tuple(inventory.Source(inventory.PurePosixPath(name), name + '.txt')
                for name in ('Movies', 'Music'))
config = inventory.Config(repo, mount, sources)
real_tree, real_replace = inventory.render_tree, os.replace
def tree(directory, name, stream, mount_id, warn):
    if phase == 'scan' and name == 'Music':
        os._exit(79)
    return real_tree(directory, name, stream, mount_id, warn)

def replace(source, target):
    real_replace(source, target)
    if phase == 'journal' and target.name == 'transaction.json':
        (repo / '.git' / 'refs' / 'heads' / 'main.lock').touch()
        os._exit(79)
    if phase == 'publication' and target == repo / 'Movies.txt':
        os._exit(79)

with patch.object(inventory, 'cifs_mount', return_value=('1', 'utf8')), \\
     patch.object(inventory, 'directory_mount_id', return_value='1'), \\
     patch.object(inventory, 'render_tree', tree), patch.object(os, 'replace', replace):
    inventory.run(config)
"""
        for phase in ("scan", "journal", "publication"):
            with self.subTest(phase=phase):
                process = subprocess.run(
                    [sys.executable, "-c", script, str(self.repo), str(self.mount), phase],
                    cwd=Path(inventory.__file__).parent, capture_output=True, check=False,
                )
                self.assertEqual(process.returncode, 79, process.stderr.decode(errors="replace"))
                if phase != "publication":
                    self.assertEqual(self.saved(), old)
                    if phase == "journal":
                        lock = self.repo / ".git" / "refs" / "heads" / "main.lock"
                        with self.assertRaisesRegex(inventory.InventoryError, "Git lock exists"):
                            inventory.run(self.config)
                        self.assertTrue(lock.exists())
                        lock.unlink()
                else:
                    self.assertIn("Movies.txt", self.git("show", "--format=", "--name-only"))
                    self.assertIn("Music.txt", self.git("show", "--format=", "--name-only"))
                    self.assertEqual(self.git("rev-parse", "HEAD^"), old[0])
        inventory.run(self.config)
        self.assertIn(b"new", self.saved()[1])
        self.assertIn(b"new", self.saved()[2])
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "2")
        self.assertEqual(self.git("status", "--porcelain"), "")


class FormatAndConfigTests(unittest.TestCase):
    def test_escape(self):
        self.assertEqual(inventory.escaped("a\t\nb\\c\x1b\u2028\udcff"), r"a\x09\x0ab\\c\x1b\u2028\udcff")

    def test_suspicious_filename_patterns(self):
        for name in ("bad??name", "bad�name", "bad\udcffname"):
            self.assertIsNotNone(inventory.SUSPECT_NAME.search(name))
        for name in ("one?mark", "кино", "漢字🎵"):
            self.assertIsNone(inventory.SUSPECT_NAME.search(name))

    @unittest.skipUnless(sys.platform == "linux", "requires Linux mountinfo")
    def test_cifs_encoding_comes_from_the_effective_mount(self):
        mountinfo = (
            "41 20 0:44 / /mnt/nas rw - autofs systemd-1 rw\n"
            "42 41 0:45 / /mnt/nas ro - cifs //nas/share ro,iocharset=utf8,vers=3.1.1\n"
            "43 20 0:46 / /mnt/other ro - cifs //nas/other ro,iocharset=cp1251\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(inventory, "directory_mount_id", return_value="42"), \
                    patch("builtins.open", mock_open(read_data=mountinfo)):
                self.assertEqual(inventory.cifs_mount(temporary), ("42", "utf8"))

    def test_example_config(self):
        if os.name == "nt":
            self.skipTest("example uses Linux absolute paths")
        config = inventory.load_config(Path(inventory.__file__).with_name("config.example.toml"))
        self.assertEqual(len(config.sources), 3)
        self.assertEqual((config.git_timeout, config.push_timeout), (60, 240))

    @unittest.skipUnless(sys.platform == "linux", "requires Linux mountinfo")
    def test_real_non_cifs_mount_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            with inventory.directory_handle(temporary) as directory:
                with self.assertRaisesRegex(inventory.InventoryError, "CIFS"):
                    inventory.cifs_mount(directory)
