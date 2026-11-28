"""W01 persistent authorization registry path safety."""
import os
import tempfile
import unittest
from pathlib import Path

from app.control_events.auth_state import empty_state, load_state, save_state
from app.control_events.errors import ControlError


class AuthRegistryPathTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "auth-state.json"
        self.state = empty_state()
        self.state["revoked_signers"] = ["revoked"]

    def assert_corrupt(self, path):
        with self.assertRaises(ControlError) as error:
            load_state(path)
        self.assertEqual(error.exception.code, "AUTH_STATE_CORRUPT")

    def test_missing_and_roundtrip(self):
        self.assertEqual(load_state(self.path), empty_state())
        save_state(self.path, self.state)
        self.assertEqual(load_state(self.path), self.state)

    def test_symlink_to_valid_registry(self):
        external = self.root / "external.json"
        save_state(external, self.state)
        self.path.symlink_to(external)
        self.assert_corrupt(self.path)

    def test_dangling_symlink(self):
        self.path.symlink_to(self.root / "missing.json")
        self.assert_corrupt(self.path)

    def test_hardlink(self):
        external = self.root / "external.json"
        save_state(external, self.state)
        os.link(external, self.path)
        self.assert_corrupt(self.path)

    def test_group_writable_registry(self):
        save_state(self.path, self.state)
        self.path.chmod(0o660)
        self.assert_corrupt(self.path)

    def test_malformed_json(self):
        self.path.write_text("{broken", encoding="utf-8")
        self.assert_corrupt(self.path)

    def test_parent_symlink(self):
        parent = self.root / "actual"
        parent.mkdir()
        save_state(parent / self.path.name, self.state)
        alias = self.root / "alias"
        alias.symlink_to(parent, target_is_directory=True)
        self.assert_corrupt(alias / self.path.name)

    def test_fifo(self):
        os.mkfifo(self.path)
        self.assert_corrupt(self.path)

    def test_oversized(self):
        import json

        document = {**self.state, "padding": "x" * (4 * 1024 * 1024)}
        self.path.write_text(json.dumps(document), encoding="utf-8")
        self.assert_corrupt(self.path)
