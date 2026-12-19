"""Lisans Merkezi bağlantısı: anahtarlar orada tutulur, "bu kullanıcı premium mu" bilgisi profilde kalır.

LICENSE_CENTER_URL (ör. https://.../api/account/activate) tanımlı DEĞİLSE her şey eskisi gibi çalışır:
anahtarlar Firestore'daki license_keys'te aranır, bitiş tarihi de eskisi gibi yalnızca bilgi amaçlıdır.
Tanımlanınca anahtarı Lisans Merkezi doğrular ve süresi geçen premium kapanır.
"""
import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from app.lib.firebase_admin import db
from app.lib.timeutil import utcnow

logger = logging.getLogger(__name__)


class LicenseCenterError(Exception):
    """Kullanıcıya gösterilebilir hata."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def center_url() -> str:
    return os.getenv("LICENSE_CENTER_URL", "").strip()


def until_ms(value: Any) -> Optional[int]:
    """premium_until (ISO yazı ya da Firestore tarihi; dilimsizse UTC) -> milisaniye. Okunamazsa None."""
    if not value:
        return None
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def is_expired(profile: Dict[str, Any]) -> bool:
    until = until_ms(profile.get("premium_until"))
    return until is not None and until < datetime.now(timezone.utc).timestamp() * 1000


def has_premium(profile: Dict[str, Any]) -> bool:
    """Premium açık mı? Bitiş tarihi yalnızca Lisans Merkezi'ne geçildiyse uygulanır."""
    return bool(profile.get("has_premium_ai")) and not (center_url() and is_expired(profile))


def _iso(ms: Optional[int]) -> Optional[str]:
    return None if ms is None else datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


def _login_accounts() -> Optional[Dict[str, Dict[str, Any]]]:
    """Firebase giriş hesapları: uid -> {email, last_seen}. Alınamazsa None (liste yine gösterilir)."""
    try:
        from firebase_admin import auth as firebase_auth
        accounts = {}
        for u in firebase_auth.list_users().iterate_all():
            meta = u.user_metadata
            seen = max(meta.last_sign_in_timestamp or 0, getattr(meta, "last_refresh_timestamp", None) or 0)
            accounts[u.uid] = {"email": u.email or "", "last_seen": seen or None}
        return accounts
    except Exception as e:
        logger.warning(f"Giriş hesapları alınamadı: {e}")
        return None


async def list_users() -> List[Dict[str, Any]]:
    docs, logins = await asyncio.gather(
        asyncio.to_thread(lambda: list(db.collection("profiles").stream())),
        asyncio.to_thread(_login_accounts),
    )
    users = []
    for doc in docs:
        d = doc.to_dict() or {}
        login = (logins or {}).get(doc.id)
        users.append({
            "uid": doc.id,
            "name": d.get("full_name") or "",
            "email": d.get("email") or "",
            "premium": bool(d.get("has_premium_ai")),
            "until": until_ms(d.get("premium_until")),
            "label": d.get("premium_type") or "",
            "login": None if logins is None else login is not None,  # bu kayıtla girilebilen bir hesap var mı
            "login_email": (login or {}).get("email") or "",
            "last_seen": (login or {}).get("last_seen"),
            "created_at": until_ms(d.get("created_at")),
        })
    return users


async def list_keys() -> List[Dict[str, Any]]:
    """Taşıma için bütün anahtarlar (özet yalnızca son 50'yi verir)."""
    docs = await asyncio.to_thread(lambda: list(db.collection("license_keys").stream()))
    keys = []
    for doc in docs:
        d = doc.to_dict() or {}
        keys.append({
            "key": doc.id,
            "months": int(d.get("duration_months") or 0),
            "used": bool(d.get("is_used")),
            "uid": d.get("used_by") or "",
            "email": d.get("used_by_email") or "",
            "name": d.get("used_by_name") or "",
            "used_at": until_ms(d.get("used_at")),
            "expires_at": until_ms(d.get("expires_at")),
            "created_at": until_ms(d.get("created_at")),
        })
    return keys


async def set_premium(uid: str, active: bool, until: Optional[int], label: str) -> bool:
    """Premium'u açar/kapatır. Kullanıcı yoksa False; yeni profil OLUŞTURMAZ."""
    ref = db.collection("profiles").document(uid)
    doc = await asyncio.to_thread(ref.get)
    if not doc.exists:
        return False
    update: Dict[str, Any] = {
        "has_premium_ai": active,
        "premium_until": _iso(until) if active else None,
        "premium_type": (label or "Sınırsız") if active else None,
        "updated_at": utcnow(),
    }
    if active:
        update["trial_started"] = True
    await asyncio.to_thread(ref.update, update)
    return True


async def activate(uid: str, key: str) -> None:
    """Anahtarı Lisans Merkezi'nde kullanır ve profili premium yapar. Olmazsa LicenseCenterError."""
    doc = await asyncio.to_thread(db.collection("profiles").document(uid).get)
    if not doc.exists:
        raise LicenseCenterError("Kullanıcı profili bulunamadı.", 404)
    profile = doc.to_dict() or {}
    active = bool(profile.get("has_premium_ai")) and not is_expired(profile)
    until = until_ms(profile.get("premium_until"))
    payload = {
        "product": "mufyard", "key": key, "uid": uid,
        "email": profile.get("email") or "", "name": profile.get("full_name") or "",
        "until": until if active else None,
        "unlimited": active and until is None,
    }
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            res = await client.post(center_url(), json=payload, headers={"X-Center-Secret": os.getenv("LICENSE_CENTER_SECRET", "")})
        data = res.json()
    except (httpx.HTTPError, ValueError) as e:
        logger.error(f"Lisans Merkezi'ne ulaşılamadı: {e}")
        raise LicenseCenterError("Lisans sunucusuna şu an ulaşılamıyor. Biraz sonra tekrar deneyin.", 503)
    if res.status_code == 400:
        raise LicenseCenterError(data.get("error") or "Geçersiz veya kullanılmış lisans anahtarı.")
    if res.status_code != 200:
        logger.error(f"Lisans Merkezi beklenmedik yanıt: HTTP {res.status_code}")
        raise LicenseCenterError("Lisans sunucusuna şu an ulaşılamıyor. Biraz sonra tekrar deneyin.", 503)
    # Buradan sonrası yarıda kalırsa kullanıcı aynı anahtarı yeniden girebilir: merkez aynı bitişi döner.
    if not await set_premium(uid, True, data.get("until"), data.get("label") or ""):
        raise LicenseCenterError("Kullanıcı profili bulunamadı.", 404)
    try:
        await asyncio.to_thread(db.collection("notifications").add, {
            "user_id": uid, "title": "MufYard Pro Aktif! 💎",
            "message": "Lisans anahtarınız başarıyla doğrulandı.",
            "type": "success", "read": False, "created_at": utcnow(),
        })
    except Exception as e:
        logger.warning(f"Lisans bildirimi gönderilemedi (işlem tamam): {e}")
