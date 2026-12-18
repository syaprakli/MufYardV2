"""Telefon bildirimi (FCM): cihaz kaydı, kişiye özel bildirim ve Lisans Merkezi duyurusu.

Cihazlar `push_devices` koleksiyonunda, anahtarın özeti (sha256) belge kimliği olacak
şekilde tutulur: aynı telefonda başka biri oturum açarsa kayıt yeni kişiye geçer.
"""
import asyncio
import hashlib
import logging
from typing import Any, Dict, Iterable, List, Optional

from firebase_admin import messaging

from app.lib.firebase_admin import db, is_mock
from app.lib.timeutil import utcnow

logger = logging.getLogger(__name__)

COLLECTION = "push_devices"
FCM_BATCH = 500  # tek istekte gönderilebilecek en fazla cihaz
WRITE_BATCH = 400

# Telefonda bildirime dokununca açılacak ekran
LINKS = {
    "task_invite": "/tasks",
    "task_accepted": "/tasks",
    "task": "/tasks",
    "audit": "/audit",
    "note_invite": "/notes",
    "contact_invite": "/contacts",
    "contact": "/contacts",
    "collaboration": "/messages",
    "dm": "/messages",
}


def _device_id(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _chunks(items: List[Any], size: int) -> Iterable[List[Any]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


class PushService:
    # --- Cihaz kaydı ---
    @staticmethod
    async def register_device(user_id: str, token: str, platform: str = "android") -> None:
        ref = db.collection(COLLECTION).document(_device_id(token))
        await asyncio.to_thread(ref.set, {
            "user_id": user_id, "token": token, "platform": platform, "updated_at": utcnow(),
        })

    @staticmethod
    async def unregister_device(user_id: str, token: str) -> bool:
        ref = db.collection(COLLECTION).document(_device_id(token))

        def _remove():
            doc = ref.get()
            if not doc.exists or (doc.to_dict() or {}).get("user_id") != user_id:
                return False
            ref.delete()
            return True

        return await asyncio.to_thread(_remove)

    # --- Gönderim ---
    @staticmethod
    def _send(tokens: List[str], title: str, body: str, link: str, channel: str) -> int:
        """Cihazlara gönderir, ulaşan sayısını döner. Uygulaması silinmiş cihazların kaydını temizler."""
        if is_mock or not tokens:
            return 0
        sent = 0
        for part in _chunks(tokens, FCM_BATCH):
            result = messaging.send_each_for_multicast(messaging.MulticastMessage(
                tokens=part,
                notification=messaging.Notification(title=title[:120], body=body[:600]),
                data={"link": link},
                android=messaging.AndroidConfig(
                    priority="high",
                    notification=messaging.AndroidNotification(
                        channel_id=channel,
                        # Kilit ekranında kişisel içerik görünmesin; duyuru herkese açıktır
                        visibility="public" if channel == "duyurular" else "private",
                    ),
                ),
            ))
            sent += result.success_count
            for token, response in zip(part, result.responses):
                if response.success:
                    continue
                if isinstance(response.exception, (messaging.UnregisteredError, messaging.SenderIdMismatchError)):
                    db.collection(COLLECTION).document(_device_id(token)).delete()
                else:
                    logger.warning("Telefon bildirimi gönderilemedi: %s", response.exception)
        return sent

    @staticmethod
    async def notify_user(notification: Dict[str, Any]) -> int:
        """Uygulama içi bildirimi kişinin telefonlarına da yollar. Hata asıl işlemi etkilemez."""
        user_id = notification.get("user_id")
        if is_mock or not user_id:
            return 0

        def _work():
            docs = list(db.collection(COLLECTION).where("user_id", "==", user_id).stream())
            tokens = [t for t in ((d.to_dict() or {}).get("token") for d in docs) if t]
            if not tokens:
                return 0
            profile = db.collection("profiles").document(user_id).get()
            if profile.exists and (profile.to_dict() or {}).get("notifications_enabled") is False:
                return 0
            return PushService._send(
                tokens,
                str(notification.get("title") or "MufYard"),
                str(notification.get("message") or ""),
                LINKS.get(str(notification.get("type")), "/notifications"),
                "kisisel",
            )

        try:
            return await asyncio.to_thread(_work)
        except Exception as e:
            logger.error("Telefon bildirimi hatası: %s", e)
            return 0

    # --- Lisans Merkezi duyurusu ---
    @staticmethod
    async def announce(announce_id: str, title: str, message: str, until_ms: Optional[int], push: bool) -> Dict[str, Any]:
        """Duyuruyu herkesin bildirim listesine yazar, istenirse telefonlara da gönderir.

        Belge kimliği duyuru + kullanıcıdan oluşur: aynı duyuru tekrar gelirse ikinci kez yazılmaz.
        """
        now = utcnow()

        def _write():
            profiles = {d.id: (d.to_dict() or {}) for d in db.collection("profiles").stream()}
            created = []
            for part in _chunks(list(profiles), WRITE_BATCH):
                batch = db.batch()
                for uid in part:
                    item = {
                        "user_id": uid, "title": title, "message": message, "type": "general",
                        "announce_id": announce_id, "expires_ms": until_ms, "read": False, "created_at": now,
                    }
                    doc_id = f"duyuru_{announce_id}_{uid}"
                    batch.set(db.collection("notifications").document(doc_id), item)
                    created.append({**item, "id": doc_id})
                batch.commit()
            return profiles, created

        profiles, created = await asyncio.to_thread(_write)

        from app.lib.notification_manager import notification_manager
        for item in created:
            await notification_manager.notify_user(item["user_id"], {**item, "created_at": now.isoformat() + "Z"})

        state, sent, devices = "kapalı", 0, 0
        if push:
            try:
                def _push():
                    tokens = []
                    for d in db.collection(COLLECTION).stream():
                        data = d.to_dict() or {}
                        owner = profiles.get(data.get("user_id"))
                        if data.get("token") and owner is not None and owner.get("notifications_enabled") is not False:
                            tokens.append(data["token"])
                    return len(tokens), PushService._send(tokens, title, message, "/notifications", "duyurular")

                devices, sent = await asyncio.to_thread(_push)
                state = "gönderildi" if sent or not devices else "hata: hiçbir telefona ulaşılamadı"
            except Exception as e:
                logger.error("Duyuru telefonlara gönderilemedi: %s", e)
                state = "hata: telefonlara gönderilemedi"
        return {"users": len(created), "devices": devices, "sent": sent, "push": state}

    @staticmethod
    async def send_test(email: str, title: str, message: str) -> Dict[str, Any]:
        """Duyuruyu herkese göndermeden önce tek kişinin telefonlarında dener; listeye yazılmaz."""
        wanted = email.strip().lower()

        def _work():
            uids = {d.id for d in db.collection("profiles").stream()
                    if wanted and str((d.to_dict() or {}).get("email") or "").strip().lower() == wanted}
            tokens = []
            for uid in uids:
                for d in db.collection(COLLECTION).where("user_id", "==", uid).stream():
                    token = (d.to_dict() or {}).get("token")
                    if token:
                        tokens.append(token)
            return {"found": bool(uids), "devices": len(tokens),
                    "sent": PushService._send(tokens, title, message, "/notifications", "duyurular")}

        return await asyncio.to_thread(_work)

    @staticmethod
    async def withdraw(announce_id: str) -> int:
        """Duyuruyu herkesin bildirim listesinden kaldırır."""
        def _work():
            docs = list(db.collection("notifications").where("announce_id", "==", announce_id).stream())
            for part in _chunks(docs, WRITE_BATCH):
                batch = db.batch()
                for d in part:
                    batch.delete(d.reference)
                batch.commit()
            return len(docs)

        return await asyncio.to_thread(_work)
