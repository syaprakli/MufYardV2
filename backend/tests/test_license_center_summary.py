"""Lisans Merkezi özet ucu: yalnızca doğru gizli anahtarla açılır, salt okunurdur."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

_TEST_DATA_DIR = tempfile.mkdtemp(prefix="mufyard_center_test_")
os.environ.setdefault("DATA_DIR", _TEST_DATA_DIR)
os.environ.setdefault("FIREBASE_SERVICE_ACCOUNT_JSON", "")
os.environ.setdefault("FIREBASE_SERVICE_ACCOUNT_PATH", os.path.join(_TEST_DATA_DIR, "missing-firebase.json"))
os.environ.setdefault("FIREBASE_PRIVATE_KEY", "")

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.services.profile_service import ProfileService  # noqa: E402

URL = "/api/licenses/center-summary"
SUMMARY = {"users": 3, "premium_active": 1, "keys": {"total": 2, "used": 1, "unused": 1}, "recent_keys": []}


class LicenseCenterSummaryTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_hidden_when_secret_not_configured(self):
        with patch.dict(os.environ, {"LICENSE_CENTER_SECRET": ""}):
            self.assertEqual(self.client.get(URL, headers={"X-Center-Secret": "anything"}).status_code, 404)

    def test_wrong_or_missing_secret_is_404(self):
        with patch.dict(os.environ, {"LICENSE_CENTER_SECRET": "s3cret-value"}):
            self.assertEqual(self.client.get(URL).status_code, 404)
            self.assertEqual(self.client.get(URL, headers={"X-Center-Secret": "wrong"}).status_code, 404)

    def test_right_secret_returns_summary(self):
        with patch.dict(os.environ, {"LICENSE_CENTER_SECRET": "s3cret-value"}), \
                patch.object(ProfileService, "license_center_summary", AsyncMock(return_value=SUMMARY)):
            res = self.client.get(URL, headers={"X-Center-Secret": "s3cret-value"})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["users"], 3)
            self.assertEqual(res.json()["keys"]["unused"], 1)


if __name__ == "__main__":
    unittest.main()
