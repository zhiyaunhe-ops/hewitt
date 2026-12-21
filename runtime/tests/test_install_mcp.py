"""Contract tests for runtime/install_mcp.py including YonCode user MCP registration."""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RUNTIME))
import install_mcp  # noqa: E402


class InstallMcpTest(unittest.TestCase):
    def test_yoncode_user_mcp_registered_when_home_dir_exists(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / "home"
            ws = Path(name) / "ws"
            yoncode_dir = home / ".yoncode"
            yoncode_dir.mkdir(parents=True)
            ws.mkdir(parents=True)
            existing = {
                "mcpServers": {
                    "browser-ai": {"command": "node", "args": ["mcp.js"]},
                    "message-cli": {"command": "python", "args": ["mcp_server.py"]},
                }
            }
            mcp_file = yoncode_dir / "mcp.json"
            mcp_file.write_text(json.dumps(existing, indent=2), encoding="utf-8")

            buf = io.StringIO()
            with (
                mock.patch.object(Path, "home", return_value=home),
                mock.patch.dict("os.environ", {"APPDATA": ""}, clear=False),
                mock.patch.object(sys, "argv", ["install_mcp.py", "--workspace", str(ws)]),
                mock.patch("sys.stdout", buf),
            ):
                rc = install_mcp.main()
            self.assertEqual(0, rc)
            codex_line = next(l for l in buf.getvalue().splitlines() if l.startswith("Codex CLI"))
            self.assertIn("skipped", codex_line)
            self.assertIn("YonCode (user)", buf.getvalue())
            self.assertIn("written", buf.getvalue())

            saved = json.loads(mcp_file.read_text(encoding="utf-8"))
            self.assertIn("browser-ai", saved["mcpServers"])
            self.assertIn("message-cli", saved["mcpServers"])
            self.assertEqual(install_mcp.json_entry(), saved["mcpServers"]["yonclaw-tasks"])

            # Idempotent second run reports ok without rewriting.
            buf2 = io.StringIO()
            with (
                mock.patch.object(Path, "home", return_value=home),
                mock.patch.dict("os.environ", {"APPDATA": ""}, clear=False),
                mock.patch.object(sys, "argv", ["install_mcp.py", "--workspace", str(ws)]),
                mock.patch("sys.stdout", buf2),
            ):
                rc2 = install_mcp.main()
            self.assertEqual(0, rc2)
            yoncode_line = next(l for l in buf2.getvalue().splitlines() if l.startswith("YonCode (user)"))
            self.assertIn("ok", yoncode_line)

    def test_yoncode_user_mcp_created_when_dir_exists_and_skipped_when_absent(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name) / "home"
            ws = Path(name) / "ws"
            home.mkdir()
            ws.mkdir()

            # Without ~/.yoncode directory, YonCode target is skipped cleanly.
            buf = io.StringIO()
            with (
                mock.patch.object(Path, "home", return_value=home),
                mock.patch.dict("os.environ", {"APPDATA": ""}, clear=False),
                mock.patch.object(sys, "argv", ["install_mcp.py", "--workspace", str(ws)]),
                mock.patch("sys.stdout", buf),
            ):
                self.assertEqual(0, install_mcp.main())
            self.assertFalse((home / ".yoncode" / "mcp.json").exists())
            yoncode_line = next(l for l in buf.getvalue().splitlines() if l.startswith("YonCode (user)"))
            self.assertIn("skipped", yoncode_line)

            # Once ~/.yoncode exists, mcp.json is created automatically.
            (home / ".yoncode").mkdir()
            buf2 = io.StringIO()
            with (
                mock.patch.object(Path, "home", return_value=home),
                mock.patch.dict("os.environ", {"APPDATA": ""}, clear=False),
                mock.patch.object(sys, "argv", ["install_mcp.py", "--workspace", str(ws)]),
                mock.patch("sys.stdout", buf2),
            ):
                self.assertEqual(0, install_mcp.main())
            mcp_file = home / ".yoncode" / "mcp.json"
            self.assertTrue(mcp_file.is_file())
            saved = json.loads(mcp_file.read_text(encoding="utf-8"))
            self.assertEqual(install_mcp.json_entry(), saved["mcpServers"]["yonclaw-tasks"])


if __name__ == "__main__":
    unittest.main()
