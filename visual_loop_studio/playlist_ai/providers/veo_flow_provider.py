from __future__ import annotations

import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from auth.local_generation import create_neutral_canvas_image
from auth.veo_flow_auth import (
    VEO_FLOW_MODELS,
    VEO_FLOW_START_URL,
    VeoFlowAccount,
    VeoFlowAccountStore,
    _cookies_target_flow_google_com_only,
    account_uses_saved_profile,
    create_veo_flow_chrome_driver,
    detect_veo_browser,
    inject_veo_flow_cookies,
    parse_veo_flow_cookies,
    profile_has_saved_session,
    wait_for_veo_flow_login,
)
from auth.veo_flow_generation import (
    VEO_LOW_PRIORITY_FALLBACK_MODEL,
    VeoFlowSettings,
    VeoPromptRejectedError,
    VeoQuotaExceededError,
    VeoSessionExpiredError,
    _dismiss_flow_dialogs,
    _has_new_project_button,
    _is_video_item_ready,
    _normalize_media_url,
    _video_item_identifiers,
    _wait_composer_cleared,
    apply_flow_settings,
    attach_flow_reference_image,
    check_flow_page_errors,
    count_flow_failed_cards,
    download_flow_video_1080p,
    ensure_flow_project_workspace,
    ensure_video_1080p,
    fill_flow_prompt,
    has_interactive_captcha_challenge,
    is_lower_priority_veo_model,
    recover_flow_workspace_via_f5,
    snapshot_flow_videos,
    submit_flow_prompt,
)
from playlist_ai.providers.base import CookieExpiredError, IProvider, ProviderError
from utils.paths import CACHE_DIR


def _natural_account_key(account: VeoFlowAccount) -> list[int | str]:
    raw = account.name or account.account_id
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", raw)]


def _map_duration_to_flow(duration_seconds: int) -> str:
    sec = int(duration_seconds or 6)
    if sec <= 4:
        return "4 giây"
    if sec <= 6:
        return "6 giây"
    return "8 giây"


def _map_resolution_to_aspect_ratio(width: int, height: int) -> str:
    return "9:16" if int(height or 0) > int(width or 0) else "16:9"


def _confirm_flow_image_crop_if_needed(driver: Any) -> bool:
    """Click 'Cắt và lưu' / 'Crop and save' if Google Flow opens an image crop dialog after upload."""
    script = """
        const isVis = (el) => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const dialogs = Array.from(document.querySelectorAll('[role="dialog"], .mat-mdc-dialog-container')).filter(isVis);
        for (const dlg of dialogs) {
            const btns = Array.from(dlg.querySelectorAll('button, [role="button"]')).filter(isVis);
            const target = btns.find(b => {
                const txt = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).replace(/\\s+/g, ' ').trim().toLowerCase();
                return (
                    txt.includes('cắt và lưu') ||
                    txt.includes('crop and save') ||
                    txt === 'lưu' ||
                    txt === 'save' ||
                    txt.includes('xác nhận') ||
                    txt.includes('confirm') ||
                    txt.includes('dùng ảnh') ||
                    txt.includes('use image')
                );
            });
            if (target) {
                target.scrollIntoView({block: 'center'});
                target.click();
                return true;
            }
        }
        return false;
    """
    for _ in range(3):
        try:
            if driver.execute_script(script):
                time.sleep(0.8)
                return True
        except Exception:
            return False
        time.sleep(0.4)
    return False


