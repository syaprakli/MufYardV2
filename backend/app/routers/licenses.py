from fastapi import APIRouter, HTTPException, Depends, Header
from typing import Any, Dict, List, Literal, Optional
import hmac
import os
from urllib.parse import urlsplit
from app.services.profile_service import ProfileService
from app.services.push_service import PushService
from app.services import license_center
from app.lib.auth import get_current_user, require_founder_admin
import logging

logger = logging.getLogger(__name__)

from pydantic import BaseModel, Field

class LicenseKeyPayload(BaseModel):
    key: Optional[str] = None
    license_key: Optional[str] = None

router = APIRouter(tags=["Licenses"])


def _require_center(x_center_secret: Optional[str]) -> None:
    """Yalnızca Lisans Merkezi: gizli sözcük tanımsızsa veya eşleşmezse uç yokmuş gibi 404."""
    secret = os.getenv("LICENSE_CENTER_SECRET", "")
    if not secret or not x_center_secret or not hmac.compare_digest(x_center_secret.encode(), secret.encode()):
        raise HTTPException(status_code=404, detail="Not Found")


class CenterAnnouncement(BaseModel):
    action: Literal["publish", "withdraw", "test"] = "publish"
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{4,40}$")
    title: str = Field(default="", max_length=80)
    body: str = Field(default="", max_length=600)
    until: Optional[int] = None  # milisaniye; bu andan sonra listede görünmez
    push: bool = True
    email: str = Field(default="", max_length=200)  # yalnızca "test": kimin telefonuna


@router.post("/center-announce")
async def license_center_announce(payload: CenterAnnouncement, x_center_secret: Optional[str] = Header(default=None)):
    """Lisans Merkezi panelindeki "Duyuru / Bildirim Gönder": herkesin bildirimine ve telefonuna."""
    _require_center(x_center_secret)
    if payload.action == "withdraw":
        return {"status": "success", "removed": await PushService.withdraw(payload.id)}
    title, body = payload.title.strip(), payload.body.strip()
    if not title or not body:
        raise HTTPException(status_code=400, detail="Başlık ve mesaj gerekli.")
    if payload.action == "test":
        return {"status": "success", **await PushService.send_test(payload.email, title, body)}
    return {"status": "success", **await PushService.announce(payload.id, title, body, payload.until, payload.push)}


@router.get("/center-summary")
async def license_center_summary(x_center_secret: Optional[str] = Header(default=None)):
    """Lisans Merkezi paneli için salt okunur özet (kullanıcı/premium/anahtar sayıları).

    LICENSE_CENTER_SECRET tanımlı değilse veya başlık eşleşmezse uç yokmuş gibi 404 döner.
    Hiçbir kaydı değiştirmez.
    """
    _require_center(x_center_secret)
    summary = await ProfileService.license_center_summary()
    if summary is None:
        raise HTTPException(status_code=500, detail="Özet hazırlanamadı.")
    return summary

class CenterPremium(BaseModel):
    uid: str = Field(min_length=1, max_length=128, pattern=r"^[^/]+$")
    active: bool
    until: Optional[int] = None  # milisaniye; None = sınırsız
    label: str = Field(default="", max_length=40)


@router.get("/center-users")
async def license_center_users(x_center_secret: Optional[str] = Header(default=None)):
    """Lisans Merkezi'ndeki kullanıcı listesi. "center": anahtarları artık merkez mi doğruluyor."""
    _require_center(x_center_secret)
    return {"center": bool(license_center.center_url()), "users": await license_center.list_users()}


@router.get("/center-keys")
async def license_center_keys(x_center_secret: Optional[str] = Header(default=None)):
    """Anahtarların Lisans Merkezi'ne kopyalanması için; hiçbir kaydı değiştirmez."""
    _require_center(x_center_secret)
    return {"keys": await license_center.list_keys()}


