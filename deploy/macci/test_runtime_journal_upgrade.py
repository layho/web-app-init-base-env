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

    def test_every_companion_requires_independent_digest(self):
        modules = {name: ("companion " + name).encode() for name in installer.COMPANIONS}
        pins = [hashlib.sha256(modules[name]).hexdigest() for name in installer.COMPANIONS]
        installer.verify_companion_digests(modules, *pins)
        for index in range(len(pins)):
            invalid = pins.copy()
            invalid[index] = None
            with self.assertRaises(ValueError):
                installer.verify_companion_digests(modules, *invalid)
        modules["publish_main.py"] = b"changed"
        with self.assertRaises(ValueError):
            installer.verify_companion_digests(modules, *pins)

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


class RuntimeGenerationTests(unittest.TestCase):
    def setUp(self):
        from tempfile import TemporaryDirectory

        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.old = {name: b"version = 'old'\n" for name in installer.REQUIRED_EXISTING}
        for name, body in self.old.items():
            installer.replace_file(self.root / name, body)
        self.new = {name: b"version = 'new'\n" for name in installer.NAMES}

    def test_interrupted_dispatcher_migration_keeps_legacy_active(self):
        from unittest.mock import patch

        write = installer.replace_file

        def interrupt(path, data):
            if path == self.root / "merge_preview.py" and data == installer.DISPATCH:
                raise KeyboardInterrupt
            write(path, data)

        with patch.object(installer, "replace_file", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                installer.activate_generation(self.root, self.new)
        pointer = installer.read_pointer(self.root)
        self.assertEqual(installer.read_generation(self.root, pointer["active"]), self.old)
        self.assertEqual((self.root / "merge_preview.py").read_bytes(), self.old["merge_preview.py"])
        self.assertEqual(installer.activate_generation(self.root, self.new), installer.generation_id(self.new))
        installed = installer.read_pointer(self.root)
        self.assertEqual(installer.read_generation(self.root, installed["active"]), self.new)
        self.assertEqual(installer.read_generation(self.root, installed["previous"]), self.old)
        installer.activate_generation(self.root, self.new)
        self.assertEqual(installer.read_pointer(self.root), installed)

    def test_corrupt_staged_generation_never_becomes_active(self):
        first = installer.activate_generation(self.root, self.new)
        second = {**self.new, "runner.py": b"version = 'next'\n"}
        staged = installer.stage_generation(self.root, second)
        installer.replace_file(self.root / "runtime-generations" / staged / "runner.py", b"corrupt")
        with self.assertRaisesRegex(ValueError, "generation digest mismatch"):
            installer.activate_generation(self.root, second)
        self.assertEqual(installer.read_pointer(self.root)["active"], first)

    def test_rollback_restores_legacy_and_rejects_stale_replay(self):
        active = installer.activate_generation(self.root, self.new)
        legacy = installer.rollback_generation(self.root, active)
        self.assertEqual(installer.read_generation(self.root, legacy), self.old)
        with self.assertRaisesRegex(ValueError, "exact active generation"):
            installer.rollback_generation(self.root, active)

    def test_companion_files_follow_generation_rollback(self):
        installer.replace_file(self.root / "publish_main.py", b"print('old publisher')\n")
        active = installer.activate_generation(self.root, self.new)
        previous = installer.read_pointer(self.root)["previous"]
        companions = {
            "merge_refresh.py": b"refresh = 'new'\n",
            "github_read_cache.py": b"cache = 'new'\n",
            "publish_main.py": b"print('new publisher')\n",
        }
        installer.save_companion_plan(self.root, active, companions, previous)
        installer.apply_companion_generation(self.root, active)
        self.assertEqual((self.root / "merge_refresh.py").read_bytes(), companions["merge_refresh.py"])
        self.assertEqual((self.root / "publish_main.py").read_bytes(), companions["publish_main.py"])
        self.assertFalse((self.root / "runtime-generations" / active / "merge_refresh.py").exists())
        self.assertEqual((self.root / "runner.py").read_bytes(), installer.DISPATCH)
        restored = installer.rollback_generation(self.root, active)
        self.assertEqual(restored, previous)
        self.assertFalse((self.root / "merge_refresh.py").exists())
        self.assertFalse((self.root / "github_read_cache.py").exists())
        self.assertEqual((self.root / "publish_main.py").read_bytes(), b"print('old publisher')\n")
        self.assertEqual((self.root / "runner.py").read_bytes(), installer.DISPATCH)
        installer.rollback_generation(self.root, previous)
        self.assertEqual((self.root / "merge_refresh.py").read_bytes(), companions["merge_refresh.py"])
        self.assertEqual((self.root / "publish_main.py").read_bytes(), companions["publish_main.py"])
