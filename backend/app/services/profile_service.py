from datetime import datetime, timedelta
import asyncio
import logging
from typing import Optional, Dict, Any, List
from app.lib.firebase_admin import db, bucket, messenger, messaging
from app.schemas.profile import ProfileUpdate, ProfileSelfUpdate, PRIVILEGED_PROFILE_FIELDS
from app.config import BASE_DIR, get_founder_emails
from fastapi import UploadFile, HTTPException
import secrets
import urllib.parse
import os
from app.lib.timeutil import utcnow

logger = logging.getLogger(__name__)

class ProfileService:
    @staticmethod
    def _get_founder_emails() -> set[str]:
        return get_founder_emails()

    @staticmethod
    def _sign_profile_avatar(profile: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not profile:
            return profile
        avatar_url = profile.get("avatar_url")
        if isinstance(avatar_url, str) and avatar_url.startswith("/uploads/") and "dl_token=" not in avatar_url:
            from app.lib.security import create_signed_token
            rel_path = avatar_url[len("/uploads/"):].lstrip("/")
            token = create_signed_token(
                {"purpose": "file_access", "root": "uploads", "path": rel_path},
                ttl_seconds=86400,
            )
            encoded_rel = "/".join(urllib.parse.quote(seg, safe="") for seg in rel_path.split("/") if seg)
            signed = f"/uploads/{encoded_rel}?dl_token={urllib.parse.quote(token, safe='')}"
            return {**profile, "avatar_url": signed}
        return profile

    @staticmethod
    def _normalize_email(value: Optional[str]) -> str:
        return (value or "").strip().lower()

    @staticmethod
    def _merge_emails(*groups: Any) -> List[str]:
        merged: List[str] = []
        seen = set()

        def push_one(raw: Any):
            email = ProfileService._normalize_email(str(raw) if raw is not None else "")
            if email and email not in seen:
                seen.add(email)
                merged.append(email)

        for group in groups:
            if group is None:
                continue
            if isinstance(group, (list, tuple, set)):
                for item in group:
                    push_one(item)
            else:
                push_one(group)

        return merged

    @staticmethod
    async def upload_avatar(uid: str, file: UploadFile) -> str:
        """Uploads an avatar to LOCAL storage and returns the local URL."""
        # Validate image extension and prevent traversal in uid/filename
        raw_ext = (file.filename or "png").rsplit(".", 1)[-1].lower().strip()
        if raw_ext not in {"png", "jpg", "jpeg", "webp", "gif"}:
            raise HTTPException(status_code=400, detail="Yalnızca PNG, JPG, WEBP veya GIF görselleri yüklenebilir.")

        safe_uid = os.path.basename(uid.replace("\\", "/")).strip()
        relative_path = os.path.join("profiles", safe_uid)

        from app.config import get_settings
        settings = get_settings()
        upload_dir = os.path.join(settings.UPLOADS_DIR, relative_path)
        os.makedirs(upload_dir, exist_ok=True)

        file_name = f"avatar.{raw_ext}"
        file_path = os.path.join(upload_dir, file_name)

        content = await file.read()
        if len(content) > 5 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Avatar dosyası en fazla 5MB olabilir.")
        with open(file_path, "wb") as f:
            f.write(content)

        public_url = f"/uploads/profiles/{safe_uid}/{file_name}"
        await ProfileService.update_profile(uid, ProfileUpdate(avatar_url=public_url))

        signed_url = (ProfileService._sign_profile_avatar({"avatar_url": public_url}) or {}).get("avatar_url", public_url)
        logger.info(f"Avatar saved locally for user {uid}")
        return signed_url

    @staticmethod
    async def _profiles_with_email(email: str) -> List[Any]:
        """Bu e-postayla kayıtlı profiller (kayıtlarda büyük harfli yazılmış olabilir)."""
        variants = list({email.strip(), email.strip().lower()})
        try:
            query = db.collection('profiles').where('email', 'in', variants).limit(5)
            return await asyncio.to_thread(lambda: list(query.stream()))
        except Exception as e:
            logger.warning(f"E-posta ile profil aranamadı: {e}")
            return []

    @staticmethod
    async def get_profile(uid: str, email: Optional[str] = None, full_name: Optional[str] = None, email_verified: bool = False, create: bool = False) -> Optional[Dict[str, Any]]:
        """Profili getirir. Kayıt yoksa yalnızca create=True ise (kişi kendi hesabıyla girdiğinde) açılır.

        Başkası sorarken (bildirim, davet, yönetim) kayıt açılmaz: silinmiş hesaplar ve uid yerine
        e-posta ile yapılan sorgular yüzünden aynı kişi için fazladan profil oluşuyordu.
        """
        try:
            doc_ref = db.collection('profiles').document(uid)
            doc = await asyncio.to_thread(doc_ref.get)
        except Exception as e:
            logger.error(f"Firestore Quota Error: {e}")
            # Fallback will be handled at the end of method
            doc = type('obj', (object,), {'exists': False})
            create = False  # okunamayan kayıt "yok" sayılıp varsayılanlarla ezilmesin

        
        profile_data = None
        is_generic = False
        if doc.exists:
            profile_data = doc.to_dict()
            profile_data['uid'] = doc.id
            
            # Eğer profil zaten doğrulanmışsa ve ismi genel değilse direkt döndür
            is_generic = profile_data.get('full_name') in ["Kullanıcı", "İsimsiz Kullanıcı", "Kullanici", "İsimsiz"]
            if profile_data.get('verified') == True and not is_generic:
                return ProfileService._sign_profile_avatar(profile_data)
            
            # Doğrulanmamışsa veya ismi genel ise aşağıda 'Discovery' mantığına devam et
        elif "@" in uid:
            # uid yerine e-posta verilmiş: o kişinin gerçek kaydı varsa onu döndür
            same = await ProfileService._profiles_with_email(uid)
            if same:
                return ProfileService._sign_profile_avatar({**(same[0].to_dict() or {}), "uid": same[0].id})
            create = False
        may_save = bool(profile_data) or create

        # Discovery logic
        inspector_match = None
        name_only = False  # müfettiş yalnızca adından bulundu
        search_email = (email or (uid if "@" in uid else None))
        if search_email:
            search_email = search_email.lower().strip()
        requested_name = (full_name or "").strip()
            
        try:
            if search_email:
                # Search by email in inspectors
                inspectors_ref = db.collection('inspectors')
                # Try exact match first
                query = inspectors_ref.where('email', '==', search_email).limit(1)
                results = await asyncio.to_thread(lambda: list(query.stream()))
                if results:
                    inspector_match = results[0].to_dict()
                else:
                    # Try search by UID if email match fails
                    query = inspectors_ref.where('uid', '==', search_email).limit(1)
                    results = await asyncio.to_thread(lambda: list(query.stream()))
                    if results:
                        inspector_match = results[0].to_dict()
            
            if not inspector_match:
                # Try search by uid in inspectors
                query = db.collection('inspectors').where('uid', '==', uid).limit(1)
                results = await asyncio.to_thread(lambda: list(query.stream()))
                if results:
                    inspector_match = results[0].to_dict()

            if not inspector_match and requested_name:
                inspectors_ref = db.collection('inspectors')

                def clean_name(n):
                    return n.upper().replace(".", " ").replace("-", " ").strip()

                cleaned_search = clean_name(requested_name)
                all_inspectors = await asyncio.to_thread(lambda: [doc.to_dict() for doc in inspectors_ref.stream()])
                for insp in all_inspectors:
                    if clean_name(insp.get('name', '')) == cleaned_search:
                        inspector_match = insp
                        name_only = True
                        break
        except Exception as e:
            logger.warning(f"Firestore Discovery error (Quota?): {e}")

        if not inspector_match and profile_data and profile_data.get('full_name'):
            # Try search by full_name in inspectors (Fuzzy match)
            # This handles cases like sefayaprakli@hotmail.com -> Sefa Yapraklı
            name_to_search = profile_data.get('full_name')
            if (name_to_search not in ["Kullanıcı", "İsimsiz Kullanıcı", "Kullanici", "İsimsiz", "Müfettiş"]):
                inspectors_ref = db.collection('inspectors')
                
                # More robust normalization: Uppercase and strip dots/dashes
                def clean_name(n):
                    return n.upper().replace(".", " ").replace("-", " ").strip()

                cleaned_search = clean_name(name_to_search)
                
                # Query all inspectors to perform case-insensitive fuzzy check in memory
                # (Firestore query limitations on partial match)
                all_inspectors = await asyncio.to_thread(lambda: [doc.to_dict() for doc in inspectors_ref.stream()])
                for insp in all_inspectors:
                    if clean_name(insp.get('name', '')) == cleaned_search:
                        inspector_match = insp
                        name_only = True
                        break

        if inspector_match:
            # Başka mail ile giren ama adı müfettiş listesinde olan kişi: o mail başka bir kayıttaysa
            # ikinci kez yazılmaz, kişinin kendi giriş maili kullanılır.
            inspector_email = inspector_match.get('email')
            if name_only and search_email and not (profile_data or {}).get('email') and inspector_email:
                if any(d.id != uid for d in await ProfileService._profiles_with_email(inspector_email)):
                    inspector_email = search_email
            merged_emails = ProfileService._merge_emails(
                (profile_data or {}).get('emails', []),
                (profile_data or {}).get('email'),
                search_email,
                inspector_email
            )
            base_profile = dict(profile_data or {})
            base_full_name = (base_profile.get('full_name') or '').strip()
            base_is_generic = base_full_name in ["Kullanıcı", "İsimsiz Kullanıcı", "Kullanici", "İsimsiz", "Müfettiş"]

            new_data = {
                **base_profile,
                "uid": uid,
                "full_name": base_full_name if base_full_name and not base_is_generic else inspector_match.get('name', base_full_name or "Kullanıcı"),
                "title": (base_profile.get('title') or '').strip() or inspector_match.get('title', "Müfettiş"),
                "email": (base_profile.get('email') or '').strip() or inspector_email or search_email or "",
                "emails": merged_emails,
                "phone": (base_profile.get('phone') or '').strip() or inspector_match.get('phone', ""),
                "institution": (base_profile.get('institution') or '').strip() or "Gençlik ve Spor Bakanlığı",
                "birthday": base_profile.get('birthday'),  # Preserve saved birthday
                "verified": True,
                "updated_at": utcnow()
            }

            # Admin & Premium role enforcement (only when email is verified)
            _premium_emails = ProfileService._get_founder_emails()
            user_email_normalized = (email or search_email or "").lower().strip()
            is_verified_founder = (email_verified and user_email_normalized in _premium_emails)
            
            # Add defaults for new profiles
            if not profile_data:
                new_data.update({
                    "theme": "navy",
                    "ai_enabled": True,
                    "ai_model": "Gemini 2.0 Flash",
                    "ai_temperature": 0.7,
                    "notifications_enabled": True,
                    "created_at": utcnow(),
                    "has_premium_ai": is_verified_founder,
                    "trial_started": is_verified_founder,
                    "role": "admin" if is_verified_founder else "user"
                })
            
            if is_verified_founder:
                new_data["role"] = "admin"
                new_data["has_premium_ai"] = True
            else:
                # Kurucu olmayanlar için mevcut veriyi koru, yoksa varsayılanları ata
                if not profile_data:
                    new_data["role"] = "user"
                    new_data["has_premium_ai"] = False
                else:
                    # Veritabanındaki mevcut durumu koru (Sadece kurucular zorla admin yapılır)
                    new_data["role"] = profile_data.get("role", "user")
                    new_data["has_premium_ai"] = profile_data.get("has_premium_ai", False)

            if not may_save:
                return ProfileService._sign_profile_avatar(new_data)

            try:
                await asyncio.to_thread(lambda: doc_ref.set(new_data, merge=True))
                
                # Welcome Notification
                if not profile_data:
                    await asyncio.to_thread(db.collection('notifications').add, {
                        "user_id": uid,
                        "title": "Aramıza Hoş Geldiniz! 🚀",
                        "message": "MufYard platformuna başarıyla kayıt oldunuz. Dijital denetim süreçlerinizi buradan yönetebilirsiniz.",
                        "type": "system",
                        "read": False,
                        "created_at": utcnow()
                    })
            except: pass # Quota exceeded
                
            return ProfileService._sign_profile_avatar(new_data)

        if profile_data:
            profile_data['uid'] = uid
            try:
                current_emails = ProfileService._merge_emails(
                    profile_data.get('emails', []),
                    profile_data.get('email'),
                    search_email,
                )
                if current_emails != profile_data.get('emails', []):
                    await asyncio.to_thread(lambda: doc_ref.update({"emails": current_emails, "updated_at": utcnow()}))
                    profile_data['emails'] = current_emails

                # Admin & Premium enforcement for existing verified profiles
                _premium_emails = ProfileService._get_founder_emails()
                user_email_normalized = (profile_data.get('email') or search_email or '').lower().strip()
                
                if email_verified and user_email_normalized in _premium_emails:
                    if profile_data.get('role') != 'admin' or profile_data.get('has_premium_ai') != True or profile_data.get('premium_until'):
                        await asyncio.to_thread(lambda: doc_ref.update({
                            "premium_until": None,  # kurucu süreli olmaz
                            "role": "admin",
                            "has_premium_ai": True,
                            "premium_type": "Sınırsız",
                            "updated_at": utcnow()
                        }))
                        profile_data['role'] = 'admin'
                        profile_data['has_premium_ai'] = True
                        profile_data['premium_type'] = "Sınırsız"
                        profile_data['premium_until'] = None
            except: pass 
            return ProfileService._sign_profile_avatar(profile_data)

        # Final Fallback (New Account Creation)
        _premium_emails = ProfileService._get_founder_emails()
        user_email_normalized = (search_email or "").lower().strip()
        is_premium_email = (email_verified and user_email_normalized in _premium_emails)

        
        _fallback_role = "admin" if is_premium_email else "user"
        _has_premium = True if is_premium_email else False

        default_profile = {
            "uid": uid,
            "full_name": "Kullanıcı (Mod-Dışı)",
            "title": "Müfettiş",
            "institution": "Gençlik ve Spor Bakanlığı",
            "email": search_email or "",
            "emails": ProfileService._merge_emails(search_email or ""),
            "theme": "navy",
            "ai_enabled": True,
            "has_premium_ai": _has_premium,
            "premium_type": "Sınırsız" if _has_premium else None,
            "ai_model": "Gemini 2.0 Flash",
            "ai_temperature": 0.7,
            "notifications_enabled": True,
            "role": _fallback_role,
            "verified": False,
            "created_at": utcnow(),
            "updated_at": utcnow()
        }
        
        if not may_save:
            return ProfileService._sign_profile_avatar(default_profile)

        try:
            await asyncio.to_thread(lambda: doc_ref.set(default_profile))
            
            # Welcome Notification
            await asyncio.to_thread(db.collection('notifications').add, {
                "user_id": uid,
                "title": "Aramıza Hoş Geldiniz! 🚀",
                "message": "MufYard platformuna başarıyla kayıt oldunuz. Hesabınızı kişiselleştirmek için ayarlar menüsünü kullanabilirsiniz.",
                "type": "system",
                "read": False,
                "created_at": utcnow()
            })
        except: pass
        
        return ProfileService._sign_profile_avatar(default_profile)

    @staticmethod
    async def update_profile(
        uid: str,
        profile_update: ProfileSelfUpdate | ProfileUpdate,
        allow_privileged: bool = False,
    ) -> Optional[Dict[str, Any]]:
        doc_ref = db.collection('profiles').document(uid)
        exists = await asyncio.to_thread(lambda: doc_ref.get().exists)
        if not exists:
            await ProfileService.get_profile(uid, create="@" not in uid)  # ilk kayıt
            
        update_data = {
            k: v for k, v in profile_update.model_dump(exclude_unset=True).items()
            if v is not None and (allow_privileged or k not in PRIVILEGED_PROFILE_FIELDS)
        }
        current_doc = await asyncio.to_thread(doc_ref.get)
        current = current_doc.to_dict() or {}

        merged_emails = ProfileService._merge_emails(
            current.get('emails', []),
            current.get('email'),
            update_data.get('emails', []),
            update_data.get('email')
        )
        if merged_emails:
            update_data['emails'] = merged_emails

        update_data['updated_at'] = utcnow()

        # Panelden PRO açılır/kapatılırken eski bitiş tarihi kalmasın: süre uygulandığında premium hemen kapanırdı
        if 'has_premium_ai' in update_data and 'premium_until' not in update_data:
            from app.services.license_center import is_expired
            if not update_data['has_premium_ai']:
                update_data.update(premium_until=None, premium_type=None)
            elif not current.get('has_premium_ai') or is_expired(current):
                update_data.update(premium_until=None, premium_type="Sınırsız")

        # Eğer has_premium_ai False yapılıyorsa, kullanılan lisansı boşa çıkar
        if update_data.get('has_premium_ai') == False:
            try:
                # Bu kullanıcı tarafından kullanılan anahtarı bul
                license_docs = await asyncio.to_thread(lambda: list(db.collection('license_keys').where('used_by', '==', uid).stream()))
                for ldoc in license_docs:
                    await asyncio.to_thread(ldoc.reference.update, {
                        'is_used': False,
                        'used_by': None,
                        'used_by_email': None,
                        'used_by_name': None,
                        'used_at': None
                    })
                    logger.info(f"Lisans anahtarı iade edildi (Kullanıcı resetlendi): {ldoc.id}")
            except Exception as e:
                logger.error(f"Lisans iade hatası: {e}")

        await asyncio.to_thread(lambda: doc_ref.set(update_data, merge=True))
        
        updated_doc_res = await asyncio.to_thread(doc_ref.get)
        updated_doc = updated_doc_res.to_dict()
        updated_doc['uid'] = uid
        return updated_doc

    @staticmethod
    async def activate_premium(uid: str, license_key: str) -> bool:
        """
        Lisans anahtarını doğrular ve Pro özelliklerini (Sınırsız kullanım) açar.
        """
        from datetime import datetime, timedelta
        
        if not license_key:
            return False
            
        try:
            logger.info(f"[ProfileService] Aktivasyon adımları başlıyor: {uid}")
            
            # 0. Kullanıcı bilgilerini al
            doc_ref = db.collection('profiles').document(uid)
            user_doc = await asyncio.to_thread(doc_ref.get)
            if not user_doc.exists:
                logger.error(f"[ProfileService] Kullanıcı profili bulunamadı: {uid}")
                return False
            user_data = user_doc.to_dict()
            user_email = user_data.get('email', 'Bilinmiyor')
            user_name = user_data.get('full_name', 'Bilinmiyor')
            logger.info(f"[ProfileService] Kullanıcı teyit edildi: {user_name} ({user_email})")
            
            # 1. Lisans anahtarını koleksiyonda ara
            logger.info("[ProfileService] Lisans anahtarı sorgulanıyor.")
            license_ref = db.collection('license_keys').document(license_key.strip().upper())
            doc = await asyncio.to_thread(license_ref.get)
            
            if not doc.exists:
                logger.warning("[ProfileService] Girilen lisans anahtarı veritabanında bulunamadı.")
                return False
                
            license_data = doc.to_dict()
            if license_data.get('is_used'):
                logger.warning(f"[ProfileService] Lisans anahtarı zaten kullanılmış (used_by={license_data.get('used_by')})")
                return False
                
            duration_months = license_data.get('duration_months', 0)
            expires_at = None
            if duration_months > 0:
                expires_at = utcnow() + timedelta(days=duration_months * 30)

            # 2. Lisans anahtarını kullanıldı olarak işaretle
            logger.info("[ProfileService] Anahtar kullanıldı olarak işaretleniyor...")
            await asyncio.to_thread(license_ref.update, {
                'is_used': True,
                'used_by': uid,
                'used_by_email': user_email,
                'used_by_name': user_name,
                'used_at': utcnow().isoformat(),
                'expires_at': expires_at.isoformat() if expires_at else None
            })
            
            # 3. Kullanıcı profilini güncelle
            logger.info("[ProfileService] Kullanıcı profili premium'a yükseltiliyor...")
            update_data = {
                'has_premium_ai': True,
                'trial_started': True,
                'premium_until': expires_at.isoformat() if expires_at else None,
                'premium_type': license_data.get('duration_label', 'Sınırsız'),
                'updated_at': utcnow()
            }
            await asyncio.to_thread(doc_ref.set, update_data, merge=True)
            
            # 4. Bildirim gönder (Hata alsa bile ana işlemi bozmasın)
            try:
                logger.info("[ProfileService] Tebrik bildirimi gönderiliyor...")
                await asyncio.to_thread(db.collection('notifications').add, {
                    "user_id": uid,
                    "title": "MufYard Pro Aktif! 💎",
                    "message": "Lisans anahtarınız başarıyla doğrulandı. Artık sınırsız kullanım hakkına sahipsiniz.",
                    "type": "success",
                    "read": False,
                    "created_at": utcnow()
                })
            except Exception as e:
                logger.warning(f"[ProfileService] Bildirim gönderilemedi (işlem devam ediyor): {e}")
            
            logger.info(f"[ProfileService] Aktivasyon BAŞARILI: {uid}")
            return True
        except Exception as e:
            logger.error(f"[ProfileService] Aktivasyon HATASI (uid={uid}): {e}")
            return False

    @staticmethod
    async def reset_to_trial(uid: str) -> bool:
        """
        Kullanıcıyı deneme sürümüne geri döndürür. (Kayıt tarihini bugüne çeker ve Pro'yu kapatır)
        """
        from datetime import datetime
        try:
            doc_ref = db.collection('profiles').document(uid)
            update_data = {
                'has_premium_ai': False,
                'trial_started': True,
                'account_created_at': utcnow(),
                'premium_until': None,
                'premium_type': None,
                'updated_at': utcnow()
            }
            await asyncio.to_thread(doc_ref.update, update_data)
            logger.info(f"[ProfileService] Kullanıcı deneme sürümüne SIFIRLANDI: {uid}")
            return True
        except Exception as e:
            logger.error(f"[ProfileService] Deneme sürümü sıfırlama hatası: {e}")
            return False

    @staticmethod
    async def cancel_premium(uid: str) -> bool:
        """
        Kullanıcının Pro üyeliğini iptal eder ama deneme süresine dokunmaz.
        """
        from datetime import datetime
        try:
            doc_ref = db.collection('profiles').document(uid)
            update_data = {
                'has_premium_ai': False,
                'premium_until': None,
                'premium_type': None,
                'updated_at': utcnow()
            }
            await asyncio.to_thread(doc_ref.update, update_data)
            logger.info(f"[ProfileService] Kullanıcı Pro üyeliği İPTAL EDİLDİ: {uid}")
            return True
        except Exception as e:
            logger.error(f"[ProfileService] Pro iptal hatası: {e}")
            return False

    @staticmethod
    async def get_all_profiles() -> List[Dict[str, Any]]:
        try:
            query = db.collection('profiles').limit(500)
            docs = await asyncio.to_thread(lambda: list(query.stream()))
            profiles = []
            now = utcnow()
            for doc in docs:
                p = doc.to_dict()
                if not p: continue
                
                p['uid'] = doc.id
                
                # Validation for schema
                if 'full_name' not in p: p['full_name'] = "İsimsiz Kullanıcı"
                if 'title' not in p: p['title'] = "Müfettiş"
                if 'institution' not in p: p['institution'] = "Gençlik ve Spor Bakanlığı"
                if 'email' not in p: p['email'] = ""
                if 'emails' not in p: p['emails'] = ProfileService._merge_emails(p.get('email'))
                if 'theme' not in p: p['theme'] = "navy"
                if 'ai_enabled' not in p: p['ai_enabled'] = True
                if 'has_premium_ai' not in p: p['has_premium_ai'] = False
                if 'trial_started' not in p: p['trial_started'] = p.get('has_premium_ai', False)
                if 'notifications_enabled' not in p: p['notifications_enabled'] = True
                if 'role' not in p: p['role'] = "user"
                if 'two_factor_enabled' not in p: p['two_factor_enabled'] = False
                if 'verified' not in p: p['verified'] = False
                if 'created_at' not in p: p['created_at'] = p.get('updated_at', now)
                if 'updated_at' not in p: p['updated_at'] = now
                
                profiles.append(ProfileService._sign_profile_avatar(p))
            return profiles
        except Exception as e:
            logger.error(f"Error getting all profiles: {e}")
            return []

    @staticmethod
    async def generate_license_key(duration_months: int = 0):
        """Generates a unique license key and stores it in Firestore."""
        import string
        from datetime import datetime, timezone
        
        # Generate a cryptographically strong key like MUFYARD-XXXX-XXXX-XXXX
        alphabet = string.ascii_uppercase + string.digits
        suffix = '-'.join([''.join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3)])
        key = f"MUFYARD-{suffix}"
        
        # Duration label for humans
        duration_label = "Sınırsız" if duration_months == 0 else f"{duration_months} Ay"
        
        try:
            await asyncio.to_thread(db.collection("license_keys").document(key).set, {
                "key": key,
                "is_used": False,
                "used_by": None,
                "used_by_email": None,
                "used_at": None,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "duration_months": duration_months,
                "duration_label": duration_label
            })
            return key
        except Exception as e:
            logger.error(f"Error generating license key: {e}")
            return None

    @staticmethod
    async def license_center_summary() -> Optional[Dict[str, Any]]:
        """Lisans Merkezi paneli için özet: kullanıcı ve premium sayıları, anahtar durumu, son anahtarlar."""
        def _iso(v):
            if v is None:
                return None
            return v.isoformat() if hasattr(v, 'isoformat') else str(v)

        try:
            now = utcnow()
            profiles = await asyncio.to_thread(lambda: list(db.collection('profiles').stream()))
            users = len(profiles)
            premium = 0
            for doc in profiles:
                d = doc.to_dict() or {}
                if not d.get('has_premium_ai'):
                    continue
                until = d.get('premium_until')
                if until:
                    try:
                        until_dt = until if hasattr(until, 'tzinfo') else datetime.fromisoformat(str(until).replace('Z', '+00:00'))
                        if until_dt.tzinfo is None and now.tzinfo is not None:
                            until_dt = until_dt.replace(tzinfo=now.tzinfo)
                        if until_dt < now:
                            continue
                    except Exception:
                        pass
                premium += 1

            key_docs = await asyncio.to_thread(lambda: list(db.collection('license_keys').stream()))
            keys = []
            for doc in key_docs:
                d = doc.to_dict() or {}
                keys.append({
                    'key': doc.id,
                    'is_used': bool(d.get('is_used')),
                    'used_by_name': d.get('used_by_name'),
                    'used_by_email': d.get('used_by_email'),
                    'used_at': _iso(d.get('used_at')),
                    'expires_at': _iso(d.get('expires_at')),
                    'duration_label': d.get('duration_label') or ('Sınırsız' if not d.get('duration_months') else f"{d.get('duration_months')} Ay"),
                    'created_at': _iso(d.get('created_at')) or '',
                })
            keys.sort(key=lambda k: k['created_at'], reverse=True)
            used = sum(1 for k in keys if k['is_used'])
            return {
                'generated_at': now.isoformat(),
                'center': bool(os.getenv('LICENSE_CENTER_URL', '').strip()),
                'users': users,
                'premium_active': premium,
                'keys': {'total': len(keys), 'used': used, 'unused': len(keys) - used},
                'recent_keys': keys[:50],
            }
        except Exception as e:
            logger.error(f"Lisans Merkezi özeti hatası: {e}")
            return None

    @staticmethod
    async def get_all_license_keys() -> List[Dict[str, Any]]:
        """Tüm lisans anahtarlarını listeler."""
        try:
            docs = await asyncio.to_thread(lambda: list(db.collection('license_keys').stream()))
            keys = []
            for doc in docs:
                data = doc.to_dict()
                data['id'] = doc.id
                
                # Normalize created_at for sorting
                created_at = data.get('created_at')
                if created_at:
                    if hasattr(created_at, 'isoformat'): # It's a datetime/Timestamp object
                        data['created_at'] = created_at.isoformat()
                    # If it's already a string, keep it
                else:
                    data['created_at'] = ""
                    
                keys.append(data)
            return sorted(keys, key=lambda x: x['created_at'], reverse=True)
        except Exception as e:
            logger.error(f"Lisans listeleme hatası: {e}")
            return None # Return None to indicate actual failure

    @staticmethod
    async def delete_license_key(key: str) -> bool:
        """Kullanılmamış bir lisans anahtarını siler."""
        try:
            ref = db.collection('license_keys').document(key)
            doc = await asyncio.to_thread(ref.get)
            if doc.exists:
                await asyncio.to_thread(ref.delete)
                return True
            return False
        except Exception:
            return False

    @staticmethod
    async def bulk_delete_licenses(keys: List[str]) -> Dict[str, int]:
        """Birden fazla lisans anahtarını siler. Sadece kullanılmamış olanlar silinir."""
        success_count = 0
        error_count = 0
        try:
            for key in keys:
                res = await ProfileService.delete_license_key(key)
                if res:
                    success_count += 1
                else:
                    error_count += 1
            return {"success": success_count, "error": error_count}
        except Exception as e:
            logger.error(f"Bulk delete error: {e}")
            return {"success": success_count, "error": error_count}

    @staticmethod
    async def delete_profile(uid: str) -> bool:
        doc_ref = db.collection('profiles').document(uid)
        exists = await asyncio.to_thread(lambda: doc_ref.get().exists)
        if not exists:
            return False
        await asyncio.to_thread(doc_ref.delete)
        # Firebase Auth hesabını da sil
        try:
            from firebase_admin import auth as firebase_auth
            await asyncio.to_thread(firebase_auth.delete_user, uid)
        except Exception as e:
            logger.warning(f"Firebase Auth kullanıcısı silinemedi (uid={uid}): {e}")
        return True

    @staticmethod
    async def send_notification(token: str, title: str, body: str) -> bool:
        """Sends a push notification using FCM."""
        if not messenger or not token:
            logger.warning("FCM Messenger not initialized or missing token.")
            return False
            
        try:
            message = messaging.Message(
                notification=messaging.Notification(
                    title=title,
                    body=body,
                ),
                token=token,
            )
            response = messenger.send(message)
            logger.info(f"Successfully sent message: {response}")
            return True
        except Exception as e:
            logger.error(f"Error sending push notification: {e}")
            return False