@router.post("/center-premium")
async def license_center_premium(payload: CenterPremium, x_center_secret: Optional[str] = Header(default=None)):
    """Lisans Merkezi panelinden premium verme, uzatma ve kaldırma."""
    _require_center(x_center_secret)
    if not await license_center.set_premium(payload.uid, payload.active, payload.until, payload.label):
        raise HTTPException(status_code=400, detail="Kullanıcı bulunamadı.")
    logger.info(f"Lisans Merkezi premium değişikliği: uid={payload.uid}, active={payload.active}")
    return {"status": "success"}

@router.post("/activate")
async def activate_license(payload: LicenseKeyPayload, current_user: Dict[str, Any] = Depends(get_current_user)):
    uid = current_user.get("uid")
    license_key = payload.key or payload.license_key
    
    logger.info(f"--- LİSANS AKTİVASYON BAŞLADI --- (uid={uid})")
    
    if not uid or not license_key:
        logger.error("Eksik bilgi: UID veya Key yok.")
        raise HTTPException(status_code=400, detail="Lisans anahtarı gereklidir.")
        
    if license_center.center_url():
        try:
            await license_center.activate(uid, license_key)
        except license_center.LicenseCenterError as e:
            raise HTTPException(status_code=e.status, detail=str(e))
        return {"status": "success", "message": "Lisans başarıyla aktifleştirildi."}

    try:
        logger.info("ProfileService.activate_premium çağrılıyor...")
        success = await ProfileService.activate_premium(uid, license_key)
        logger.info(f"Aktivasyon sonucu: {success}")
        
        if not success:
            logger.warning("Aktivasyon başarısız: Geçersiz veya kullanılmış anahtar.")
            raise HTTPException(status_code=400, detail="Geçersiz veya kullanılmış lisans anahtarı.")
            
        logger.info("--- LİSANS AKTİVASYON BAŞARIYLA TAMAMLANDI ---")
        return {"status": "success", "message": "Lisans başarıyla aktifleştirildi."}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Lisans aktivasyonunda beklenmedik hata: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Lisans aktivasyonu sırasında bir hata oluştu.")

def _refuse_if_moved() -> None:
    if license_center.center_url():
        raise HTTPException(status_code=409, detail="Anahtarlar artık Lisans Merkezi'nden yönetiliyor.")


@router.get("/mode")
async def license_mode(current_user: Dict[str, Any] = Depends(require_founder_admin)):
    """Kurucu Paneli: lisanslar Lisans Merkezi'ne taşındıysa panelin adresi."""
    url = urlsplit(license_center.center_url())
    return {"center_panel": f"{url.scheme}://{url.netloc}/admin" if url.netloc else None}


@router.get("/list")
async def get_licenses(current_user: Dict[str, Any] = Depends(require_founder_admin)):
    keys = await ProfileService.get_all_license_keys()
    if keys is None:
        raise HTTPException(status_code=500, detail="Lisanslar listelenirken bir hata oluştu.")
    return keys

class GenerateLicensePayload(BaseModel):
    duration_months: int = 0

@router.post("/generate")
async def generate_license(payload: GenerateLicensePayload, current_user: Dict[str, Any] = Depends(require_founder_admin)):
    _refuse_if_moved()
    key = await ProfileService.generate_license_key(duration_months=payload.duration_months)
    if not key:
        raise HTTPException(status_code=500, detail="Lisans üretilemedi (Veritabanı hatası).")
    return {"key": key}

class BulkDeletePayload(BaseModel):
    keys: List[str]

@router.post("/bulk-delete")
@router.post("/bulk-delete/")
async def bulk_delete_licenses(payload: BulkDeletePayload, current_user: Dict[str, Any] = Depends(require_founder_admin)):
    _refuse_if_moved()
    results = await ProfileService.bulk_delete_licenses(payload.keys)
    return results

@router.delete("/{key}")
async def delete_license(key: str, current_user: Dict[str, Any] = Depends(require_founder_admin)):
    _refuse_if_moved()
    success = await ProfileService.delete_license_key(key)
    if not success:
        raise HTTPException(status_code=400, detail="Lisans silinemedi veya zaten kullanılmış.")
    return {"status": "success"}
