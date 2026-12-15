"""Kullanıcıların kendi AI ayarları (Gemini anahtarı, model).

Sunucu birden çok kullanıcıya hizmet verdiği için ayarlar kullanıcı (uid) başına saklanır:
    {"users": {"<uid>": {"gemini_api_key": "...", "gemini_model": "..."}}}

Eski sürüm dosyanın kökünde herkes için ortak tek anahtar tutuyordu. Sahibi bilinmediğinden
o kayıt okunmaz ve ilk kaydetmede dosyadan silinir.
"""
import json
import logging
import os
import tempfile
import threading

from app.config import DATA_DIR

logger = logging.getLogger("local_settings")

SETTINGS_FILE = os.path.join(DATA_DIR, "ai_settings.json")
_lock = threading.Lock()


def _read_users() -> dict:
    """Dosya yoksa boş döner; okunamıyorsa hata verir (kaydetme, diğer anahtarları silmesin)."""
    if not os.path.exists(SETTINGS_FILE):
        return {}
    with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    users = data.get("users") if isinstance(data, dict) else None
    return users if isinstance(users, dict) else {}


def get_local_ai_settings(uid: str) -> dict:
    """Yalnızca verilen kullanıcının ayarlarını döner."""
    if not uid:
        return {}
    try:
        settings = _read_users().get(uid)
        return settings if isinstance(settings, dict) else {}
    except Exception as e:
        logger.error(f"AI ayarları okunamadı: {e}")
        return {}


def save_local_ai_settings(uid: str, settings: dict) -> bool:
    """Verilen kullanıcının ayarlarını günceller; diğer kullanıcılarınkine dokunmaz."""
    if not uid:
        return False
    tmp_path = None
    try:
        folder = os.path.dirname(SETTINGS_FILE)
        os.makedirs(folder, exist_ok=True)
        with _lock:
            users = _read_users()
            users[uid] = {**(users.get(uid) or {}), **settings}
            # mkstemp dosyayı yalnızca sahibinin okuyabileceği izinle açar; replace atomiktir.
            fd, tmp_path = tempfile.mkstemp(prefix="ai_settings_", suffix=".tmp", dir=folder)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"users": users}, f, ensure_ascii=False, indent=4)
            os.replace(tmp_path, SETTINGS_FILE)
        return True
    except Exception as e:
        logger.error(f"AI ayarları kaydedilemedi: {e}")
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        return False
