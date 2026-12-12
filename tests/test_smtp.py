import os
from email import policy
from email.parser import BytesParser
from pathlib import Path
from queue import Queue
import socketserver
import subprocess
import tempfile
from threading import Thread
import unittest


class SMTPReceiver(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        self.wfile.write(b"220 localhost test SMTP\r\n")
        recipient = b""
        for line in self.rfile:
            command = line.split(maxsplit=1)[0].upper()
            if command in (b"EHLO", b"HELO"):
                self.wfile.write(b"250-localhost\r\n250 8BITMIME\r\n")
            elif command == b"MAIL":
                self.wfile.write(b"250 OK\r\n")
            elif command == b"RCPT":
                recipient = line.strip()
                self.wfile.write(b"250 OK\r\n")
            elif command == b"DATA":
                self.wfile.write(b"354 End with a dot\r\n")
                lines = []
                for data in self.rfile:
                    if data == b".\r\n":
                        self.server.received.put((recipient, b"".join(lines)))
                        self.wfile.write(b"250 Accepted\r\n")
                        break
                    lines.append(data[1:] if data.startswith(b"..") else data)
            elif command == b"QUIT":
                self.wfile.write(b"221 Bye\r\n")
                return
            else:
                self.wfile.write(b"502 Unsupported command\r\n")


@unittest.skipUnless(os.name == "posix" and os.access("/usr/bin/msmtp", os.X_OK), "requires /usr/bin/msmtp")
class SMTPTests(unittest.TestCase):
    def test_warning_is_delivered_over_smtp(self):
        source = Path(__file__).resolve().parents[1] / "scripts" / "notify.sh"
        invocation = "a" * 32
        recipient = "recipient@example.invalid"
        warning = "WARNING Проверка кодировки"

        with tempfile.TemporaryDirectory() as temporary, socketserver.TCPServer(
            ("127.0.0.1", 0), SMTPReceiver,
        ) as server:
            server.received = Queue()
            server.timeout = 5
            config = Path(temporary) / "msmtprc"
            config.write_text(
                f"account default\nhost 127.0.0.1\nport {server.server_address[1]}\n"
                "from sender@example.invalid\nauth off\ntls off\n",
                encoding="ascii",
            )
            config.chmod(0o600)
            script = Path(temporary) / "notify.sh"
            script.write_text(source.read_text(encoding="utf-8").replace("/root/.msmtprc", str(config)),
                              encoding="utf-8")
            journalctl = Path(temporary) / "journalctl"
            journalctl.write_text(
                '#!/bin/sh\n[ "$4" = "_SYSTEMD_INVOCATION_ID=$MONITOR_INVOCATION_ID" ] || exit 1\n'
                'printf "%s\\n" "$TEST_WARNING"\n',
                encoding="utf-8",
            )
            journalctl.chmod(0o700)
            receiver = Thread(target=server.handle_request)
            receiver.start()
            try:
                env = dict(os.environ, PATH=f"{temporary}:{os.defpath}", MONITOR_SERVICE_RESULT="success",
                           MONITOR_INVOCATION_ID=invocation, NAS_INVENTORY_MAIL_TO=recipient, TEST_WARNING=warning)
                result = subprocess.run(["sh", script], env=env, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                envelope, payload = server.received.get(timeout=2)
            finally:
                receiver.join()
        self.assertIn(f"<{recipient}>".encode(), envelope)
        message = BytesParser(policy=policy.default).parsebytes(payload)
        self.assertEqual(message["To"], recipient)
        self.assertEqual(message["Subject"], "NAS Inventory: WARNING")
        self.assertEqual(message.get_content_charset(), "utf-8")
        self.assertIn("Result: success", message.get_content())
        self.assertIn(warning, message.get_content())
