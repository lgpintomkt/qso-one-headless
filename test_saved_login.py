import base64
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import capture_wsl as client


class SavedLogin(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"private"/"login.dpapi"
        self.enterContext(patch("capture_wsl.login_path", return_value=self.path))
        self.pair = ["example@example.invalid", "dummy secret %$!"]

    def test_pipe_only(self):
        with patch("subprocess.run", return_value=SimpleNamespace(stdout=b"QUJDRA==\r\n")) as run:
            self.assertEqual(client.dpapi(b"test secret"), b"ABCD")
            args, kw = run.call_args
            self.assertNotIn("test secret", str(args))
            self.assertNotIn(base64.b64encode(b"test secret").decode(), str(args))
            self.assertIn("CurrentUser", str(args))
            self.assertEqual(kw["input"], base64.b64encode(b"test secret")+b"\n")

    def test_local_store(self):
        self.assertIsNone(client.saved_login(self.path))
        with patch("capture_wsl.dpapi", side_effect=lambda data, **kw: data[::-1]), \
                patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True), \
                patch("builtins.print") as output:
            client.store_login(self.path, self.pair)
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(client.saved_login(self.path), self.pair)
            client.store_login(self.path, ["new", "replacement"])
            self.assertEqual(client.saved_login(self.path), ["new", "replacement"])
            client.manage_login("--login-status")
            client.manage_login("--forget-login")
            self.assertNotIn("replacement", str(output.call_args_list))
            self.assertFalse(self.path.exists())

    def test_protection_failure_keeps_previous(self):
        self.path.parent.mkdir()
        self.path.write_bytes(b"old")
        with patch("capture_wsl.dpapi", side_effect=[b"protected",b"mismatch"]), self.assertRaises(SystemExit):
            client.store_login(self.path, self.pair)
        self.assertEqual(self.path.read_bytes(), b"old")

    def test_unsafe_permissions_refused(self):
        self.path.parent.mkdir()
        self.path.write_bytes(b"bad")
        os.chmod(self.path, 0o644)
        with patch("capture_wsl.dpapi") as decrypt, self.assertRaises(SystemExit):
            client.saved_login(self.path)
        decrypt.assert_not_called()
