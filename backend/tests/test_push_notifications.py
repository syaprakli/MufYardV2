"""Telefon bildirimi: cihaz kaydı, kişisel bildirim ve Lisans Merkezi duyurusu."""
import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_TEST_DATA_DIR = tempfile.mkdtemp(prefix="mufyard_push_test_")
os.environ.setdefault("DATA_DIR", _TEST_DATA_DIR)
os.environ.setdefault("FIREBASE_SERVICE_ACCOUNT_JSON", "")
os.environ.setdefault("FIREBASE_SERVICE_ACCOUNT_PATH", os.path.join(_TEST_DATA_DIR, "missing-firebase.json"))
os.environ.setdefault("FIREBASE_PRIVATE_KEY", "")

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from firebase_admin import messaging  # noqa: E402

from app.lib.auth import get_current_user  # noqa: E402
from app.main import app  # noqa: E402
from app.services import notification_service, push_service  # noqa: E402
from app.services.push_service import PushService  # noqa: E402


class FakeDb:
    """Bellekte çalışan küçük Firestore taklidi (kullanılan işlemler kadar)."""

    def __init__(self):
        self.data = {}

    def collection(self, name):
        rows = self.data.setdefault(name, {})
        return Query(rows, list(rows))

    def batch(self):
        ops = []
        return SimpleNamespace(
            set=lambda ref, v: ops.append(lambda: ref.set(v)),
            delete=lambda ref: ops.append(ref.delete),
            commit=lambda: [op() for op in ops],
        )


class Query:
    def __init__(self, rows, ids):
        self.rows, self.ids = rows, ids

    def document(self, doc_id):
        rows = self.rows
        return SimpleNamespace(
            id=doc_id,
            set=lambda v: rows.__setitem__(doc_id, dict(v)),
            delete=lambda: rows.pop(doc_id, None),
            get=lambda: self._doc(doc_id),
        )

    def _doc(self, doc_id):
        value = self.rows.get(doc_id)
        return SimpleNamespace(id=doc_id, exists=value is not None, to_dict=lambda: dict(value) if value else None,
                               reference=self.document(doc_id))

    def where(self, field, _op, value):
        return Query(self.rows, [i for i in self.ids if self.rows[i].get(field) == value])

    def limit(self, n):
        return Query(self.rows, self.ids[:n])

    def stream(self):
        return [self._doc(i) for i in self.ids]


TOKEN_A, TOKEN_B, TOKEN_OLD = "a" * 40, "b" * 40, "c" * 40
HEADERS = {"X-Center-Secret": "s3cret-value"}


class PushTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeDb()
        self.sent = []
        self.user = {"uid": "ayse", "role": "user"}

        def fake_send(message):
            self.sent.append(message)
            rs = [SimpleNamespace(success=t != TOKEN_OLD, exception=None if t != TOKEN_OLD else messaging.UnregisteredError("gone"))
                  for t in message.tokens]
            return SimpleNamespace(responses=rs, success_count=sum(r.success for r in rs))

        app.dependency_overrides[get_current_user] = lambda: self.user
        self.addCleanup(app.dependency_overrides.clear)
        for p in (
            patch.object(push_service, "db", self.db), patch.object(notification_service, "db", self.db),
            patch.object(push_service, "is_mock", False),
            patch.object(messaging, "send_each_for_multicast", fake_send),
            patch.dict(os.environ, {"LICENSE_CENTER_SECRET": "s3cret-value"}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.client = TestClient(app)
        self.db.data["profiles"] = {"ayse": {}, "ali": {"notifications_enabled": False}}

    def _register(self, uid, token):
        self.user = {"uid": uid, "role": "user"}
        self.assertEqual(self.client.post("/api/notifications/devices", json={"token": token}).status_code, 200)

    def _announce(self, **kw):
        body = {"id": "abc123", "title": "Bakım", "body": "Bu gece", "until": int(time.time() * 1000) + 60000, **kw}
        return self.client.post("/api/licenses/center-announce", json=body, headers=HEADERS)

    def test_phone_moves_to_the_new_account_and_only_owner_can_remove_it(self):
        self._register("ayse", TOKEN_A)
        self._register("ali", TOKEN_A)
        self.assertEqual([d["user_id"] for d in self.db.data["push_devices"].values()], ["ali"])
        self.user = {"uid": "ayse", "role": "user"}
        r = self.client.post("/api/notifications/devices/unregister", json={"token": TOKEN_A})
        self.assertFalse(r.json()["removed"])
        self.user = {"uid": "ali", "role": "user"}
        r = self.client.post("/api/notifications/devices/unregister", json={"token": TOKEN_A})
        self.assertTrue(r.json()["removed"])
        self.assertEqual(self.db.data["push_devices"], {})

    def test_personal_notification_reaches_only_that_user_and_cleans_dead_phones(self):
        self._register("ayse", TOKEN_A)
        self._register("ayse", TOKEN_OLD)
        self._register("ali", TOKEN_B)
        n = {"user_id": "ayse", "title": "Yeni Görev Daveti", "message": "x", "type": "task_invite"}
        self.assertEqual(asyncio.run(PushService.notify_user(n)), 1)
        self.assertEqual(set(self.sent[0].tokens), {TOKEN_A, TOKEN_OLD})
        self.assertEqual(self.sent[0].data["link"], "/tasks")
        self.assertEqual(self.sent[0].android.notification.visibility, "private")
        self.assertEqual({d["token"] for d in self.db.data["push_devices"].values()}, {TOKEN_A, TOKEN_B})
        # Bildirimi kapatan kişiye gitmez
        self.assertEqual(asyncio.run(PushService.notify_user({**n, "user_id": "ali"})), 0)
        self.assertEqual(len(self.sent), 1)

    def test_announcement_needs_the_secret(self):
        for headers in ({}, {"X-Center-Secret": "yanlis"}):
            r = self.client.post("/api/licenses/center-announce", json={"id": "abc123", "title": "a", "body": "b"}, headers=headers)
            self.assertEqual(r.status_code, 404)
        self.assertEqual(self.db.data.get("notifications", {}), {})

    def test_announcement_reaches_everyone_once_and_can_be_withdrawn(self):
        self._register("ayse", TOKEN_A)
        self._register("ali", TOKEN_B)
        r = self._announce()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["users"], r.json()["sent"], r.json()["push"]), (2, 1, "gönderildi"))
        self.assertEqual(self.sent[0].tokens, [TOKEN_A])
        self._announce(push=False)
        self.assertEqual(len(self.db.data["notifications"]), 2)
        self.assertEqual(len(self.sent), 1)
        self.user = {"uid": "ayse", "role": "user"}
        self.assertEqual([n["title"] for n in self.client.get("/api/notifications/").json()], ["Bakım"])
        r = self.client.post("/api/licenses/center-announce", json={"action": "withdraw", "id": "abc123"}, headers=HEADERS)
        self.assertEqual(r.json()["removed"], 2)
        self.assertEqual(self.db.data["notifications"], {})

    def test_expired_announcement_is_hidden_and_empty_one_refused(self):
        self._announce(until=int(time.time() * 1000) - 1)
        self.assertEqual(self.client.get("/api/notifications/").json(), [])
        self.assertEqual(self._announce(title="  ").status_code, 400)

    def test_trial_goes_to_one_person_and_is_not_listed(self):
        self.db.data["profiles"]["ayse"]["email"] = "Ayse@ornek.com"
        self._register("ayse", TOKEN_A)
        self._register("ali", TOKEN_B)
        r = self._announce(action="test", email="ayse@ornek.com ").json()
        self.assertEqual((r["found"], r["devices"], r["sent"]), (True, 1, 1))
        self.assertEqual(self.sent[0].tokens, [TOKEN_A])
        self.assertEqual(self.db.data.get("notifications", {}), {})
        for email in ("yok@ornek.com", ""):
            self.assertFalse(self._announce(action="test", email=email).json()["found"])
        self.assertEqual(len(self.sent), 1)

    def test_push_failure_still_publishes(self):
        self._register("ayse", TOKEN_A)
        with patch.object(messaging, "send_each_for_multicast", side_effect=RuntimeError("fcm")):
            r = self._announce()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["push"].startswith("hata"))
        self.assertEqual(len(self.db.data["notifications"]), 2)


if __name__ == "__main__":
    unittest.main()
