"""HAETAE_LANG / HAETAE_RESULTS_DIR (brain/haetae_env.py) and the brain's prompt selection."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import haetae_env as E  # noqa: E402


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = Path(self.tmp.name) / ".env"
        self.clean = mock.patch.dict(os.environ, {}, clear=False)
        self.clean.start()
        for k in ("HAETAE_LANG", "HAETAE_RESULTS_DIR"):
            os.environ.pop(k, None)

    def tearDown(self):
        self.clean.stop()
        self.tmp.cleanup()

    def test_default_ko_and_results_dir(self):
        self.assertEqual(E.lang(self.env), "ko")
        self.assertEqual(E.stt_language(self.env), "ko")
        self.assertEqual(E.results_dir(self.env), Path.home() / "Desktop" / "Haetae Results")

    def test_dotenv_only_reads_requested_key(self):
        self.env.write_text("ELEVENLABS_API_KEY=secret\nexport HAETAE_LANG='en'  # comment\nHAETAE_RESULTS_DIR=~/R\n")
        self.assertEqual(E.lang(self.env), "en")
        self.assertEqual(E.results_dir(self.env), Path.home() / "R")
        self.assertNotIn("ELEVENLABS_API_KEY", os.environ)

    def test_environment_wins_and_unknown_lang_falls_back(self):
        self.env.write_text("HAETAE_LANG=en\n")
        os.environ["HAETAE_LANG"] = "fr"
        self.assertEqual(E.lang(self.env), "ko")
        os.environ["HAETAE_LANG"] = "EN"
        self.assertEqual(E.lang(self.env), "en")


class BrainPrompt(unittest.TestCase):
    def test_en_excludes_korean_prompt_and_appends_english(self):
        import brain as B
        self.assertTrue((B.WORKSPACE / "CLAUDE.en.md").is_file())
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HAETAE_LANG": "en"}):
            saved = B.BRAIN_SETTINGS
            B.BRAIN_SETTINGS = Path(d) / "s.json"
            try:
                st = json.loads(B.write_brain_settings().read_text())
            finally:
                B.BRAIN_SETTINGS = saved
            self.assertEqual(st["claudeMdExcludes"], [str(B.WORKSPACE / "CLAUDE.md")])
            self.assertTrue(B.startup_context().startswith("# Haetae-JARVIS"))

    def test_ko_keeps_workspace_prompt(self):
        import brain as B
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HAETAE_LANG": "ko"}):
            saved = B.BRAIN_SETTINGS
            B.BRAIN_SETTINGS = Path(d) / "s.json"
            try:
                st = json.loads(B.write_brain_settings().read_text())
            finally:
                B.BRAIN_SETTINGS = saved
            self.assertNotIn("claudeMdExcludes", st)
            self.assertTrue(B.startup_context().startswith("# 자비스 세션 컨텍스트"))


if __name__ == "__main__":
    unittest.main()
