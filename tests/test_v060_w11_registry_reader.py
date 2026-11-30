import json
import os
import tempfile
import unittest
from pathlib import Path

from app.control_events.auth_state import empty_state, load_state, save_state
from app.control_events.errors import ControlError
from app.control_events.trusted_read import _registry, TrustedReadError
from app.control_diagnostics.safe_io import open_root


class RegistryReaderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "auth-state.json"
        self.state = empty_state()
        self.state["principals"]["w05"] = {"principal_id": "w05"}

    def test_valid_and_missing(self):
        self.assertEqual(_registry(self.root), {})
        save_state(self.path, self.state)
        self.assertEqual(_registry(self.root), load_state(self.path)["principals"])

    def test_reader_rejects_group_writable_registry(self):
        save_state(self.path, self.state)
        self.path.chmod(0o660)
        with self.assertRaises(TrustedReadError):
            _registry(self.root)

    def test_reader_rejects_malformed_state(self):
        for patch in ({"policy": {"revision": True}}, {"revoked_signers": None}, {"nonces": []}):
            with self.subTest(patch=patch):
                save_state(self.path, {**self.state, **patch})
                with self.assertRaises(TrustedReadError):
                    _registry(self.root)

    def test_reader_uses_same_size_limit(self):
        save_state(self.path, {**self.state, "padding": "x" * 1_100_000})
        self.assertEqual(_registry(self.root), load_state(self.path)["principals"])

    def test_reader_rejects_dangling_symlink(self):
        self.path.symlink_to(self.root / "missing")
        with self.assertRaises(TrustedReadError):
            _registry(self.root)

    def test_held_directory_reader(self):
        from app.control_events.auth_state import load_state_at

        actual = self.root / "actual"
        actual.mkdir()
        save_state(actual / self.path.name, self.state)
        fd = open_root(actual)
        try:
            actual.rename(self.root / "original")
            actual.mkdir()
            save_state(actual / self.path.name, empty_state())
            self.assertEqual(load_state_at(fd, self.path.name), self.state)
            self.assertEqual(load_state(actual / self.path.name), empty_state())
            for name in ("../auth-state.json", str(self.path), ".."):
                with self.subTest(name=name), self.assertRaises(ControlError):
                    load_state_at(fd, name)
        finally:
            os.close(fd)
