"""Locked tests for multi-platform, multi-environment sov-program.toml configs."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from sov_factory import program_config as pc


MINIMAL_LINUX = """
[program]
name = "demo-svc"
kind = "service"
runtime = "python"
"""

MULTI_PLATFORM_RUST = """
schema_version = 1

[program]
name = "cross-app"
kind = "desktop"
runtime = "rust"
targets = ["linux-x86_64", "macos-arm64", "windows-x86_64", "wasm"]
runner = "native"
toolchain = "rust-1.84"
environments = ["dev", "test", "uat", "prod"]

[limits]
max_file_lines = 450
max_src_lines = 2500
max_test_lines = 1500

[testing]
core_gates = true
property_fuzz = true
mutation = "nightly"
e2e_visual = "uat"
formal_proof = "lean4"

[attack_loop]
enabled = true
target_env = "test"
personas = ["happy_path", "sad_path", "security_redteam"]
require_reproducer = true
max_rounds = 4
auto_fix = true

[commands]
build = ["cargo", "build", "--release"]
test = ["cargo", "test"]
fuzz = ["cargo", "test", "--features", "proptest"]
mutation = ["cargo", "mutants"]
formal_proof = ["lake", "build"]

[deploy.uat]
host_role = "uat-app"
data_policy = "isolated-copy"
external_publish = false

