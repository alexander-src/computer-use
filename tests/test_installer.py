"""Cross-platform manifest and installer script tests (install.sh, install.ps1, mcp_config.json)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = ROOT / "install.sh"
INSTALL_PS1 = ROOT / "install.ps1"
MCP_CONFIG = ROOT / "mcp_config.json"


class TestInstallerManifests(unittest.TestCase):
    def test_mcp_config_has_omp_thread_limit_and_valid_entrypoint(self):
        cfg = json.loads(MCP_CONFIG.read_text(encoding="utf-8"))
        self.assertIn("mcpServers", cfg)
        srv = cfg["mcpServers"]["computer-use"]
        self.assertIsInstance(srv.get("command"), str)
        self.assertTrue(srv["command"])
        self.assertIsInstance(srv.get("args"), list)
        self.assertEqual(len(srv["args"]), 1)
        self.assertTrue((ROOT / srv["args"][0]).is_file(), f"Missing entrypoint {srv['args'][0]}")
        self.assertEqual(srv.get("env", {}).get("OMP_THREAD_LIMIT"), "1")

    def test_install_ps1_exposes_standalone_launcher_parity(self):
        src = INSTALL_PS1.read_text(encoding="utf-8")
        for token in (
            "[switch]$Standalone",
            "[string]$Client",
            "[string]$Prefix",
            "[string]$BinDir",
            "[switch]$SkipSelftest",
            "computer-use-mcp.cmd",
            "computer-use-mcp.ps1",
            "OMP_THREAD_LIMIT",
        ):
            self.assertIn(token, src, f"Missing expected token in install.ps1: {token}")

    def test_install_sh_documents_cli_flags(self):
        src = INSTALL_SH.read_text(encoding="utf-8")
        for flag in ("--standalone", "--client", "--prefix", "--bin-dir", "--skip-selftest", "--no-download"):
            self.assertIn(flag, src, f"Missing expected flag in install.sh: {flag}")


@unittest.skipIf(sys.platform == "win32" or not shutil.which("bash"), "install.sh tests require POSIX with bash")
class TestInstallSh(unittest.TestCase):
    def _run_install(self, args: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        run_env = os.environ.copy()
        if env:
            run_env.update(env)
        return subprocess.run(
            ["bash", str(INSTALL_SH), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=run_env,
            timeout=30,
        )

    def test_bash_syntax_check(self):
        res = subprocess.run(["bash", "-n", str(INSTALL_SH)], capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_help_flag(self):
        for flag in ("--help", "-h"):
            res = self._run_install([flag])
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("Usage:", res.stdout)
            self.assertIn("--prefix", res.stdout)
            self.assertIn("--bin-dir", res.stdout)

    def test_rejects_unknown_flags_and_missing_values(self):
        cases = (
            (["--unknown-flag"], "Unknown option"),
            (["unexpected-arg"], "Unknown option"),
            (["--prefix"], "requires a value"),
            (["--prefix", "--standalone"], "requires a value"),
            (["--prefix="], "requires a value"),
            (["--bin-dir"], "requires a value"),
            (["--bin-dir", "--skip-selftest"], "requires a value"),
            (["--bin-dir="], "requires a value"),
            (["--client"], "requires a value"),
            (["--client="], "requires a value"),
            (["--client", "invalid_client"], "Invalid --client mode"),
        )
        for cli_args, expected_err in cases:
            res = self._run_install(cli_args)
            self.assertNotEqual(res.returncode, 0, msg=f"Expected failure for {cli_args!r}")
            self.assertIn(expected_err, res.stderr, msg=f"args={cli_args!r} stderr={res.stderr!r}")
            self.assertIn("Usage:", res.stderr, msg=f"args={cli_args!r} missing usage on stderr")

    def test_standalone_install_into_temp_prefix_and_bin_dir(self):
        with tempfile.TemporaryDirectory() as td:
            # Include spaces in paths to verify shell quoting safety in install.sh and generated launcher
            prefix_dir = Path(td) / "my prefix" / "computer-use"
            bin_dir = Path(td) / "my bin"

            res = self._run_install(
                [
                    "--standalone",
                    "--prefix", str(prefix_dir),
                    "--bin-dir", str(bin_dir),
                    "--no-download",
                    "--skip-selftest",
                ],
                env={"PYTHON_BIN": sys.executable},
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + "\n" + res.stderr)

            server_py = prefix_dir / "scripts" / "computer_use_mcp.py"
            self.assertTrue((prefix_dir / "plugin.json").is_file())
            self.assertTrue(server_py.is_file())

            cfg_path = prefix_dir / "mcp_config.json"
            self.assertTrue(cfg_path.is_file())
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            srv = cfg["mcpServers"]["computer-use"]
            self.assertEqual(srv["env"], {"OMP_THREAD_LIMIT": "1"})
            self.assertEqual(srv["args"], [str(server_py)])

            launcher = bin_dir / "computer-use-mcp"
            self.assertTrue(launcher.is_file())
            self.assertTrue(os.access(launcher, os.X_OK))

            # Verify generated POSIX sh launcher syntax and --help execution
            sh_check = subprocess.run(["sh", "-n", str(launcher)], capture_output=True, text=True, timeout=10)
            self.assertEqual(sh_check.returncode, 0, msg=sh_check.stderr)

            help_res = subprocess.run([str(launcher), "--help"], capture_output=True, text=True, timeout=15)
            self.assertEqual(help_res.returncode, 0, msg=help_res.stderr)
            self.assertIn("--selftest", help_res.stdout)

            # Verify installed launcher serves real MCP initialize + ping over stdio
            payload = (
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
                + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
                + "\n"
            )
            mcp_res = subprocess.run(
                [str(launcher)],
                input=payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
            )
            self.assertEqual(mcp_res.returncode, 0, msg=mcp_res.stderr)
            lines = [json.loads(ln) for ln in mcp_res.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 2, msg=mcp_res.stdout + "\n" + mcp_res.stderr)
            self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "computer-use")
            self.assertEqual(lines[1], {"jsonrpc": "2.0", "id": 2, "result": {}})


if __name__ == "__main__":
    unittest.main()
