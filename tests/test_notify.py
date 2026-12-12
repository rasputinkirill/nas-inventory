import os
from pathlib import Path
import shlex
import socket
import subprocess
import tempfile
import unittest


@unittest.skipUnless(os.name == "posix", "requires a POSIX shell")
class NotificationTests(unittest.TestCase):
    def test_documented_msmtp_setup_preserves_existing_config(self):
        repository = Path(__file__).resolve().parents[1]
        command = next(line for line in (repository / "README.md").read_text(encoding="utf-8").splitlines()
                       if line.startswith("sudo sh -c ") and "/root/.msmtprc" in line)
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / ".msmtprc"
            args = shlex.split(command.removesuffix(" &&"))
            args[3] = args[3].replace("/root/.msmtprc", shlex.quote(str(config)))
            subprocess.run(args[1:], cwd=repository, check=True)
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            self.assertEqual(config.read_bytes(), (repository / "examples" / "msmtprc.example").read_bytes())
            config.write_text("existing SMTP configuration", encoding="utf-8")
            result = subprocess.run(args[1:], cwd=repository, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(config.read_text(encoding="utf-8"), "existing SMTP configuration")

    def test_mail_uses_only_the_monitored_invocation(self):
        source = Path(__file__).resolve().parents[1] / "scripts" / "notify.sh"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = root / "notify.sh"
            script.write_text(source.read_text().replace("/usr/bin/msmtp", str(root / "msmtp")))
            journalctl = root / "journalctl"
            journalctl.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGS"\nprintf "%s\\n" "$LOG"\n'
                                  'exit "$JOURNAL_EXIT"\n')
            msmtp = root / "msmtp"
            msmtp.write_text('#!/bin/sh\ncat > "$MAIL"\nexit "${SMTP_EXIT:-0}"\n')
            for executable in (journalctl, msmtp):
                executable.chmod(0o700)
            invocation = "a" * 32
            mail = root / "mail"
            args = root / "args"
            for result, log, subject, journal_exit, smtp_exit, exit_code in (
                ("success", "INFO ready", None, 0, 0, 0),
                ("success", "WARNING Проверка", "WARNING", 0, 0, 0),
                ("exit-code", "ERROR Ошибка", "ERROR", 0, 0, 0),
                ("timeout", "ERROR Timeout", "ERROR", 0, 1, 1),
                ("exit-code", "partial journal", "ERROR", 1, 0, 0),
                ("success", "WARNING partial journal", None, 1, 0, 1),
            ):
                with self.subTest(result=result, log=log):
                    mail.unlink(missing_ok=True)
                    env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", LOG=log,
                               MAIL=str(mail), ARGS=str(args), SMTP_EXIT=str(smtp_exit), JOURNAL_EXIT=str(journal_exit),
                               MONITOR_SERVICE_RESULT=result, MONITOR_INVOCATION_ID=invocation,
                               NAS_INVENTORY_MAIL_TO="test@example.invalid")
                    process = subprocess.run(["sh", script], env=env, capture_output=True)
                    self.assertEqual(process.returncode, exit_code)
                    self.assertEqual(args.read_text().splitlines(),
                                     ["--no-pager", "-o", "cat", f"_SYSTEMD_INVOCATION_ID={invocation}"])
                    if subject:
                        message = mail.read_text(encoding="utf-8")
                        self.assertIn(f"Subject: NAS Inventory: {subject}\n", message)
                        self.assertIn(f"Result: {result}\n", message)
                        self.assertIn(f"Host: {socket.gethostname()}\n", message)
                        self.assertIn(f"Invocation ID: {invocation}\n", message)
                        self.assertIn("Journal unavailable" if journal_exit else log, message)
                        if journal_exit:
                            self.assertNotIn(log, message)
                    else:
                        self.assertFalse(mail.exists())
                    if journal_exit:
                        self.assertIn(b"Could not read", process.stderr)
                    if smtp_exit:
                        self.assertIn(b"Failed to send", process.stderr)
