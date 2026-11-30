"""Isolated tests for the fixed installer's three-module digest gate."""
import hashlib
import importlib.util
from pathlib import Path
import unittest

spec=importlib.util.spec_from_file_location("runtime_installer",Path(__file__).with_name("upgrade-runtime.py"))
installer=importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)

class RuntimeDigestTests(unittest.TestCase):
    def test_every_module_requires_independent_digest(self):
        modules={name:("reviewed "+name).encode() for name in installer.NAMES}
        pins=[hashlib.sha256(modules[name]).hexdigest() for name in installer.NAMES]
        installer.verify_reviewed_digests(modules,*pins)
        for index in range(len(pins)):
            invalid=pins.copy()
            invalid[index]=None
            with self.assertRaises(ValueError):
                installer.verify_reviewed_digests(modules,*invalid)
        modules["preview_journal.py"]=b"changed"
        with self.assertRaises(ValueError):
            installer.verify_reviewed_digests(modules,*pins)

    def test_source_requires_exact_clean_checkout_root(self):
        import subprocess
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as temp:
            checkout = Path(temp).resolve()
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            subprocess.run(
                ["git", "-C", str(checkout), "-c", "user.name=Test",
                 "-c", "user.email=test@example.invalid", "commit", "-qm",
                 "candidate", "--allow-empty"], check=True
            )
            sha = installer.git(checkout, "rev-parse", "HEAD").decode().strip()
            self.assertEqual(installer.verify_source_checkout(checkout, sha), sha)
            with self.assertRaisesRegex(SystemExit, "exact reviewed SHA"):
                installer.verify_source_checkout(checkout, "0" * 40)
            subdir = checkout / "nested"
            subdir.mkdir()
            with self.assertRaisesRegex(SystemExit, "checkout root"):
                installer.verify_source_checkout(subdir, sha)
            (subdir / "dirty").touch()
            with self.assertRaisesRegex(SystemExit, "contains changes"):
                installer.verify_source_checkout(checkout, sha)

    def test_source_rejects_dynamic_git_config_without_loading_includes(self):
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as temp:
            checkout = Path(temp).resolve()
            installer.git(checkout, "init", "--quiet")
            for key in ("filter.example.clean", "include.path", "core.fsmonitor",
                        "submodule.example.update", "extensions.worktreeConfig"):
                with self.subTest(key=key):
                    # Write the entry as data, then check the installer rejects it
                    # without including or invoking the configured value.
                    config = checkout / ".git" / "config"
                    original = config.read_bytes()
                    installer.git(checkout, "config", "--file", str(config), key, "missing-config")
                    try:
                        with self.assertRaisesRegex(SystemExit, "Unsupported MacCI source Git"):
                            installer.verify_source_git_config(checkout)
                    finally:
                        config.write_bytes(original)