[deploy.prod]
host_role = "apps-vm"
data_policy = "prod"
external_publish = true
requires_qual_gate = true
"""


class ProgramConfigTests(unittest.TestCase):
    def test_minimal_linux_defaults(self):
        cfg = pc.loads_program_config(MINIMAL_LINUX)
        self.assertEqual(cfg.schema_version, 1)
        self.assertEqual(cfg.name, "demo-svc")
        self.assertEqual(cfg.targets, ("linux-x86_64",))
        self.assertEqual(cfg.runner, "native")
        self.assertEqual(cfg.environments, ("dev", "test", "uat", "prod"))
        self.assertTrue(cfg.testing.core_gates)
        self.assertFalse(cfg.attack_loop.enabled)
        self.assertEqual(cfg.deploy["dev"].data_policy, "synthetic")
        self.assertFalse(cfg.deploy["uat"].external_publish)
        self.assertTrue(cfg.deploy["prod"].requires_qual_gate)

    def test_multi_platform_rust_and_attack_loop(self):
        cfg = pc.loads_program_config(MULTI_PLATFORM_RUST)
        self.assertEqual(cfg.targets, ("linux-x86_64", "macos-arm64", "windows-x86_64", "wasm"))
        self.assertEqual(cfg.toolchain, "rust-1.84")
        self.assertEqual(cfg.testing.formal_proof, "lean4")
        self.assertTrue(cfg.attack_loop.enabled)
        self.assertEqual(cfg.commands.build, ("cargo", "build", "--release"))
        self.assertTrue(cfg.deploy["prod"].external_publish)

    def test_forbids_prod_attack_loop_and_unreproducible_bugs(self):
        with self.assertRaisesRegex(pc.ProgramConfigError, "attack_loop.target_env"):
            pc.loads_program_config(MINIMAL_LINUX + '\n[attack_loop]\nenabled = true\ntarget_env = "prod"\n')
        with self.assertRaisesRegex(pc.ProgramConfigError, "require_reproducer"):
            pc.loads_program_config(MINIMAL_LINUX + '\n[attack_loop]\nenabled = true\ntarget_env = "test"\nrequire_reproducer = false\n')
        with self.assertRaisesRegex(pc.ProgramConfigError, "personas"):
            pc.loads_program_config(MINIMAL_LINUX + '\n[attack_loop]\nenabled = true\ntarget_env = "test"\npersonas = []\n')

    def test_forbids_unsafe_env_data_external_publish_and_prod_without_qual_gate(self):
        for bad, pattern in (
            (MINIMAL_LINUX + '\n[deploy.dev]\ndata_policy = "prod"\n', "unsafe dev"),
            (MINIMAL_LINUX + '\n[deploy.test]\nexternal_publish = true\n', "unsafe test"),
            (MINIMAL_LINUX + '\n[deploy.uat]\ndata_policy = "prod"\n', "unsafe uat"),
            (MINIMAL_LINUX + '\n[deploy.uat]\nexternal_publish = true\n', "unsafe uat"),
            (MINIMAL_LINUX + '\n[deploy.prod]\nrequires_qual_gate = false\n', "requires_qual_gate"),
            ('[program]\nname = "demo"\nkind = "service"\nruntime = "python"\nenvironments = ["prod"]\n[deploy.prod]\nexternal_publish = true\nrequires_qual_gate = false\n', "requires_qual_gate"),
            (MINIMAL_LINUX + '\n[testing]\ncore_gates = false\n', "testing policy"),
        ):
            with self.assertRaisesRegex(pc.ProgramConfigError, pattern):
                pc.loads_program_config(bad)

    def test_rejects_shell_strings_unknown_keys_bad_tables_and_controls(self):
        cfg = pc.loads_program_config(MINIMAL_LINUX + '\n[commands]\nbuild = ["cmake", "-D", "A=1", "-D", "B=2"]\n')
        self.assertEqual(cfg.commands.build, ("cmake", "-D", "A=1", "-D", "B=2"))
        for bad, pattern in (
            (MINIMAL_LINUX + '\n[commands]\ntest = "pytest -q"\n', "command"),
            (MINIMAL_LINUX + '\n[commands]\ntest = ["echo", "bad\\u001b[2J"]\n', "command"),
            (MINIMAL_LINUX + '\n[limits]\nmax_file_lines = true\n', "invalid integer"),
            ('[program]\nname = "x"\nkind = "cli"\nruntime = "python"\nunknown_key = 1\n', "unknown key in program"),
            ('limits = []\n' + MINIMAL_LINUX, "limits must be a table"),
            ('[program]\nname = "x"\nkind = "cli"\nruntime = "python"\ntargets = ["mars-os"]\n', "targets"),
            ('[program]\nname = "x"\nkind = "cli"\nruntime = "python"\ntargets = []\n', "non-empty"),
            ('[program]\nname = "demo\\n"\nkind = "cli"\nruntime = "python"\n', "program.name"),
            ('[program]\nname = "demo"\nkind = "cli"\nruntime = "python"\ntoolchain = "swift\\u007f"\n', "toolchain"),
            (MINIMAL_LINUX + '\n[deploy.uat]\nhost_role = "apps\\u001b[2J"\n', "host_role"),
            ('schema_version = 2\n' + MINIMAL_LINUX, "schema_version"),
            ('schema_version = true\n' + MINIMAL_LINUX, "schema_version"),
        ):
            with self.assertRaisesRegex(pc.ProgramConfigError, pattern):
                pc.loads_program_config(bad)

    def test_posix_pinned_load_supports_cwd_and_rejects_symlinks_ancestors_and_oversized(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            real_sub = root / "real" / "subdir"
            real_sub.mkdir(parents=True)
            cfg_file = real_sub / "sov-program.toml"
            cfg_file.write_text(MINIMAL_LINUX, encoding="utf-8")
            self.assertEqual(pc.load_program_config(real_sub).name, "demo-svc")
            self.assertEqual(pc.load_program_config(cfg_file).name, "demo-svc")

            # Current directory "." works cleanly via pinned cwd descriptor
            prev = os.getcwd()
            try:
                os.chdir(real_sub)
                self.assertEqual(pc.load_program_config(".").name, "demo-svc")
                self.assertEqual(pc.load_program_config(Path(".")).name, "demo-svc")
            finally:
                os.chdir(prev)

            # Empty string rejected
            with self.assertRaisesRegex(pc.ProgramConfigError, "empty"):
                pc.load_program_config("")

            # Leaf symlink, dir symlink, and nested ancestor symlink all rejected
            sub = root / "sub"
            sub.mkdir()
            (sub / "sov-program.toml").symlink_to(cfg_file)
            alias = root / "alias"
            alias.symlink_to(root / "real")
            for bad_path in (sub, alias, alias / "subdir", alias / "subdir" / "sov-program.toml"):
                with self.assertRaises(pc.ProgramConfigError):
                    pc.load_program_config(bad_path)

            # Oversized rejected
            big = root / "big.toml"
            big.write_text(MINIMAL_LINUX + "\n# " + ("a" * 70000) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(pc.ProgramConfigError, "MAX_CONFIG_BYTES"):
                pc.load_program_config(big)

    def test_windows_style_fallback_loads_local_manifest_and_blocks_symlinks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            p = root / "sov-program.toml"
            p.write_text(MINIMAL_LINUX, encoding="utf-8")
            sym = root / "sym.toml"
            sym.symlink_to(p)
            win_os = SimpleNamespace(O_RDONLY=os.O_RDONLY, O_BINARY=0, lstat=os.lstat, open=os.open, fstat=os.fstat, read=os.read, close=os.close, supports_dir_fd=set())
            real_sub = root / "real" / "sub"
            real_sub.mkdir(parents=True)
            (real_sub / "sov-program.toml").write_text(MINIMAL_LINUX, encoding="utf-8")
            alias = root / "alias"
            alias.symlink_to(root / "real")
            with mock.patch.object(pc, "os", win_os):
                self.assertEqual(pc.load_program_config(root).name, "demo-svc")
                with self.assertRaises(pc.ProgramConfigError):
                    pc.load_program_config(sym)
                with self.assertRaises(pc.ProgramConfigError):
                    pc.load_program_config(alias / "sub" / "sov-program.toml")


if __name__ == "__main__":
    unittest.main()