class VeoFlowProvider(IProvider):
    """
    Provider kết nối Google Flow (Veo 3 / Veo 3.1 / Veo 2) cho chức năng Tạo Video Playlist (AI).
    - Dùng chung VeoFlowAccountStore với Veo 3 Flow Studio (Chrome Profile hoặc Cookie).
    - Tự động chọn mode 'frames' (Khung hình) khi có thumbnail YouTube thật và
      'ingredients' (Thành phần / Text-to-Video) khi chạy prompt thủ công.
    - Hỗ trợ tự động chuyển về Veo 3.1 - Lite [Lower Priority] khi hết tín dụng
      và tự động xoay vòng tài khoản Google Flow khả dụng.
    """

    def __init__(
        self,
        model: str = "Veo 3.1 - Lite [Lower Priority]",
        account_id: str = "",
        resolution: str = "1080p",
        headless: bool = False,
        start_url: str = VEO_FLOW_START_URL,
        ffmpeg_path: str = "ffmpeg",
        ffprobe_path: str = "ffprobe",
        store: Optional[VeoFlowAccountStore] = None,
        generation_timeout: float = 900.0,
        download_timeout: float = 240.0,
        max_unusual_retries: int = 3,
    ) -> None:
        self.model = str(model or "").strip() or VEO_FLOW_MODELS[0]
        self.account_id = str(account_id or "").strip()
        self.resolution = "720p" if str(resolution or "1080p").strip().lower() == "720p" else "1080p"
        self.headless = bool(headless)
        self.start_url = str(start_url or VEO_FLOW_START_URL).strip() or VEO_FLOW_START_URL
        self.ffmpeg_path = ffmpeg_path or "ffmpeg"
        self.ffprobe_path = ffprobe_path or "ffprobe"
        self._store = store or VeoFlowAccountStore()
        self.generation_timeout = float(generation_timeout or 900.0)
        self.download_timeout = float(download_timeout or 240.0)
        self.max_unusual_retries = max(1, int(max_unusual_retries or 3))

        self._driver: Any = None
        self._download_dir: Optional[Path] = None
        self._temp_profile_dir: Optional[Path] = None
        self._active_account: Optional[VeoFlowAccount] = None
        self._effective_model: str = self.model
        self._lower_priority_verified: bool = False
        self._lower_priority_fallback_attempted: bool = False
        self._logged_zero_credit_notice: bool = False
        self._applied_settings_key: Optional[tuple[str, str, str, str]] = None

        self._known_video_keys: set[str] = set()
        self._known_failed_cards: int = 0
        self._exhausted_account_ids: set[str] = set()
        self._placeholder_images: set[Path] = set()
        self._batch_started_at: float = 0.0
        self._current_job_id: str = ""
        self._current_job_prompt: str = ""

    @property
    def key(self) -> str:
        return "flow"

    @property
    def display_name(self) -> str:
        return f"Google Flow ({self.model})"

    @property
    def store(self) -> VeoFlowAccountStore:
        return self._store

    def _account_has_credentials(self, account: VeoFlowAccount) -> bool:
        if account_uses_saved_profile(account) and profile_has_saved_session(account.profile_dir):
            return True
        if account.cookies:
            return True
        if account.cookie_raw and parse_veo_flow_cookies(account.cookie_raw):
            return True
        return False

    def _resolve_candidate_accounts(self) -> list[VeoFlowAccount]:
        all_accounts = sorted(self._store.all(), key=_natural_account_key)
        if not all_accounts:
            return []

        if self.account_id:
            pinned = next((a for a in all_accounts if a.account_id == self.account_id), None)
            if pinned is not None:
                return [pinned] if self._account_has_credentials(pinned) else []
            # If the pinned account was deleted from the store, fall back to auto rotation
            self.account_id = ""

        usable = [a for a in all_accounts if self._account_has_credentials(a)]
        enabled_usable = [a for a in usable if a.enabled]
        return enabled_usable or usable

    def check_health(self) -> tuple[bool, str]:
        """Fast local health check without launching a competing browser session."""
        if detect_veo_browser()[1] is None:
            return False, "Không tìm thấy Google Chrome hoặc Microsoft Edge trên máy."

        candidates = self._resolve_candidate_accounts()
        if not candidates:
            if self.account_id:
                return (
                    False,
                    "Tài khoản Google Flow đang chọn chưa đăng nhập hoặc chưa có cookie. "
                    "Hãy bấm 'Mở Chrome ĐN' hoặc 'Dán Cookie'.",
                )
            return (
                False,
                "Chưa có tài khoản Google Flow khả dụng. "
                "Hãy bấm 'Mở Chrome ĐN' hoặc 'Dán Cookie'.",
            )

        return True, f"Sẵn sàng ({len(candidates)} TK Google Flow • Model: {self.model})"

    def update_cookie(self, new_cookie_raw: str, account_name: str = "", email: str = "") -> VeoFlowAccount:
        """Parse and save cookies into the target (or newly imported) Google Flow account."""
        raw = str(new_cookie_raw or "").strip()
        cookies = parse_veo_flow_cookies(raw)
        if not cookies:
            raise ValueError("Không tìm thấy dữ liệu cookie Google Flow hợp lệ trong chuỗi JSON/text.")

        target: Optional[VeoFlowAccount] = None
        if self.account_id:
            target = self._store.get(self.account_id)
        if target is None and self._active_account is not None:
            target = self._store.get(self._active_account.account_id)

        if target is not None:
            target.cookies = cookies
            target.cookie_raw = raw
            target.auth_mode = "cookie"
            target.status = "active"
            target.status_message = "Đã cập nhật cookie mới"
            if email.strip():
                target.email = email.strip()
            self._store.save(target)
            self._exhausted_account_ids.discard(target.account_id)
        else:
            target = self._store.import_from_json(raw, default_name=account_name, default_email=email)
            self.account_id = target.account_id
            self._exhausted_account_ids.discard(target.account_id)

        self._close_driver()
        return target

    def _is_real_reference_image(self, image_path: Optional[Path]) -> bool:
        if not image_path:
            return False
        p = Path(image_path)
        if not p.is_file():
            return False
        try:
            if p.stat().st_size <= 0:
                return False
        except OSError:
            return False
        resolved = p.resolve()
        if resolved in self._placeholder_images:
            return False
        if resolved.parent.name == "playlist_t2i":
            return False
        if resolved.name.endswith("_t2i_placeholder.png"):
            return False
        return True

    def start_batch(self, batch_started_at: float | None = None) -> None:
        self._batch_started_at = float(batch_started_at or time.time())
        self._exhausted_account_ids.clear()
        self._lower_priority_fallback_attempted = False
        self._logged_zero_credit_notice = False
        self._effective_model = self.model
        if self._driver is not None:
            try:
                for base_v in snapshot_flow_videos(self._driver):
                    self._known_video_keys.update(_video_item_identifiers(base_v))
                self._known_failed_cards, _ = count_flow_failed_cards(self._driver)
            except Exception:
                pass

    def start_job(self, job_id: str, prompt: str = "") -> None:
        self._current_job_id = str(job_id or "")
        self._current_job_prompt = str(prompt or "")

    def _close_driver(self) -> None:
        if self._driver is not None:
            try:
                self._driver.quit()
            except Exception:
                pass
            self._driver = None

        if self._download_dir is not None and self._download_dir.exists():
            try:
                shutil.rmtree(self._download_dir, ignore_errors=True)
            except Exception:
                pass
            self._download_dir = None

        if self._temp_profile_dir is not None and self._temp_profile_dir.exists():
            try:
                shutil.rmtree(self._temp_profile_dir, ignore_errors=True)
            except Exception:
                pass
            self._temp_profile_dir = None

        self._active_account = None
        self._applied_settings_key = None
        self._known_video_keys.clear()
        self._known_failed_cards = 0
        self._lower_priority_verified = False
        self._lower_priority_fallback_attempted = False
        self._logged_zero_credit_notice = False

    def close(self) -> None:
        self._close_driver()

    def text_to_image(
        self,
        prompt: str,
        width: int = 1280,
        height: int = 704,
        seed: Optional[int] = None,
        cache_path: Optional[Path] = None,
        progress: Optional[Callable[[int, str], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> Path:
        """Prepare a neutral placeholder image so manual-prompt jobs run in Text-to-Video mode."""
        ok, msg = self.check_health()
        if not ok:
            raise CookieExpiredError(msg)

        if progress:
            progress(20, "Đang chuẩn bị phiên Google Flow (Text-to-Video)...")

        if cache_path is None:
            cache_dir = CACHE_DIR / "playlist_t2i"
            cache_dir.mkdir(parents=True, exist_ok=True)
            dest = cache_dir / f"flow_{int(time.time() * 1000)}_t2i_placeholder.png"
        else:
            dest = Path(cache_path).resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)

        if not dest.is_file():
            create_neutral_canvas_image(width, height, dest)

        self._placeholder_images.add(dest.resolve())

        if progress:
            progress(100, "Sẵn sàng tạo video từ prompt trên Google Flow.")

        return dest

    def _emit_progress(
        self,
        progress: Optional[Callable[[int, str], None]],
        pct: int,
        msg: str,
    ) -> None:
        if progress:
            try:
                progress(pct, msg)
            except Exception:
                pass

    def _mark_account_status(self, account: VeoFlowAccount, status: str, message: str) -> None:
        try:
            self._store.update_status(account.account_id, status, message)
        except Exception:
            pass

    def _open_account_session(
        self,
        account: VeoFlowAccount,
        *,
        progress: Optional[Callable[[int, str], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> Any:
        self._close_driver()
        if cancelled and cancelled():
            raise ProviderError("Tác vụ đã bị dừng bởi người dùng.")

        use_saved_profile = account_uses_saved_profile(account) and profile_has_saved_session(account.profile_dir)
        cookies = account.cookies or (parse_veo_flow_cookies(account.cookie_raw) if account.cookie_raw else [])
        if not use_saved_profile and not cookies:
            raise VeoSessionExpiredError("Tài khoản chưa có phiên Chrome Profile hoặc cookie hợp lệ.")

        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        download_dir = Path(tempfile.mkdtemp(prefix="veo_playlist_dl_", dir=CACHE_DIR))
        self._download_dir = download_dir

        if use_saved_profile:
            worker_profile = Path(account.profile_dir).resolve()
            self._temp_profile_dir = None
        else:
            temp_profile = Path(tempfile.mkdtemp(prefix="veo_playlist_prof_", dir=CACHE_DIR))
            self._temp_profile_dir = temp_profile
            worker_profile = temp_profile

        self._emit_progress(progress, 8, f"Đang mở Chrome cho tài khoản Flow '{account.name}'...")
        driver = create_veo_flow_chrome_driver(
            worker_profile,
            download_dir=download_dir,
            headless=self.headless,
            startup_timeout=90.0,
            log_cb=lambda m: self._emit_progress(progress, 10, m),
            cancel_check=cancelled,
            clean_locks=True,
        )
        driver.set_page_load_timeout(45)

        try:
            if use_saved_profile:
                driver.get(self.start_url)
            else:
                self._emit_progress(progress, 12, f"Đang nạp cookie Google Flow cho '{account.name}'...")
                inject_veo_flow_cookies(driver, cookies, target_url=self.start_url)

            is_ok, detected_email, status_msg = wait_for_veo_flow_login(
                driver,
                timeout=18.0,
                cancel_check=cancelled,
            )
            if (
                not is_ok
                and not (cancelled and cancelled())
                and not use_saved_profile
                and cookies
                and _cookies_target_flow_google_com_only(cookies)
                and "labs.google" in self.start_url.lower()
            ):
                driver.get("https://flow.google.com/")
                is_ok, found_email2, status_msg = wait_for_veo_flow_login(
                    driver,
                    timeout=12.0,
                    cancel_check=cancelled,
                )
                if found_email2:
                    detected_email = found_email2

            if detected_email and not account.email:
                account.email = detected_email
                try:
                    self._store.update_email(account.account_id, detected_email)
                except Exception:
                    pass

            if not is_ok:
                raise VeoSessionExpiredError(status_msg or "Chưa đăng nhập Google Flow.")

            self._emit_progress(progress, 15, f"Đang mở dự án mới trên Google Flow ({account.name})...")
            if not ensure_flow_project_workspace(
                driver,
                start_url=self.start_url,
                create_new_project=True,
                log_cb=lambda m: self._emit_progress(progress, 16, m),
            ):
                raise ProviderError("Không mở được Dự án mới trên Google Flow.")

            self._driver = driver
            self._active_account = account
            self._effective_model = self.model
            self._lower_priority_verified = False
            self._lower_priority_fallback_attempted = False
            self._logged_zero_credit_notice = False
            self._applied_settings_key = None

            self._known_video_keys = set()
            for base_v in snapshot_flow_videos(driver):
                self._known_video_keys.update(_video_item_identifiers(base_v))
            self._known_failed_cards, _ = count_flow_failed_cards(driver)
            return driver
        except Exception:
            try:
                driver.quit()
            except Exception:
                pass
            self._close_driver()
            raise

    def _build_flow_settings(self, model_name: str, mode: str, aspect_ratio: str, duration: str) -> VeoFlowSettings:
        return VeoFlowSettings(
            start_url=self.start_url,
            model=model_name,
            mode=mode,
            aspect_ratio=aspect_ratio,
            duration=duration,
            outputs_per_prompt=1,
            target_resolution=self.resolution,
            ensure_1080p_ffmpeg=(self.resolution == "1080p"),
            max_unusual_retries=self.max_unusual_retries,
            generation_timeout=self.generation_timeout,
            download_timeout=self.download_timeout,
            ffmpeg_path=self.ffmpeg_path,
            ffprobe_path=self.ffprobe_path,
        )

    def _ensure_settings_applied(
        self,
        driver: Any,
        flow_settings: VeoFlowSettings,
        *,
        force: bool = False,
        progress: Optional[Callable[[int, str], None]] = None,
    ) -> dict[str, Any]:
        key = (flow_settings.model, flow_settings.mode, flow_settings.aspect_ratio, flow_settings.duration)
        if not force and self._applied_settings_key == key:
            return {"model": self._effective_model}

        applied = apply_flow_settings(
            driver,
            flow_settings,
            log_cb=lambda m: self._emit_progress(progress, 20, m),
        )
        need_retry = not applied or (
            is_lower_priority_veo_model(flow_settings.model)
            and not is_lower_priority_veo_model(str((applied or {}).get("model") or ""))
        )
        if need_retry:
            time.sleep(1.2)
            applied = apply_flow_settings(
                driver,
                flow_settings,
                log_cb=lambda m: self._emit_progress(progress, 20, m),
            )

        self._lower_priority_verified = is_lower_priority_veo_model(str((applied or {}).get("model") or ""))
        self._applied_settings_key = key
        return applied or {}

    def _try_fallback_to_lower_priority(
        self,
        driver: Any,
        mode: str,
        aspect_ratio: str,
        duration: str,
        reason_msg: str,
        progress: Optional[Callable[[int, str], None]] = None,
    ) -> bool:
        if self._lower_priority_fallback_attempted:
            return False
        self._lower_priority_fallback_attempted = True
        _dismiss_flow_dialogs(driver)
        time.sleep(0.4)
        self._emit_progress(
            progress,
            24,
            f"{reason_msg} — chuyển sang {VEO_LOW_PRIORITY_FALLBACK_MODEL} (0 tín dụng)...",
        )
        fb_settings = self._build_flow_settings(VEO_LOW_PRIORITY_FALLBACK_MODEL, mode, aspect_ratio, duration)
        applied_fb = apply_flow_settings(
            driver,
            fb_settings,
            log_cb=lambda m: self._emit_progress(progress, 24, m),
        )
        chosen_fb = str((applied_fb or {}).get("model") or "")
        if is_lower_priority_veo_model(chosen_fb):
            self._effective_model = VEO_LOW_PRIORITY_FALLBACK_MODEL
            self._lower_priority_verified = True
            self._applied_settings_key = (
                self._effective_model,
                mode,
                aspect_ratio,
                duration,
            )
            return True
        return False

    def _get_next_candidate_account(self) -> Optional[VeoFlowAccount]:
        candidates = self._resolve_candidate_accounts()
        for acc in candidates:
            if acc.account_id not in self._exhausted_account_ids:
                return acc
        return None

    def _run_job_on_driver(
        self,
        driver: Any,
        account: VeoFlowAccount,
        image_path: Optional[Path],
        prompt: str,
        has_ref_image: bool,
        mode: str,
        aspect_ratio: str,
        duration: str,
        final_dest: Path,
        progress: Optional[Callable[[int, str], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> Path:
        unusual_f5_count = 0

        while True:
            if cancelled and cancelled():
                raise ProviderError("Tác vụ đã bị dừng bởi người dùng.")

            model_to_use = self._effective_model or self.model
            flow_settings = self._build_flow_settings(model_to_use, mode, aspect_ratio, duration)

            was_on_dashboard = _has_new_project_button(driver)
            if not ensure_flow_project_workspace(
                driver,
                start_url=self.start_url,
                create_new_project=False,
                log_cb=lambda m: self._emit_progress(progress, 18, m),
            ):
                raise ProviderError("Không tìm thấy khung nhập prompt trên Google Flow.")

            self._ensure_settings_applied(driver, flow_settings, force=was_on_dashboard, progress=progress)

            if has_ref_image and image_path is not None:
                self._emit_progress(progress, 22, f"Đang tải ảnh '{Path(image_path).name}' lên Google Flow...")
                attached = attach_flow_reference_image(
                    driver,
                    Path(image_path),
                    log_cb=lambda m: self._emit_progress(progress, 22, m),
                )
                if attached:
                    _confirm_flow_image_crop_if_needed(driver)
                else:
                    self._ensure_settings_applied(driver, flow_settings, force=True, progress=progress)
                    attached = attach_flow_reference_image(
                        driver,
                        Path(image_path),
                        log_cb=lambda m: self._emit_progress(progress, 22, m),
                    )
                    if attached:
                        _confirm_flow_image_crop_if_needed(driver)
                    else:
                        raise ProviderError(
                            f"Không thể đính kèm ảnh thumbnail '{Path(image_path).name}' lên Google Flow."
                        )

            self._emit_progress(progress, 26, f"Đang gửi prompt lên Google Flow ({self._effective_model})...")
            if not fill_flow_prompt(driver, prompt):
                raise ProviderError("Không thể điền prompt vào ô nhập Google Flow.")
            time.sleep(0.35)
            if not submit_flow_prompt(driver):
                raise ProviderError("Không bấm được nút Tạo/Gửi prompt trên Google Flow.")
            composer_cleared = bool(_wait_composer_cleared(driver, timeout=2.5))

            err_kind, err_msg = check_flow_page_errors(driver, known_failed_cards=self._known_failed_cards)
            if err_kind in ("credits", "credits_dialog"):
                if (
                    err_kind == "credits"
                    and is_lower_priority_veo_model(self._effective_model)
                    and self._lower_priority_verified
                    and composer_cleared
                ):
                    if not self._logged_zero_credit_notice:
                        self._logged_zero_credit_notice = True
                        self._emit_progress(
                            progress,
                            28,
                            f"Tài khoản hết tín dụng nhưng đang chạy {self._effective_model} (0 tín dụng) — tiếp tục.",
                        )
                elif self._try_fallback_to_lower_priority(
                    driver, mode, aspect_ratio, duration, err_msg, progress=progress
                ):
                    continue
                else:
                    raise VeoQuotaExceededError(err_msg)
            elif err_kind == "quota":
                raise VeoQuotaExceededError(err_msg)
            elif err_kind == "session":
                raise VeoSessionExpiredError(err_msg)
            elif err_kind == "policy":
                raise VeoPromptRejectedError(err_msg)
            elif err_kind == "unusual_activity":
                if has_interactive_captcha_challenge(driver):
                    raise VeoSessionExpiredError(
                        "Phát hiện xác minh CAPTCHA tương tác trên Google Flow — dừng tài khoản này để chuyển TK khác."
                    )
                unusual_f5_count += 1
                if unusual_f5_count > self.max_unusual_retries:
                    raise VeoQuotaExceededError(
                        f"Google Flow liên tục báo hoạt động bất thường sau {self.max_unusual_retries} lần F5."
                    )
                time.sleep(min(15.0, 3.0 * unusual_f5_count))
                ok_rec = recover_flow_workspace_via_f5(
                    driver,
                    flow_settings,
                    start_url=self.start_url,
                    log_cb=lambda m: self._emit_progress(progress, 26, m),
                )
                if not ok_rec:
                    raise VeoSessionExpiredError("Không khôi phục được Google Flow sau khi F5.")
                self._known_failed_cards, _ = count_flow_failed_cards(driver)
                continue

            # Poll until a new ready video appears
            start_wait = time.monotonic()
            target_video: Optional[dict[str, Any]] = None
            retry_after_recovery = False

            while time.monotonic() - start_wait < self.generation_timeout:
                if cancelled and cancelled():
                    raise ProviderError("Tác vụ đã bị dừng bởi người dùng.")

                err_kind, err_msg = check_flow_page_errors(driver, known_failed_cards=self._known_failed_cards)
                if err_kind in ("credits", "credits_dialog"):
                    if (
                        err_kind == "credits"
                        and is_lower_priority_veo_model(self._effective_model)
                        and self._lower_priority_verified
                    ):
                        if not self._logged_zero_credit_notice:
                            self._logged_zero_credit_notice = True
                            self._emit_progress(
                                progress,
                                35,
                                f"Tài khoản hết tín dụng nhưng đang chạy {self._effective_model} (0 tín dụng) — tiếp tục chờ.",
                            )
                    elif self._try_fallback_to_lower_priority(
                        driver, mode, aspect_ratio, duration, err_msg, progress=progress
                    ):
                        retry_after_recovery = True
                        break
                    else:
                        raise VeoQuotaExceededError(err_msg)
                elif err_kind == "quota":
                    raise VeoQuotaExceededError(err_msg)
                elif err_kind == "session":
                    raise VeoSessionExpiredError(err_msg)
                elif err_kind == "policy":
                    raise VeoPromptRejectedError(err_msg)
                elif err_kind == "unusual_activity":
                    if has_interactive_captcha_challenge(driver):
                        raise VeoSessionExpiredError(
                            "Phát hiện xác minh CAPTCHA tương tác trên Google Flow — dừng tài khoản này để chuyển TK khác."
                        )
                    unusual_f5_count += 1
                    if unusual_f5_count > self.max_unusual_retries:
                        raise VeoQuotaExceededError(
                            f"Google Flow liên tục báo hoạt động bất thường sau {self.max_unusual_retries} lần F5."
                        )
                    time.sleep(min(15.0, 3.0 * unusual_f5_count))
                    ok_rec = recover_flow_workspace_via_f5(
                        driver,
                        flow_settings,
                        start_url=self.start_url,
                        log_cb=lambda m: self._emit_progress(progress, 30, m),
                    )
                    if not ok_rec:
                        raise VeoSessionExpiredError("Không khôi phục được Google Flow sau khi F5.")
                    self._known_failed_cards, _ = count_flow_failed_cards(driver)
                    retry_after_recovery = True
                    break

                all_videos = snapshot_flow_videos(driver)
                new_ready = [
                    v for v in all_videos
                    if _is_video_item_ready(v) and not (self._known_video_keys & _video_item_identifiers(v))
                ]
                if new_ready:
                    target_video = new_ready[0]
                    self._known_video_keys.update(_video_item_identifiers(target_video))
                    break

                elapsed = int(time.monotonic() - start_wait)
                pct = min(85, int(28 + (elapsed / 120.0) * 57))
                self._emit_progress(
                    progress,
                    pct,
                    f"Google Flow đang tạo video ({self._effective_model}) • {elapsed}s...",
                )
                time.sleep(2.5)

            if retry_after_recovery:
                continue

            if target_video is None:
                raise ProviderError(
                    f"Quá thời gian chờ ({int(self.generation_timeout)}s) nhưng Google Flow chưa xuất video mới."
                )

            self._emit_progress(progress, 88, f"Đang tải video ({self.resolution}) từ Google Flow...")
            dl_dir = self._download_dir
            if dl_dir is None:
                dl_dir = Path(tempfile.mkdtemp(prefix="veo_playlist_dl_", dir=CACHE_DIR))
                self._download_dir = dl_dir

            raw_dl = download_flow_video_1080p(
                driver,
                target_video,
                dl_dir,
                target_resolution=self.resolution,
                timeout=self.download_timeout,
                cancel_check=cancelled,
                log_cb=lambda m: self._emit_progress(progress, 90, m),
            )
            if target_video.get("resolved_src"):
                res_src = str(target_video["resolved_src"]).strip()
                self._known_video_keys.add(res_src)
                self._known_video_keys.add(_normalize_media_url(res_src))

            if self.resolution == "1080p":
                saved_path, _w, _h, _up = ensure_video_1080p(
                    raw_dl,
                    final_dest,
                    aspect_ratio=aspect_ratio,
                    ensure_1080p_ffmpeg=True,
                    ffmpeg_path=self.ffmpeg_path,
                    ffprobe_path=self.ffprobe_path,
                    log_cb=lambda m: self._emit_progress(progress, 95, m),
                )
            else:
                final_dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(raw_dl, final_dest)
                saved_path = final_dest

            try:
                raw_dl.unlink(missing_ok=True)
            except OSError:
                pass

            try:
                fresh_acc = self._store.get(account.account_id)
                if fresh_acc is not None:
                    fresh_acc.tasks_completed += 1
                    self._store.save(fresh_acc)
            except Exception:
                pass

            self._emit_progress(progress, 100, f"Hoàn tất tải video Google Flow: {saved_path.name}")
            return saved_path

    def image_to_video(
        self,
        image_path: Path,
        prompt: str,
        duration_seconds: int = 5,
        width: int = 1280,
        height: int = 704,
        output_path: Optional[Path] = None,
        progress: Optional[Callable[[int, str], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
        **kwargs: Any,
    ) -> Path:
        ok, msg = self.check_health()
        if not ok:
            raise CookieExpiredError(msg)

        final_dest = (
            Path(output_path).resolve()
            if output_path
            else Path(tempfile.mktemp(prefix="flow_out_", suffix=".mp4", dir=CACHE_DIR))
        )
        final_dest.parent.mkdir(parents=True, exist_ok=True)

        has_ref_image = self._is_real_reference_image(image_path)
        mode = "frames" if has_ref_image else "ingredients"
        aspect_ratio = _map_resolution_to_aspect_ratio(width, height)
        duration = _map_duration_to_flow(duration_seconds)

        last_account_error = ""
        while True:
            if cancelled and cancelled():
                raise ProviderError("Tác vụ đã bị dừng bởi người dùng.")

            account = self._active_account
            driver = self._driver
            if (
                account is None
                or driver is None
                or account.account_id in self._exhausted_account_ids
                or (self.account_id and account.account_id != self.account_id)
            ):
                account = self._get_next_candidate_account()
                if account is None:
                    raise CookieExpiredError(
                        last_account_error
                        or "Tất cả tài khoản Google Flow khả dụng đều đã hết phiên hoặc hết hạn mức. "
                        "Hãy đăng nhập lại hoặc dán cookie mới."
                    )
                try:
                    driver = self._open_account_session(account, progress=progress, cancelled=cancelled)
                except (VeoSessionExpiredError, VeoQuotaExceededError) as sess_err:
                    last_account_error = str(sess_err)
                    status_key = "quota" if isinstance(sess_err, VeoQuotaExceededError) else "expired"
                    self._mark_account_status(account, status_key, last_account_error)
                    self._exhausted_account_ids.add(account.account_id)
                    self._close_driver()
                    continue
                except ProviderError:
                    raise
                except Exception as exc:
                    raise ProviderError(f"Không thể khởi tạo phiên Google Flow ({account.name}): {exc}") from exc

            try:
                return self._run_job_on_driver(
                    driver=driver,
                    account=account,
                    image_path=image_path,
                    prompt=prompt,
                    has_ref_image=has_ref_image,
                    mode=mode,
                    aspect_ratio=aspect_ratio,
                    duration=duration,
                    final_dest=final_dest,
                    progress=progress,
                    cancelled=cancelled,
                )
            except VeoQuotaExceededError as q_err:
                last_account_error = str(q_err)
                self._mark_account_status(account, "quota", last_account_error)
                self._exhausted_account_ids.add(account.account_id)
                self._emit_progress(
                    progress,
                    15,
                    f"Tài khoản '{account.name}' hết hạn mức ({last_account_error}) — chuyển tài khoản tiếp theo...",
                )
                self._close_driver()
                continue
            except VeoSessionExpiredError as s_err:
                last_account_error = str(s_err)
                self._mark_account_status(account, "expired", last_account_error)
                self._exhausted_account_ids.add(account.account_id)
                self._emit_progress(
                    progress,
                    15,
                    f"Tài khoản '{account.name}' hết phiên ({last_account_error}) — chuyển tài khoản tiếp theo...",
                )
                self._close_driver()
                continue
            except VeoPromptRejectedError as p_err:
                raise ProviderError(str(p_err)) from p_err
            except ProviderError:
                raise
            except Exception as exc:
                raise ProviderError(f"Lỗi tạo video trên Google Flow ({account.name}): {exc}") from exc
