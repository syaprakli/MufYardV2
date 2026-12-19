"""Lisansların Lisans Merkezi'ne taşınması: uçlar gizli sözcükle korunur, ayar yokken eski davranış sürer."""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

_TEST_DATA_DIR = tempfile.mkdtemp(prefix="mufyard_center_move_")
os.environ.setdefault("DATA_DIR", _TEST_DATA_DIR)
os.environ.setdefault("FIREBASE_SERVICE_ACCOUNT_JSON", "")
os.environ.setdefault("FIREBASE_SERVICE_ACCOUNT_PATH", os.path.join(_TEST_DATA_DIR, "missing-firebase.json"))
os.environ.setdefault("FIREBASE_PRIVATE_KEY", "")

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.lib.auth import get_current_user, require_founder_admin  # noqa: E402
from app.main import app  # noqa: E402
from app.schemas.profile import ProfileUpdate  # noqa: E402
from app.services import license_center  # noqa: E402
from app.services.profile_service import ProfileService  # noqa: E402

SECRET = {"X-Center-Secret": "s3cret-value"}
URL = "https://center.test/api/account/activate"


class FakeDoc:
    def __init__(self, store, doc_id):
        self.store, self.id = store, doc_id

    @property
    def exists(self):
        return self.id in self.store

    def get(self):
        return self

    def to_dict(self):
        return dict(self.store[self.id]) if self.exists else None

    def update(self, data):
        self.store[self.id].update(data)

    def set(self, data, merge=False):
        self.store[self.id] = {**(self.store.get(self.id) or {}), **data} if merge else dict(data)


class FakeQuery:
    def __init__(self, store, field, op, value):
        self.store, self.hit = store, (lambda d: d.get(field) in value) if op == "in" else (lambda d: d.get(field) == value)

    def limit(self, _n):
        return self

    def stream(self):
        return iter([FakeDoc(self.store, k) for k, d in self.store.items() if self.hit(d)])


class FakeDb:
    def __init__(self, **collections):
        self.data = collections

    def collection(self, name):
        store = self.data.setdefault(name, {})

        class Col:
            def stream(self):
                return iter([FakeDoc(store, k) for k in store])

            def where(self, field, op, value):
                return FakeQuery(store, field, op, value)

            def document(self, doc_id):
                return FakeDoc(store, doc_id)

            def add(self, value):
                store[str(len(store))] = value
        return Col()


def ms(dt):
    return int(dt.timestamp() * 1000)


class MoveTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.db = FakeDb(
            profiles={
                "u1": {"full_name": "Ayşe", "email": "a@b.c", "has_premium_ai": False},
                "u2": {"full_name": "Can", "email": "c@d.e", "has_premium_ai": True, "premium_until": (self.now - timedelta(days=2)).replace(tzinfo=None).isoformat()},
            },
            license_keys={"MUFYARD-AAAA-BBBB-CCCC": {"is_used": True, "used_by": "u2", "duration_months": 12, "created_at": "2026-01-02T00:00:00"}},
        )
        self.calls = []
        self.reply = (200, {"until": ms(self.now + timedelta(days=30)), "label": "1 Ay"})

        def handler(request):
            self.calls.append(request)
            if self.reply is None:
                raise httpx.ConnectError("down")
            return httpx.Response(self.reply[0], json=self.reply[1])

        real = httpx.AsyncClient
        for p in (
            patch.dict(os.environ, {"LICENSE_CENTER_SECRET": "s3cret-value", "LICENSE_CENTER_URL": ""}),
            patch.object(license_center, "db", self.db),
            patch.object(license_center.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)),
        ):
            p.start()
            self.addCleanup(p.stop)
        user = {"uid": "u1", "email": "a@b.c", "role": "admin"}
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[require_founder_admin] = lambda: user
        self.addCleanup(app.dependency_overrides.clear)
        self.client = TestClient(app)

    def activate(self):
        return self.client.post("/api/licenses/activate", json={"key": "MUFYARD-XXXX-YYYY-ZZZZ"})

    def test_endpoints_need_the_secret(self):
        for method, path, body in (("GET", "center-users", None), ("GET", "center-keys", None), ("POST", "center-premium", {"uid": "u1", "active": True})):
            for headers in ({}, {"X-Center-Secret": "wrong"}):
                self.assertEqual(self.client.request(method, f"/api/licenses/{path}", json=body, headers=headers).status_code, 404, path)
        self.assertFalse(self.db.data["profiles"]["u1"]["has_premium_ai"])

    def test_lists(self):
        res = self.client.get("/api/licenses/center-users", headers=SECRET).json()
        self.assertFalse(res["center"])
        u2 = next(u for u in res["users"] if u["uid"] == "u2")
        self.assertTrue(u2["premium"])
        self.assertLess(u2["until"], ms(self.now))
        key = self.client.get("/api/licenses/center-keys", headers=SECRET).json()["keys"][0]
        self.assertEqual((key["key"], key["months"], key["used"], key["uid"]), ("MUFYARD-AAAA-BBBB-CCCC", 12, True, "u2"))

    def test_grant_and_remove(self):
        until = ms(self.now + timedelta(days=365))
        post = lambda body: self.client.post("/api/licenses/center-premium", json=body, headers=SECRET).status_code
        self.assertEqual(post({"uid": "u1", "active": True, "until": until, "label": "365 Gün"}), 200)
        u1 = self.db.data["profiles"]["u1"]
        self.assertTrue(u1["has_premium_ai"])
        self.assertEqual(license_center.until_ms(u1["premium_until"]), until)
        self.assertEqual(post({"uid": "u1", "active": False}), 200)
        self.assertFalse(u1["has_premium_ai"])
        self.assertIsNone(u1["premium_until"])
        self.assertEqual(post({"uid": "nobody", "active": True}), 400)
        self.assertNotIn("nobody", self.db.data["profiles"])

    def test_without_the_setting_nothing_changes(self):
        with patch.object(ProfileService, "activate_premium", AsyncMock(return_value=True)) as old:
            self.assertEqual(self.activate().status_code, 200)
            old.assert_awaited_once()
        self.assertEqual(self.calls, [])
        self.assertTrue(license_center.has_premium(self.db.data["profiles"]["u2"]))  # süresi geçse de eskisi gibi açık

    def test_activation_through_the_center(self):
        with patch.dict(os.environ, {"LICENSE_CENTER_URL": URL}):
            self.assertFalse(license_center.has_premium(self.db.data["profiles"]["u2"]))  # süresi geçti
            self.assertTrue(license_center.has_premium({"has_premium_ai": True, "premium_until": None}))
            res = self.activate()
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(self.calls[0].headers["X-Center-Secret"], "s3cret-value")
            u1 = self.db.data["profiles"]["u1"]
            self.assertTrue(u1["has_premium_ai"])
            self.assertEqual(license_center.until_ms(u1["premium_until"]), self.reply[1]["until"])
            self.assertEqual(self.client.post("/api/licenses/generate", json={}).status_code, 409)

    def test_founder_panel_does_not_keep_a_stale_end_date(self):
        users = self.db.data["profiles"]
        valid = (self.now + timedelta(days=20)).isoformat()
        users["u3"] = {"email": "x@y.z", "has_premium_ai": True, "premium_until": valid}
        with patch("app.services.profile_service.db", self.db), patch.dict(os.environ, {"LICENSE_CENTER_URL": URL}):
            for uid in ("u2", "u3"):
                asyncio.run(ProfileService.update_profile(uid, ProfileUpdate(has_premium_ai=True), allow_privileged=True))
            self.assertIsNone(users["u2"]["premium_until"])
            self.assertTrue(license_center.has_premium(users["u2"]))
            self.assertEqual(users["u3"]["premium_until"], valid)  # süren üyelik uzamaz

    def test_founder_is_never_limited(self):
        users = self.db.data["profiles"]
        users["u2"]["role"] = "admin"
        with patch("app.services.profile_service.db", self.db), patch.object(ProfileService, "_get_founder_emails", return_value={"c@d.e"}):
            asyncio.run(ProfileService.get_profile("u2", email="c@d.e", email_verified=True))
        self.assertIsNone(users["u2"]["premium_until"])

    def test_no_second_profile_for_the_same_person(self):
        users = self.db.data["profiles"]
        users["u4"] = {"full_name": "Ece Su", "email": "Ece.SU@x.gov.tr", "verified": True}
        self.db.data["inspectors"] = {"i1": {"name": "Ece Su", "email": "Ece.SU@x.gov.tr"}}
        before = set(users)
        get = lambda *a, **kw: asyncio.run(ProfileService.get_profile(*a, **kw))
        with patch("app.services.profile_service.db", self.db):
            self.assertEqual(get("Ece.SU@x.gov.tr", create=True)["uid"], "u4")  # e-posta ile sorgu gerçek kaydı bulur
            self.assertEqual(get("yok@x.gov.tr", create=True)["email"], "yok@x.gov.tr")
            self.assertTrue(get("silinmis-uid"))  # başkası sorunca kayıt açılmaz
            self.assertEqual(set(users), before)
            get("u5", email="ece@mail.com", full_name="Ece Su", create=True)  # başka mail ile kendi girişi
            self.assertEqual(users["u5"]["email"], "ece@mail.com")
            get("u6", email="yeni@mail.com", create=True)
            self.assertEqual(users["u6"]["email"], "yeni@mail.com")

    def test_unreadable_profile_is_not_overwritten(self):
        users = self.db.data["profiles"]
        users["u2"]["theme"] = "kendi"
        with patch("app.services.profile_service.db", self.db), patch.object(FakeDoc, "get", side_effect=RuntimeError("kota")):
            asyncio.run(ProfileService.get_profile("u2", email="c@d.e", create=True))
        self.assertEqual(users["u2"]["theme"], "kendi")

    def test_user_list_tells_which_record_can_sign_in(self):
        with patch.object(license_center, "_login_accounts", return_value={"u1": {"email": "giris@b.c", "last_seen": 5}}):
            res = {u["uid"]: u for u in self.client.get("/api/licenses/center-users", headers=SECRET).json()["users"]}
        self.assertEqual((res["u1"]["login"], res["u1"]["login_email"], res["u1"]["last_seen"]), (True, "giris@b.c", 5))
        self.assertFalse(res["u2"]["login"])

    def test_licence_page_points_to_the_center(self):
        self.assertIsNone(self.client.get("/api/licenses/mode").json()["center_panel"])
        with patch.dict(os.environ, {"LICENSE_CENTER_URL": URL}):
            self.assertEqual(self.client.get("/api/licenses/mode").json()["center_panel"], "https://center.test/admin")
            self.assertEqual(self.client.delete("/api/licenses/MUFYARD-AAAA-BBBB-CCCC").status_code, 409)
            self.assertEqual(self.client.post("/api/licenses/bulk-delete", json={"keys": ["X"]}).status_code, 409)

    def test_center_errors_do_not_grant(self):
        with patch.dict(os.environ, {"LICENSE_CENTER_URL": URL}):
            for reply, status in (((400, {"error": "Bu anahtar kullanılmış."}), 400), ((404, {}), 503), (None, 503)):
                self.reply = reply
                res = self.activate()
                self.assertEqual(res.status_code, status)
            self.assertFalse(self.db.data["profiles"]["u1"]["has_premium_ai"])


if __name__ == "__main__":
    unittest.main()
