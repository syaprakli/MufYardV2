"""Lisans Merkezi özetinin sayımları: süresi dolan premium sayılmaz, anahtar durumları doğru."""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_TEST_DATA_DIR = tempfile.mkdtemp(prefix="mufyard_center_svc_")
os.environ.setdefault("DATA_DIR", _TEST_DATA_DIR)
os.environ.setdefault("FIREBASE_SERVICE_ACCOUNT_JSON", "")
os.environ.setdefault("FIREBASE_SERVICE_ACCOUNT_PATH", os.path.join(_TEST_DATA_DIR, "missing-firebase.json"))
os.environ.setdefault("FIREBASE_PRIVATE_KEY", "")

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.lib.timeutil import utcnow  # noqa: E402
from app.services import profile_service  # noqa: E402
from app.services.profile_service import ProfileService  # noqa: E402


def _doc(doc_id, data):
    return SimpleNamespace(id=doc_id, to_dict=lambda: data)


class FakeDb:
    def __init__(self, collections):
        self.collections = collections

    def collection(self, name):
        docs = self.collections.get(name, [])
        return SimpleNamespace(stream=lambda: iter(docs))


class SummaryTests(unittest.TestCase):
    def test_counts(self):
        now = utcnow()
        fake = FakeDb({
            "profiles": [
                _doc("u1", {"has_premium_ai": True, "premium_until": None}),  # sınırsız
                _doc("u2", {"has_premium_ai": True, "premium_until": (now + timedelta(days=30)).isoformat()}),
                _doc("u3", {"has_premium_ai": True, "premium_until": (now - timedelta(days=1)).isoformat()}),  # dolmuş
                _doc("u4", {"has_premium_ai": False}),
            ],
            "license_keys": [
                _doc("MUFYARD-AAAA-BBBB-CCCC", {"is_used": True, "used_by_email": "a@b.c", "created_at": "2026-01-02T00:00:00"}),
                _doc("MUFYARD-DDDD-EEEE-FFFF", {"is_used": False, "duration_months": 12, "created_at": "2026-02-01T00:00:00"}),
            ],
        })
        with patch.object(profile_service, "db", fake):
            s = asyncio.run(ProfileService.license_center_summary())
        self.assertEqual(s["users"], 4)
        self.assertEqual(s["premium_active"], 2)
        self.assertEqual(s["keys"], {"total": 2, "used": 1, "unused": 1})
        self.assertEqual(s["recent_keys"][0]["key"], "MUFYARD-DDDD-EEEE-FFFF")  # en yeni önce
        self.assertEqual(s["recent_keys"][0]["duration_label"], "12 Ay")


if __name__ == "__main__":
    unittest.main()
