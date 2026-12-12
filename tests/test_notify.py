import os
from pathlib import Path
import subprocess
import tempfile
import unittest


@unittest.skipUnless(os.name == "posix", "requires a POSIX shell")
class NotificationTests(unittest.TestCase):
    def test_mail_uses_only_the_monitored_invocation(self):
        source = Path(__file__).resolve().parents[1] / "scripts" / "notify.sh"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = root / "notify.sh"
            script.write_text(source.read_text().replace("/usr/bin/msmtp", str(root / "msmtp")))
            journalctl = root / "journalctl"
            journalctl.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGS"\nprintf "%s\\n" "$LOG"\n')
            msmtp = root / "msmtp"
            msmtp.write_text('#!/bin/sh\ncat > "$MAIL"\nexit "${SMTP_EXIT:-0}"\n')
            for executable in (journalctl, msmtp):
                executable.chmod(0o700)
            invocation = "a" * 32
            mail = root / "mail"
            args = root / "args"
            for result, log, subject, exit_code in (
                ("success", "INFO ready", None, 0),
                ("success", "WARNING Проверка", "WARNING", 0),
                ("exit-code", "ERROR Ошибка", "ERROR", 0),
                ("timeout", "ERROR Timeout", "ERROR", 1),
            ):
                with self.subTest(result=result, log=log):
                    mail.unlink(missing_ok=True)
                    env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", LOG=log,
                               MAIL=str(mail), ARGS=str(args), SMTP_EXIT=str(exit_code),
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
                        self.assertIn(log, message)
                    else:
                        self.assertFalse(mail.exists())
                    if exit_code:
                        self.assertIn(b"Failed to send", process.stderr)
