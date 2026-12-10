import unittest

try:
    from deploy.agent_service import executors
except ImportError:  # pragma: no cover - direct directory invocation
    import executors


DIGEST = "a" * 64


class ExecutorInstallTests(unittest.TestCase):
    def test_deepseek_launcher_pins_release_and_provider(self):
        source = executors.launcher_source("deepseek", DIGEST)
        self.assertIn(f'release = runtime / "{DIGEST}"', source)
        self.assertIn('TOKEN_FILE = "deepseek-token"', source)
        self.assertIn("PROVIDER_ENV_NAME = 'DEEPSEEK_API_KEY'", source)
        self.assertIn('"--vendor", "codex"', source)
        self.assertIn('"--home", "/Users/_basecodex/deepseek"', source)
        self.assertIn('"--codex-home", "/Users/_basecodex/deepseek/.codex"', source)
        self.assertIn('"--workspace-root", "/private/var/db/base-agent-workspaces"', source)
        self.assertIn('"--no-quota"', source)
        self.assertIn('"--check-command", "/usr/bin/python3", "-I", '
                      '"/usr/local/libexec/base-agent/' + DIGEST + '/check.py"', source)
        self.assertIn('user.pw_dir != "/Users/_basecodex"', source)
        self.assertNotIn("__", source)

    def test_codex_launcher_keeps_openai_quota_and_proxy(self):
        source = executors.launcher_source("codex", DIGEST)
        self.assertIn('"--provider-proxy", "http://127.0.0.1:7897"', source)
        self.assertIn('"--vendor", "codex"', source)
        self.assertIn('"--codex-home", "/Users/_basecodex/.codex"', source)
        self.assertNotIn("--no-quota", source)
        self.assertNotIn("DEEPSEEK_API_KEY", source)

    def test_grok_launcher_uses_grok_adapter(self):
        source = executors.launcher_source("grok", DIGEST)
        self.assertIn('"--vendor", "grok"', source)
        self.assertIn('"--grok-home", "/Users/_basecodex/.grok"', source)
        self.assertIn('"--binary", "/opt/homebrew/bin/grok"', source)
        self.assertIn('"--provider-proxy", "http://127.0.0.1:7897"', source)
        self.assertNotIn("--codex-home", source)

    def test_plists_are_distinct_and_keep_alive(self):
        codex = executors.plist_source("codex", DIGEST)
        deepseek = executors.plist_source("deepseek", DIGEST)
        grok = executors.plist_source("grok", DIGEST)
        self.assertEqual(codex["Label"], "com.layho.base-agent.executor.codex")
        self.assertEqual(deepseek["Label"], "com.layho.base-agent.executor.deepseek")
        self.assertEqual(grok["Label"], "com.layho.base-agent.executor.grok")
        self.assertTrue(codex["KeepAlive"] and deepseek["KeepAlive"] and grok["KeepAlive"])
        self.assertIn("launcher.deepseek.py", deepseek["ProgramArguments"][-1])
        self.assertIn("launcher.grok.py", grok["ProgramArguments"][-1])
        self.assertEqual(codex["ProgramArguments"][-1], "/private/var/db/base-agent-executor/launcher.py")

    def test_check_script_compiles_and_checks_python_json(self):
        compile(executors.CHECK_SOURCE, "check.py", "exec")
        self.assertIn("compile(", executors.CHECK_SOURCE)
        self.assertIn("json.loads", executors.CHECK_SOURCE)
        self.assertIn("safe.directory", executors.CHECK_SOURCE)

    def test_invalid_digest_and_instance_rejected(self):
        with self.assertRaises(ValueError):
            executors.launcher_source("codex", "not-a-digest")
        with self.assertRaises(ValueError):
            executors.launcher_source("missing", DIGEST)


if __name__ == "__main__":
    unittest.main()
