"""Gemini anahtarının kullanıcıya özel kaldığını, başka hesaplarca kullanılamadığını doğrular."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

_TEST_DATA_DIR = tempfile.mkdtemp(prefix="mufyard_aikey_test_")
os.environ.setdefault("DATA_DIR", _TEST_DATA_DIR)
os.environ.setdefault("FIREBASE_SERVICE_ACCOUNT_JSON", "")
os.environ.setdefault("FIREBASE_SERVICE_ACCOUNT_PATH", os.path.join(_TEST_DATA_DIR, "missing-firebase.json"))
os.environ.setdefault("FIREBASE_PRIVATE_KEY", "")

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.lib import local_settings  # noqa: E402
from app.lib.auth import get_current_user  # noqa: E402
from app.lib.rate_limiter import limiter  # noqa: E402
from app.main import app  # noqa: E402
from app.services.ai_service import _get_user_ai_settings  # noqa: E402

ALICE_KEY = "AIzaALICE-0123456789-alic"
BOB_KEY = "AIzaBOB99-0123456789-bobb"


class UserKeyTests(unittest.TestCase):
    def setUp(self):
        self.file = os.path.join(tempfile.mkdtemp(prefix="mufyard_aikey_"), "ai_settings.json")
        snapshot = MagicMock(exists=False)
        fake_db = MagicMock()
        fake_db.collection.return_value.document.return_value.get.return_value = snapshot
        for p in (patch.object(local_settings, "SETTINGS_FILE", self.file),
                  patch("app.services.ai_service.db", fake_db),
                  patch("app.routers.ai._db", fake_db)):
            p.start()
            self.addCleanup(p.stop)
        limiter.enabled = False
        self.client = TestClient(app, raise_server_exceptions=False)

    def tearDown(self):
        app.dependency_overrides.clear()
        limiter.enabled = True

    def _as(self, uid):
        app.dependency_overrides[get_current_user] = lambda: {
            "uid": uid, "email": f"{uid}@example.com", "email_verified": True, "role": "user"}

    def _set(self, uid, key):
        self._as(uid)
        resp = self.client.post("/api/ai/set-key", json={"gemini_api_key": key, "gemini_model": "gemini-2.0-flash"})
        self.assertEqual(resp.status_code, 200, resp.text)

    def _key(self, uid):
        return asyncio.run(_get_user_ai_settings(uid))[0]

    def test_key_is_not_shared_with_other_users(self):
        self._set("alice", ALICE_KEY)
        self.assertEqual(self._key("alice"), ALICE_KEY)
        self.assertEqual(self._key("bob"), "")
        self._as("bob")
        settings = self.client.get("/api/ai/my-settings").json()
        self.assertFalse(settings["has_key"])
        self.assertEqual(settings["masked_key"], "")
        resp = self.client.post("/api/ai/transcribe", files={"file": ("a.webm", b"ses", "audio/webm")})
        self.assertEqual(resp.status_code, 400)

    def test_saving_does_not_overwrite_others(self):
        self._set("alice", ALICE_KEY)
        self._set("bob", BOB_KEY)
        self.assertEqual(self._key("alice"), ALICE_KEY)
        self.assertEqual(self._key("bob"), BOB_KEY)

    def test_transcribe_uses_callers_key(self):
        self._set("alice", ALICE_KEY)
        self._set("bob", BOB_KEY)
        model = MagicMock()
        model.generate_content_async = AsyncMock(return_value=MagicMock(text="merhaba"))
        self._as("alice")
        with patch("google.generativeai.GenerativeModel", return_value=model), \
             patch("google.generativeai.configure") as configure:
            resp = self.client.post("/api/ai/transcribe", files={"file": ("a.webm", b"ses", "audio/webm")})
        self.assertEqual(resp.status_code, 200, resp.text)
        configure.assert_called_once_with(api_key=ALICE_KEY)

    def test_legacy_shared_key_is_ignored_and_removed(self):
        with open(self.file, "w", encoding="utf-8") as f:
            json.dump({"gemini_api_key": "ESKI-ORTAK", "gemini_model": "x"}, f)
        self.assertEqual(self._key("alice"), "")
        self._set("alice", ALICE_KEY)
        self.assertNotIn("ESKI-ORTAK", Path(self.file).read_text(encoding="utf-8"))

    def test_corrupt_file_is_not_overwritten(self):
        Path(self.file).write_text("{bozuk", encoding="utf-8")
        self.assertFalse(local_settings.save_local_ai_settings("alice", {"gemini_api_key": ALICE_KEY}))
        self.assertEqual(Path(self.file).read_text(encoding="utf-8"), "{bozuk")


if __name__ == "__main__":
    unittest.main()
