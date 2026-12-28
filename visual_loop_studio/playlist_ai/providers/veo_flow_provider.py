from __future__ import annotations

import base64
import mimetypes
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

import requests
from PySide6.QtGui import QImage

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
    _click_exact_option,
    _click_menu_option,
    _click_settings_toggle,
    _dismiss_flow_dialogs,
    _dismiss_flow_overlays,
    _has_new_project_button,
    _has_open_menu_overlay,
    _is_settings_popover_open,
    _is_video_item_ready,
    _locate_target_media_element,
    _mark_video_card_downloaded,
    _normalize_media_url,
    _open_settings_popover,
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
    match_model_option_score,
    recover_flow_workspace_via_f5,
    snapshot_flow_videos,
    submit_flow_prompt,
)
from playlist_ai.providers.base import CookieExpiredError, IProvider, ProviderError
from utils.paths import CACHE_DIR


VEO_FLOW_IMAGE_MODELS: tuple[str, ...] = (
    "Nano Banana 3",
    "Nano Banana 2",
    "Nano Banana Pro",
    "Imagen 4",
)
VEO_FLOW_IMAGE_RESOLUTIONS: tuple[str, ...] = ("2K", "1K")
VEO_FLOW_IMAGE_THINKING_LEVELS: tuple[str, ...] = ("Cao", "Trung bình", "Thấp")
DEFAULT_FLOW_IMAGE_REDESIGN_PROMPT = (
    "giảm/tăng 5% màu nền và tăng 5% độ nét cho ảnh\n"
    "thay background và font chữ phù hợp tạo ảnh chuyên nghiệp hơn"
)

# Google Flow DOM selectors (aligned with phoma's verified Flow automation)
_FLOW_PROMPT_BOX_SEL = "flow-prompt-box"
_FLOW_DROP_ZONE_SEL = "flow-prompt-box-drop-zone"
_FLOW_SETTINGS_PANEL_SEL = "flow-prompt-box-settings"
_FLOW_SETTINGS_TRIGGER_SEL = "flow-base-prompt-box button.settings-trigger-button"
_FLOW_PROSEMIRROR_SEL = 'flow-base-prompt-box flow-rich-text-editor .ProseMirror[contenteditable="true"]'
_FLOW_SUBMIT_BTN_SEL = 'flow-base-prompt-box flow-generate-icon-button button[type="submit"]'
_FLOW_MODEL_MENU_ITEM_SEL = '[role="menu"].flow-model-picker-panel button[role="menuitem"]'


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


def _clear_composer_attached_images(driver: Any) -> int:
    """Remove stale attached images/chips strictly inside flow-prompt-box (handles Flow's persistent composer)."""
    script = """
        const isSidebar = el => !!el.closest('aside, nav, header, .settings-content, flow-prompt-box-settings');
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        let container = document.querySelector('flow-prompt-box');
        if (!isVis(container)) {
            const cands = Array.from(document.querySelectorAll('textarea, [contenteditable="true"][role="textbox"], [contenteditable="true"]'))
                .filter(el => {
                    if (isSidebar(el) || !isVis(el)) return false;
                    const ph = ((el.getAttribute('placeholder') || '') + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
                    return !ph.includes('search') && !ph.includes('tìm kiếm');
                });
            const composer = cands[cands.length - 1];
            if (!composer) return 0;
            container = composer.parentElement;
            for (let d = 0; d < 6 && container && !['MAIN', 'BODY', 'HEADER', 'NAV', 'ASIDE'].includes(container.tagName); d++) {
                const imgs = Array.from(container.querySelectorAll('img')).filter(im => isVis(im) && im.getBoundingClientRect().width >= 24);
                const hasSlots = /bắt đầu|kết thúc|start|end/.test((container.innerText || '').toLowerCase());
                if (imgs.length || hasSlots || container.tagName === 'FORM') break;
                container = container.parentElement;
            }
        }
        if (!container) return 0;
        const hasImgs = Array.from(container.querySelectorAll('img')).some(im => {
            if (!isVis(im)) return false;
            const r = im.getBoundingClientRect();
            const alt = (im.getAttribute('alt') || '').toLowerCase();
            return r.width >= 24 && r.height >= 24 && !alt.includes('avatar') && !alt.includes('profile');
        });
        if (!hasImgs) return [];

        const cRect = container.getBoundingClientRect();
        const isExcluded = b => {
            if (b.closest('flow-generate-icon-button') || b.classList.contains('settings-trigger-button')) return true;
            const txt = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '')).replace(/\\s+/g, ' ').trim().toLowerCase();
            if (/(settings|tune|cài đặt|bắt đầu|kết thúc|\\bstart\\b|\\bend\\b|swap|hoán đổi|mute|volume|sound|âm thanh|mic|voice|add|thêm|upload|tải lên|banana|veo|imagen|720p|1080p|giây|\\bx[1-4]\\b)/.test(txt)) return true;
            if (txt === '+') return true;
            return false;
        };
        const iconText = el => Array.from(el.querySelectorAll('mat-icon, .mat-icon, .google-symbols, .material-symbols-outlined, .material-icons'))
            .map(n => (n.innerText || n.textContent || '').trim().toLowerCase())
            .join(' ');
        const matched = Array.from(container.querySelectorAll('button, [role="button"]')).filter(b => {
            if (isSidebar(b) || !isVis(b) || b.disabled || isExcluded(b)) return false;
            const txt = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '') + ' ' + iconText(b)).replace(/\\s+/g, ' ').trim().toLowerCase();
            if (/(close|remove|delete|clear|cancel|xóa|xoá|bỏ|gỡ|×|✕|✖)/.test(txt)) return true;
            // Fallback: unlabeled icon-only top-right close button inside flow-prompt-box
            const r = b.getBoundingClientRect();
            const isSmall = r.width <= 40 && r.height <= 40;
            const isTopRight = r.right >= cRect.right - 56 && r.top <= cRect.top + 56;
            const hasIcon = Boolean(b.querySelector('svg, mat-icon, .mat-icon, .google-symbols'));
            return isSmall && isTopRight && hasIcon && txt.length <= 2;
        });
        return matched;
    """
    try:
        btns = driver.execute_script(script)
        if not isinstance(btns, list) or not btns:
            return 0
        removed = 0
        for btn in btns:
            try:
                btn.click()
                removed += 1
            except Exception:
                try:
                    driver.execute_script("arguments[0].click();", btn)
                    removed += 1
                except Exception:
                    pass
        if removed > 0:
            time.sleep(0.35)
        return removed
    except Exception:
        return 0


def _inspect_composer_upload_state(driver: Any) -> dict[str, Any]:
    """Return loaded image count and whether flow-prompt-box still shows an active upload indicator."""
    script = """
        const isSidebar = el => !!el.closest('aside, nav, header, .settings-content, flow-prompt-box-settings');
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        let container = document.querySelector('flow-prompt-box');
        if (!isVis(container)) {
            const cands = Array.from(document.querySelectorAll('textarea, [contenteditable="true"][role="textbox"], [contenteditable="true"]'))
                .filter(el => {
                    if (isSidebar(el) || !isVis(el)) return false;
                    const ph = ((el.getAttribute('placeholder') || '') + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
                    return !ph.includes('search') && !ph.includes('tìm kiếm');
                });
            const composer = cands[cands.length - 1];
            if (!composer) return { total_imgs: 0, loaded_imgs: 0, uploading: false };
            container = composer.parentElement;
            for (let d = 0; d < 6 && container && !['MAIN', 'BODY', 'HEADER', 'NAV', 'ASIDE'].includes(container.tagName); d++) {
                const imgs = Array.from(container.querySelectorAll('img')).filter(im => isVis(im));
                const hasSlots = /bắt đầu|kết thúc|start|end/.test((container.innerText || '').toLowerCase());
                if (imgs.length || hasSlots || container.tagName === 'FORM') break;
                container = container.parentElement;
            }
        }
        if (!container) return { total_imgs: 0, loaded_imgs: 0, uploading: false };
        const allImgs = Array.from(container.querySelectorAll('img')).filter(im => {
            if (!isVis(im)) return false;
            const r = im.getBoundingClientRect();
            const alt = (im.getAttribute('alt') || '').toLowerCase();
            return r.width >= 24 && r.height >= 24 && !alt.includes('avatar') && !alt.includes('profile');
        });
        const loadedImgs = allImgs.filter(im => im.complete && im.naturalWidth > 0);
        const hasSpinner = Array.from(container.querySelectorAll('mat-spinner, mat-progress-spinner, mat-progress-bar, [role="progressbar"], .loading, .spinner'))
            .some(isVis);
        const boxText = (container.innerText || '').replace(/\\s+/g, ' ').trim();
        const hasPercent = /\\b\\d{1,3}\\s*%/.test(boxText);
        const submitBtn = container.querySelector('flow-generate-icon-button button[type="submit"]');
        const submitDisabled = submitBtn ? Boolean(submitBtn.disabled || submitBtn.getAttribute('aria-disabled') === 'true') : false;
        return {
            total_imgs: allImgs.length,
            loaded_imgs: loadedImgs.length,
            uploading: Boolean(hasSpinner || hasPercent),
            submit_disabled: submitDisabled,
        };
    """
    try:
        data = driver.execute_script(script)
        if isinstance(data, dict):
            return {
                "total_imgs": max(0, int(data.get("total_imgs") or 0)),
                "loaded_imgs": max(0, int(data.get("loaded_imgs") or 0)),
                "uploading": bool(data.get("uploading")),
                "submit_disabled": bool(data.get("submit_disabled")),
            }
    except Exception:
        pass
    return {"total_imgs": 0, "loaded_imgs": 0, "uploading": False, "submit_disabled": False}


def _count_composer_attached_images(driver: Any) -> int:
    """Count visible loaded attached reference images inside flow-prompt-box."""
    return int(_inspect_composer_upload_state(driver).get("loaded_imgs") or 0)


def _wait_flow_prompt_box_upload_complete(
    driver: Any,
    before_img_count: int,
    timeout: float = 35.0,
) -> bool:
    """Wait until flow-prompt-box shows a loaded reference image (> before_img_count) and upload finishes."""
    deadline = time.monotonic() + max(1.0, float(timeout))
    chip_seen_at: Optional[float] = None
    while time.monotonic() < deadline:
        _confirm_flow_image_crop_if_needed(driver)
        state = _inspect_composer_upload_state(driver)
        loaded_imgs = int(state.get("loaded_imgs") or 0)
        uploading = bool(state.get("uploading"))

        if loaded_imgs > before_img_count:
            if not uploading:
                time.sleep(0.4)
                return True
            if chip_seen_at is None:
                chip_seen_at = time.monotonic()
            elif time.monotonic() - chip_seen_at >= 10.0:
                return True
        time.sleep(0.45)
    return False


def _wait_composer_image_attached(driver: Any, baseline_count: int, timeout: float = 8.0) -> bool:
    return _wait_flow_prompt_box_upload_complete(driver, baseline_count, timeout=timeout)


def _drop_image_onto_flow_prompt_box(
    driver: Any,
    image_path: Path,
    log_cb: Optional[Callable[[str], None]] = None,
    *,
    target_slot: str = "prompt_box",
) -> tuple[str, bool]:
    """
    Upload image via CDP Input.dispatchDragEvent directly onto flow-prompt-box
    (or onto the 'Kết thúc' end-frame slot when target_slot='end_frame').

    Returns (status, dispatched):
      - ("dropped", True): drop event was dispatched — caller MUST NOT upload a duplicate copy.
      - ("no_drop_zone", False): dragEnter did not trigger drop zone — no upload sent.
      - ("no_cdp", False): driver does not support execute_cdp_cmd — no upload sent.
      - ("no_box", False): target container not found — no upload sent.
    """
    log_cb = log_cb or (lambda _m: None)
    if not hasattr(driver, "execute_cdp_cmd"):
        return "no_cdp", False

    img = Path(image_path).resolve()
    rect_js = """
        const targetSlot = String(arguments[0] || 'prompt_box');
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const isSidebar = el => !!el.closest('aside, nav, header, .settings-content, flow-prompt-box-settings');
        let box = document.querySelector('flow-prompt-box');
        if (!isVis(box)) {
            const cands = Array.from(document.querySelectorAll('flow-base-prompt-box, textarea, [contenteditable="true"]'))
                .filter(el => !isSidebar(el) && isVis(el));
            box = cands[cands.length - 1] || null;
        }
        let targetEl = null;
        if (targetSlot === 'end_frame' && box) {
            const btns = Array.from(box.querySelectorAll('button, [role="button"]')).filter(isVis);
            targetEl = btns.find(b => {
                const t = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || ''))
                    .replace(/\\s+/g, ' ').trim().toLowerCase();
                if (/bắt đầu|\\bstart\\b|first frame/.test(t)) return false;
                return /(kết thúc|\\bend\\b|last frame|final frame)/.test(t);
            }) || null;
        }
        const finalTarget = targetEl || box;
        if (!finalTarget) return null;
        finalTarget.scrollIntoView({block: 'center'});
        const r = finalTarget.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return null;
        return { x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
    """
    try:
        box = driver.execute_script(rect_js, target_slot)
    except Exception:
        return "no_box", False

    if not isinstance(box, dict) or box.get("x") is None or box.get("y") is None:
        return "no_box", False

    cx = int(box["x"])
    cy = int(box["y"])
    drag_data = {"items": [], "files": [str(img)], "dragOperationsMask": 1}

    try:
        driver.execute_cdp_cmd(
            "Input.dispatchDragEvent",
            {"type": "dragEnter", "x": cx, "y": cy, "data": drag_data},
        )
    except Exception as exc:
        log_cb(f"⚠ CDP dragEnter lỗi: {exc}")
        return "no_cdp", False

    drop_zone_appeared = False
    dz_deadline = time.monotonic() + 5.0
    while time.monotonic() < dz_deadline:
        try:
            has_dz = bool(
                driver.execute_script(
                    "return Boolean(document.querySelector(arguments[0]));",
                    _FLOW_DROP_ZONE_SEL,
                )
            )
            if has_dz:
                drop_zone_appeared = True
                break
        except Exception:
            break
        time.sleep(0.15)

    if not drop_zone_appeared:
        try:
            driver.execute_cdp_cmd(
                "Input.dispatchDragEvent",
                {"type": "dragCancel", "x": cx, "y": cy, "data": drag_data},
            )
        except Exception:
            pass
        return "no_drop_zone", False

    try:
        driver.execute_cdp_cmd(
            "Input.dispatchDragEvent",
            {"type": "dragOver", "x": cx, "y": cy, "data": drag_data},
        )
        driver.execute_cdp_cmd(
            "Input.dispatchDragEvent",
            {"type": "drop", "x": cx, "y": cy, "data": drag_data},
        )
    except Exception as exc:
        log_cb(f"⚠ CDP drop lỗi: {exc}")
        return "dropped", True

    slot_lbl = "Kết thúc" if target_slot == "end_frame" else "flow-prompt-box"
    log_cb(f"📤 Đã thả ảnh vào {slot_lbl} (CDP drop): {img.name}")
    return "dropped", True


def _find_image_file_inputs(driver: Any) -> list[Any]:
    """Return all <input type='file'> elements that accept images (overlay/dialog prioritized)."""
    try:
        from selenium.webdriver.common.by import By

        prioritized: list[Any] = []
        seen_ids: set[str] = set()
        for sel in (
            ".cdk-overlay-container input[type='file']",
            "[role='dialog'] input[type='file']",
            "input[type='file']",
        ):
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                eid = getattr(el, "id", None) or repr(el)
                if eid in seen_ids:
                    continue
                seen_ids.add(eid)
                try:
                    accept = str(el.get_attribute("accept") or "").casefold()
                except Exception:
                    accept = ""
                if accept and "image" not in accept and not any(
                    ext in accept for ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", "*")
                ):
                    continue
                prioritized.append(el)
        return prioritized
    except Exception:
        return []


def _install_file_input_interceptor(driver: Any) -> bool:
    script = """
        window.__vlsCapturedFileInput = null;
        if (!window.__vlsOrigInputClick) {
            window.__vlsOrigInputClick = HTMLInputElement.prototype.click;
        }
        HTMLInputElement.prototype.click = function() {
            if (this && String(this.type || '').toLowerCase() === 'file') {
                window.__vlsCapturedFileInput = this;
                if (!this.isConnected && document.body) {
                    this.style.display = 'none';
                    document.body.appendChild(this);
                }
                return;
            }
            return window.__vlsOrigInputClick.apply(this, arguments);
        };
        return true;
    """
    try:
        return bool(driver.execute_script(script))
    except Exception:
        return False


def _restore_file_input_interceptor(driver: Any) -> None:
    script = """
        if (window.__vlsOrigInputClick) {
            HTMLInputElement.prototype.click = window.__vlsOrigInputClick;
        }
    """
    try:
        driver.execute_script(script)
    except Exception:
        pass


def _get_captured_file_input(driver: Any) -> Any:
    try:
        el = driver.execute_script("return window.__vlsCapturedFileInput || null;")
        return el if el is not None and hasattr(el, "send_keys") else None
    except Exception:
        return None


def _click_composer_image_slot(driver: Any, mode: str) -> str:
    """Click 'Bắt đầu' (for video frames mode) or '+'/'Add' (for image redesign mode) in composer."""
    script = """
        const mode = String(arguments[0] || 'frames').toLowerCase();
        const isSidebar = el => !!el.closest('aside, nav, header, .settings-content');
        const isVis = el => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const stripIcons = el => {
            try {
                const clone = el.cloneNode(true);
                clone.querySelectorAll('mat-icon, .mat-icon, .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols, svg').forEach(n => n.remove());
                return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            } catch (e) {
                return (el.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            }
        };
        const iconText = el => Array.from(el.querySelectorAll('mat-icon, .mat-icon, .google-symbols'))
            .map(n => (n.innerText || n.textContent || '').trim().toLowerCase())
            .join(' ');
        const fullLabel = el => {
            const t = stripIcons(el);
            const aria = (el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            const title = (el.getAttribute('title') || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            return { t, aria, title, icon: iconText(el), all: (t + ' ' + aria + ' ' + title).trim() };
        };
        const cands = Array.from(document.querySelectorAll('textarea, [contenteditable="true"][role="textbox"], [contenteditable="true"]'))
            .filter(el => {
                if (isSidebar(el) || !isVis(el)) return false;
                const ph = ((el.getAttribute('placeholder') || '') + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
                return !ph.includes('search') && !ph.includes('tìm kiếm');
            });
        const composer = cands[cands.length - 1];
        const scopes = [];
        if (composer) {
            let p = composer.parentElement;
            for (let d = 0; d < 6 && p && !['MAIN', 'BODY', 'HEADER', 'NAV', 'ASIDE'].includes(p.tagName); d++) {
                scopes.push(p);
                p = p.parentElement;
            }
        }
        scopes.push(document.querySelector('main') || document.body);

        for (const root of scopes) {
            if (!root) continue;
            const btns = Array.from(root.querySelectorAll('button, [role="button"], [tabindex="0"]')).filter(b => {
                if (isSidebar(b) || !isVis(b) || b === composer) return false;
                const r = b.getBoundingClientRect();
                if (root === document.querySelector('main') || root === document.body) {
                    if (r.top < (window.innerHeight || 800) * 0.45) return false;
                }
                return true;
            });

            if (mode === 'frames') {
                const startBtn = btns.find(b => {
                    const info = fullLabel(b);
                    if (/kết thúc|\\bend\\b|last frame/.test(info.all)) return false;
                    return (
                        info.t === 'bắt đầu' ||
                        info.t === 'start' ||
                        info.t === 'first frame' ||
                        info.t === 'khung hình đầu' ||
                        info.all.includes('khung hình bắt đầu') ||
                        info.all.includes('starting frame') ||
                        info.all.includes('first frame') ||
                        /^bắt đầu\\b/.test(info.all) ||
                        /^start\\b/.test(info.all)
                    );
                });
                if (startBtn) {
                    startBtn.scrollIntoView({block: 'center'});
                    startBtn.click();
                    return fullLabel(startBtn).t || 'bắt đầu';
                }
            } else {
                const rejected = /\\b(settings|tune|cài đặt|mute|volume|sound|âm thanh|mic|voice|send|submit|gửi|arrow_forward|video|hình ảnh|720p|1080p|giây|sec|banana|veo|imagen)\\b/;
                const addBtn = btns.find(b => {
                    const info = fullLabel(b);
                    if (rejected.test(info.all) || /\\bx[1-4]\\b/.test(info.t)) return false;
                    return (
                        info.t === '+' ||
                        info.t === 'thêm' ||
                        info.t === 'add' ||
                        info.all.includes('thêm hình ảnh') ||
                        info.all.includes('add image') ||
                        info.all.includes('upload') ||
                        info.all.includes('tải lên') ||
                        info.all.includes('thêm nội dung') ||
                        info.all.includes('add media') ||
                        info.icon.includes('add_photo_alternate') ||
                        info.icon.includes('upload') ||
                        info.icon === 'add' ||
                        info.icon === 'add_circle'
                    );
                });
                if (addBtn) {
                    addBtn.scrollIntoView({block: 'center'});
                    addBtn.click();
                    return fullLabel(addBtn).t || fullLabel(addBtn).icon || 'add';
                }
            }
        }
        return '';
    """
    try:
        return str(driver.execute_script(script, mode) or "")
    except Exception:
        return ""


def _click_upload_option_in_overlay(driver: Any) -> str:
    """Click 'Tải hình ảnh lên' / 'Upload image' inside an open Flow popover/dialog."""
    script = """
        const isVis = el => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const cleanText = el => {
            try {
                const clone = el.cloneNode(true);
                clone.querySelectorAll('mat-icon, .mat-icon, .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols, svg').forEach(n => n.remove());
                return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            } catch (e) {
                return (el.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            }
        };
        const iconText = el => Array.from(el.querySelectorAll('mat-icon, .mat-icon, .google-symbols'))
            .map(n => (n.innerText || n.textContent || '').trim().toLowerCase())
            .join(' ');
        const roots = Array.from(document.querySelectorAll('.cdk-overlay-container, [role="dialog"], .mat-mdc-dialog-container, [role="menu"]')).filter(isVis);
        const candidates = [];
        for (const root of roots) {
            candidates.push(...Array.from(root.querySelectorAll('button, [role="menuitem"], [role="button"], label')).filter(isVis));
        }
        const phrases = [
            'tải hình ảnh lên',
            'tải ảnh lên',
            'tải lên từ thiết bị',
            'tải tệp lên',
            'tải lên',
            'upload image',
            'upload from device',
            'upload from computer',
            'upload media',
            'upload'
        ];
        for (const ph of phrases) {
            const found = candidates.find(el => {
                const t = cleanText(el);
                const aria = (el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                return t === ph || aria === ph || t.includes(ph) || aria.includes(ph);
            });
            if (found) {
                found.scrollIntoView({block: 'center'});
                found.click();
                return cleanText(found) || ph;
            }
        }
        const byIcon = candidates.find(el => {
            const ic = iconText(el);
            return ic.includes('cloud_upload') || ic.includes('add_photo_alternate') || ic.includes('upload');
        });
        if (byIcon) {
            byIcon.scrollIntoView({block: 'center'});
            byIcon.click();
            return cleanText(byIcon) || 'upload_icon';
        }
        return '';
    """
    try:
        return str(driver.execute_script(script) or "")
    except Exception:
        return ""


def _attach_via_datatransfer(driver: Any, image_path: Path) -> bool:
    """Fallback HTML5 DataTransfer paste & drop onto composer / drop zone."""
    try:
        raw = image_path.read_bytes()
        b64 = base64.b64encode(raw).decode("ascii")
        mime = mimetypes.guess_type(str(image_path))[0] or "image/png"
    except Exception:
        return False

    script = """
        const b64 = arguments[0];
        const filename = arguments[1];
        const mime = arguments[2];
        const bin = atob(b64);
        const bytes = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
        const file = new File([bytes], filename, { type: mime });
        const dt = new DataTransfer();
        dt.items.add(file);

        const isSidebar = el => !!el.closest('aside, nav, header, .settings-content');
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const cands = Array.from(document.querySelectorAll('textarea, [contenteditable="true"][role="textbox"], [contenteditable="true"]'))
            .filter(el => !isSidebar(el) && isVis(el));
        const composer = cands[cands.length - 1];
        if (composer) {
            try {
                composer.focus();
                composer.dispatchEvent(new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: dt }));
            } catch (e) {}
        }
        const targets = [];
        const startBtn = Array.from(document.querySelectorAll('button, [role="button"]')).find(b => {
            if (isSidebar(b) || !isVis(b)) return false;
            const t = (b.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            return t === 'bắt đầu' || t === 'start' || t === 'first frame';
        });
        if (startBtn) targets.push(startBtn);
        if (composer && composer.parentElement) targets.push(composer.parentElement);
        const mainEl = document.querySelector('main');
        if (mainEl) targets.push(mainEl);

        for (const t of targets) {
            for (const evType of ['dragenter', 'dragover', 'drop']) {
                try {
                    t.dispatchEvent(new DragEvent(evType, { bubbles: true, cancelable: true, dataTransfer: dt }));
                } catch (e) {}
            }
        }
        return targets.length > 0 || Boolean(composer);
    """
    try:
        return bool(driver.execute_script(script, b64, image_path.name, mime))
    except Exception:
        return False


def _has_empty_end_frame_slot(driver: Any) -> bool:
    """Return True if flow-prompt-box shows a visible empty 'Kết thúc' / 'End' frame slot (no <img> inside)."""
    script = """
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const isSidebar = el => !!el.closest('aside, nav, header, .settings-content, flow-prompt-box-settings');
        let root = document.querySelector('flow-prompt-box');
        if (!isVis(root)) {
            root = Array.from(document.querySelectorAll('flow-base-prompt-box')).find(isVis) || document.querySelector('main') || document.body;
        }
        if (!root) return false;
        const btns = Array.from(root.querySelectorAll('button, [role="button"]')).filter(b => isVis(b) && !isSidebar(b));
        return btns.some(b => {
            const t = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || ''))
                .replace(/\\s+/g, ' ').trim().toLowerCase();
            if (/bắt đầu|\\bstart\\b|first frame|swap|hoán đổi|đổi chỗ/.test(t)) return false;
            if (!/(kết thúc|\\bend\\b|last frame|final frame)/.test(t)) return false;
            const imgs = Array.from(b.querySelectorAll('img')).filter(im => isVis(im) && im.getBoundingClientRect().width >= 20);
            return imgs.length === 0;
        });
    """
    try:
        return bool(driver.execute_script(script))
    except Exception:
        return False


def _click_composer_end_frame_slot(driver: Any) -> bool:
    """Locate and click the empty 'Kết thúc' / 'End' / 'Last frame' slot inside flow-prompt-box."""
    script = """
        const isVis = el => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const isSidebar = el => !!el.closest('aside, nav, header, .settings-content, flow-prompt-box-settings');
        let root = document.querySelector('flow-prompt-box');
        if (!isVis(root)) {
            root = Array.from(document.querySelectorAll('flow-base-prompt-box')).find(isVis) || document.querySelector('main') || document.body;
        }
        if (!root) return null;
        const btns = Array.from(root.querySelectorAll('button, [role="button"]')).filter(b => isVis(b) && !isSidebar(b));
        const target = btns.find(b => {
            const t = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || ''))
                .replace(/\\s+/g, ' ').trim().toLowerCase();
            if (/bắt đầu|\\bstart\\b|first frame|swap|hoán đổi|đổi chỗ/.test(t)) return false;
            if (!/(kết thúc|\\bend\\b|last frame|final frame)/.test(t)) return false;
            const imgs = Array.from(b.querySelectorAll('img')).filter(im => isVis(im) && im.getBoundingClientRect().width >= 20);
            return imgs.length === 0;
        }) || null;
        if (!target) return null;
        target.scrollIntoView({block: 'center'});
        return target;
    """
    try:
        el = driver.execute_script(script)
    except Exception:
        el = None
    if el is None:
        return False
    try:
        el.click()
        return True
    except Exception:
        pass
    try:
        driver.execute_script("arguments[0].click();", el)
        return True
    except Exception:
        return False


def _click_add_to_prompt_in_modal(driver: Any) -> bool:
    """Click the white 'Thêm vào câu lệnh' / 'Add to prompt' button inside Flow's frame picker modal."""
    script = """
        const isVis = el => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const dialogs = Array.from(document.querySelectorAll('[role="dialog"], .mat-mdc-dialog-container, .cdk-overlay-pane')).filter(isVis);
        for (const dlg of dialogs) {
            const btns = Array.from(dlg.querySelectorAll('button, [role="button"]')).filter(isVis);
            const target = btns.find(b => {
                const t = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).replace(/\\s+/g, ' ').trim().toLowerCase();
                return (
                    t.includes('thêm vào câu lệnh') ||
                    t.includes('add to prompt') ||
                    t.includes('dùng làm khung') ||
                    t.includes('use as frame')
                );
            });
            if (target) {
                target.scrollIntoView({block: 'center'});
                return target;
            }
        }
        return null;
    """
    try:
        target = driver.execute_script(script)
    except Exception:
        return False
    if target is None:
        return False
    try:
        target.click()
        return True
    except Exception:
        pass
    try:
        driver.execute_script("arguments[0].click();", target)
        return True
    except Exception:
        return False


def _wait_modal_top_item_ready_and_select(
    driver: Any,
    timeout: float = 30.0,
    preferred_name: str = "",
) -> bool:
    """Wait until a loaded image row in 'Chọn một hình ảnh khung' is ready (preferring preferred_name[:20]) and select it."""
    needle = str(preferred_name or "").strip().lower()[:20]
    script = """
        const needle = String(arguments[0] || '').trim().toLowerCase();
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const dialogs = Array.from(document.querySelectorAll('[role="dialog"], .mat-mdc-dialog-container, .cdk-overlay-pane')).filter(isVis);
        for (const dlg of dialogs) {
            const txt = (dlg.innerText || '').toLowerCase();
            if (!txt.includes('chọn một hình ảnh khung') && !txt.includes('thêm vào câu lệnh') && !txt.includes('select a frame') && !txt.includes('add to prompt')) {
                continue;
            }
            const rows = Array.from(dlg.querySelectorAll('[role="option"], [role="listitem"], li, button')).filter(el => {
                if (!isVis(el) || el.closest('header, nav')) return false;
                const rt = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '')).replace(/\\s+/g, ' ').trim().toLowerCase();
                if (/(tải nội dung|tải lên|upload|thêm vào câu lệnh|add to prompt|dùng làm khung|use as frame|đóng|close|hủy|cancel)/.test(rt)) {
                    return false;
                }
                const im = el.querySelector('img');
                return Boolean(im && isVis(im));
            });
            if (!rows.length) return { status: 'waiting' };
            const isLoaded = (row) => {
                const im = row.querySelector('img');
                const rowText = (row.innerText || '').replace(/\\s+/g, ' ').trim();
                const hasSpinner = Array.from(row.querySelectorAll('mat-spinner, mat-progress-spinner, [role="progressbar"]')).some(isVis);
                return Boolean(im && im.complete && im.naturalWidth > 0 && !hasSpinner && !/\\b\\d{1,3}\\s*%/.test(rowText));
            };
            const loadedRows = rows.filter(isLoaded);
            if (!loadedRows.length) return { status: 'uploading' };
            let chosen = null;
            if (needle) {
                chosen = loadedRows.find(r => (r.innerText || r.textContent || '').toLowerCase().includes(needle)) || null;
            }
            if (!chosen) chosen = loadedRows[0];
            const selected = chosen.getAttribute('aria-selected') === 'true' || chosen.classList.contains('selected') || chosen.classList.contains('active');
            return { status: 'ready', el: chosen, selected: Boolean(selected) };
        }
        return { status: 'no_modal' };
    """
    deadline = time.monotonic() + max(1.0, float(timeout))
    while time.monotonic() < deadline:
        try:
            res = driver.execute_script(script, needle)
        except Exception:
            return False
        st = str((res or {}).get("status") or "no_modal") if isinstance(res, dict) else str(res or "no_modal")
        if st == "ready":
            if isinstance(res, dict) and not res.get("selected") and res.get("el") is not None:
                el = res["el"]
                try:
                    el.click()
                except Exception:
                    try:
                        driver.execute_script("arguments[0].click();", el)
                    except Exception:
                        pass
            time.sleep(0.35)
            return True
        if st == "no_modal":
            return False
        time.sleep(0.5)
    return False


def _attach_end_frame_to_flow_composer(
    driver: Any,
    image_path: Path,
    log_cb: Optional[Callable[[str], None]] = None,
) -> bool:
    """
    Attach the same redesigned image to the 'Kết thúc' (End frame) slot in Video 'frames' mode:
      1. Primary (zero duplicate upload): click 'Kết thúc' -> pick existing image from modal -> click 'Thêm vào câu lệnh'.
      2. Fallback (only if modal didn't fill 'Kết thúc'): dismiss overlays -> ONE CDP drop targeting 'end_frame'.
    """
    log_cb = log_cb or (lambda _m: None)
    if not _has_empty_end_frame_slot(driver):
        return True

    img = Path(image_path).resolve()
    before_count = _count_composer_attached_images(driver)

    def _wait_end_attached(timeout: float) -> bool:
        deadline = time.monotonic() + max(1.0, float(timeout))
        while time.monotonic() < deadline:
            if _count_composer_attached_images(driver) > before_count or not _has_empty_end_frame_slot(driver):
                time.sleep(0.35)
                return True
            time.sleep(0.35)
        return False

    # Primary: pick already-uploaded image from the 'Kết thúc' modal (no duplicate upload)
    if _click_composer_end_frame_slot(driver):
        time.sleep(0.5)
        if _wait_modal_top_item_ready_and_select(driver, timeout=12.0, preferred_name=img.stem):
            if _click_add_to_prompt_in_modal(driver):
                if _wait_end_attached(10.0):
                    log_cb(f"🖼 Đã gắn ảnh vào khung 'Kết thúc' (từ thư viện dự án): {img.name}")
                    return True

    # Fallback: close modal and try ONE CDP drop targeting the 'Kết thúc' slot
    _dismiss_flow_overlays(driver)
    time.sleep(0.3)
    if not _has_empty_end_frame_slot(driver):
        return True

    _status, dispatched = _drop_image_onto_flow_prompt_box(
        driver,
        img,
        log_cb=log_cb,
        target_slot="end_frame",
    )
    if dispatched:
        deadline = time.monotonic() + 35.0
        chip_seen_at: Optional[float] = None
        while time.monotonic() < deadline:
            state = _inspect_composer_upload_state(driver)
            loaded = int(state.get("loaded_imgs") or 0)
            uploading = bool(state.get("uploading"))
            if loaded > before_count or not _has_empty_end_frame_slot(driver):
                if not uploading:
                    log_cb(f"🖼 Đã thả ảnh vào khung 'Kết thúc' (CDP drop): {img.name}")
                    time.sleep(0.35)
                    return True
                if chip_seen_at is None:
                    chip_seen_at = time.monotonic()
                elif time.monotonic() - chip_seen_at >= 10.0:
                    return True
            time.sleep(0.45)
        log_cb(f"⚠ Đã thả ảnh '{img.name}' vào khung 'Kết thúc' nhưng quá thời gian chờ hoàn tất (không gửi trùng).")
        return False

    return False


def _attach_via_frames_modal_once(
    driver: Any,
    img: Path,
    baseline_count: int,
    log_cb: Optional[Callable[[str], None]] = None,
) -> bool:
    """
    Controlled single-upload fallback for mode='frames' ONLY when CDP dragEnter did not show a drop zone:
    Open 'Bắt đầu' -> upload ONCE via intercepted file input -> wait for top item ready -> click 'Thêm vào câu lệnh'.
    """
    log_cb = log_cb or (lambda _m: None)
    slot_clicked = _click_composer_image_slot(driver, "frames")
    if not slot_clicked:
        return False

    time.sleep(0.5)
    uploaded = False
    _install_file_input_interceptor(driver)
    try:
        upload_clicked = _click_upload_option_in_overlay(driver)
        if upload_clicked:
            time.sleep(0.45)
        file_el = _get_captured_file_input(driver)
        if file_el is None:
            inputs = _find_image_file_inputs(driver)
            file_el = inputs[0] if inputs else None
        if file_el is None:
            return False
        try:
            file_el.send_keys(str(img))
            uploaded = True
        except Exception:
            return False
    finally:
        _restore_file_input_interceptor(driver)

    if not uploaded:
        return False

    if not _wait_modal_top_item_ready_and_select(driver, timeout=30.0, preferred_name=img.stem):
        # Modal may have auto-attached directly without waiting on the list
        return _wait_flow_prompt_box_upload_complete(driver, baseline_count, timeout=15.0)

    if _click_add_to_prompt_in_modal(driver):
        log_cb(f"🖼 Đã xác nhận 'Thêm vào câu lệnh' cho ảnh: {img.name}")
        return _wait_flow_prompt_box_upload_complete(driver, baseline_count, timeout=15.0)

    return False


def _attach_image_to_flow_composer(
    driver: Any,
    image_path: Path,
    *,
    mode: str = "frames",
    include_end_frame: bool = True,
    log_cb: Optional[Callable[[str], None]] = None,
) -> bool:
    """
    Single-upload image attachment for Google Flow (phoma workflow):
      1. Primary (both 'image' & 'frames'): CDP Input.dispatchDragEvent directly onto flow-prompt-box.
         If 'drop' was dispatched, ONLY wait up to 35s for upload completion — NEVER re-upload duplicates.
      2. Controlled fallback ONLY when dragEnter did NOT produce flow-prompt-box-drop-zone (nothing uploaded):
         - For mode='frames': open 'Bắt đầu' modal, upload ONCE, wait for item ready, click 'Thêm vào câu lệnh'.
         - For mode='image' when CDP is unavailable: single HTML5 DataTransfer fallback.
      3. In mode='frames' with include_end_frame=True: also attach the same image to the 'Kết thúc' slot
         so the generated video forms a seamless loop.
    """
    log_cb = log_cb or (lambda _m: None)
    img = Path(image_path).resolve()
    if not img.is_file():
        return False

    _clear_composer_attached_images(driver)
    baseline_count = _count_composer_attached_images(driver)

    start_attached = False
    status, dispatched = _drop_image_onto_flow_prompt_box(driver, img, log_cb=log_cb)
    if dispatched:
        ok = _wait_flow_prompt_box_upload_complete(driver, baseline_count, timeout=35.0)
        if ok:
            log_cb(f"🖼 Ảnh đã tải xong lên flow-prompt-box: {img.name}")
            start_attached = True
        else:
            log_cb(f"⚠ Đã thả ảnh '{img.name}' nhưng quá thời gian chờ hoàn tất tải lên (không gửi trùng).")
            return False
    elif mode == "frames":
        log_cb(f"ℹ Không thấy drop zone CDP ({status}) — thử đính kèm 1 lần qua khung 'Bắt đầu'...")
        if _attach_via_frames_modal_once(driver, img, baseline_count, log_cb=log_cb):
            start_attached = True
        else:
            _dismiss_flow_overlays(driver)
            return False
    elif status == "no_cdp":
        if _attach_via_datatransfer(driver, img):
            if _wait_flow_prompt_box_upload_complete(driver, baseline_count, timeout=20.0):
                log_cb(f"🖼 Đã đính kèm ảnh (DataTransfer): {img.name}")
                start_attached = True
    else:
        log_cb(f"⚠ Không tìm thấy vùng thả ảnh '{_FLOW_DROP_ZONE_SEL}' ({status}) cho chế độ {mode}.")
        return False

    if not start_attached:
        return False

    if mode == "frames" and include_end_frame:
        end_ok = _attach_end_frame_to_flow_composer(driver, img, log_cb=log_cb)
        if not end_ok and _has_empty_end_frame_slot(driver):
            log_cb(f"⚠ Không gắn được ảnh vào khung 'Kết thúc': {img.name}")
            return False

    return True


def _is_flow_settings_panel_open(driver: Any) -> bool:
    script = """
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const phomaPanel = document.querySelector('flow-prompt-box-settings flow-toggles button[role="radio"]');
        if (isVis(phomaPanel)) return true;
        return Array.from(document.querySelectorAll('flow-prompt-box-settings, .settings-content')).some(isVis);
    """
    try:
        if bool(driver.execute_script(script)):
            return True
    except Exception:
        pass
    return _is_settings_popover_open(driver)


def _open_flow_settings_panel(driver: Any) -> bool:
    if _is_flow_settings_panel_open(driver):
        return True
    find_btn_js = """
        const isVis = el => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const btn = document.querySelector('flow-base-prompt-box button.settings-trigger-button');
        if (isVis(btn)) {
            btn.scrollIntoView({block: 'center'});
            return btn;
        }
        return null;
    """
    try:
        btn = driver.execute_script(find_btn_js)
        if btn is not None:
            try:
                btn.click()
            except Exception:
                driver.execute_script("arguments[0].click();", btn)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if _is_flow_settings_panel_open(driver):
                    return True
                time.sleep(0.2)
    except Exception:
        pass
    return _open_settings_popover(driver)


def _click_flow_toggle_option(
    driver: Any,
    group_labels: tuple[str, ...],
    option_labels: tuple[str, ...],
) -> str:
    """Click toggle inside flow-prompt-box-settings flow-toggles button[role='radio'] and verify aria-checked='true'."""
    script = """
        const groupLabels = (arguments[0] || []).map(s => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase());
        const optLabels = (arguments[1] || []).map(s => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase());
        const norm = s => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const toggles = Array.from(document.querySelectorAll('flow-prompt-box-settings flow-toggles')).filter(isVis);
        const readBtns = (tg) => Array.from(tg.querySelectorAll('button[role="radio"]')).map(btn => ({
            btn,
            text: norm(btn.querySelector('.toggle-text')?.textContent || btn.textContent || ''),
            checked: btn.getAttribute('aria-checked') === 'true',
        }));
        let targetGroup = toggles.find(tg => {
            const aria = norm(tg.getAttribute('aria-label') || '');
            const btns = readBtns(tg);
            return groupLabels.some(g => g && aria.includes(g)) || btns.some(b => optLabels.includes(b.text));
        });
        if (!targetGroup) return '';
        const btns = readBtns(targetGroup);
        const match = btns.find(b => optLabels.includes(b.text));
        if (!match) return '';
        if (!match.checked) {
            match.btn.click();
            return 'clicked:' + match.text;
        }
        return 'already:' + match.text;
    """
    try:
        res = str(driver.execute_script(script, list(group_labels), list(option_labels)) or "")
    except Exception:
        res = ""

    if res.startswith("already:"):
        return res.split(":", 1)[1]
    if res.startswith("clicked:"):
        picked = res.split(":", 1)[1]
        verify_js = """
            const optLabels = (arguments[0] || []).map(s => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase());
            const norm = s => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            return Array.from(document.querySelectorAll('flow-prompt-box-settings flow-toggles button[role="radio"]')).some(btn => {
                const txt = norm(btn.querySelector('.toggle-text')?.textContent || btn.textContent || '');
                return optLabels.includes(txt) && btn.getAttribute('aria-checked') === 'true';
            });
        """
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                if driver.execute_script(verify_js, list(option_labels)):
                    return picked
            except Exception:
                break
            time.sleep(0.15)
        return picked

    # Fallback to legacy helper selectors
    fallback = _click_settings_toggle(driver, group_labels, option_labels)
    if fallback:
        return fallback
    return _click_exact_option(driver, option_labels)


def _fill_flow_prosemirror_prompt(driver: Any, prompt_text: str) -> bool:
    """Fill Flow's ProseMirror editor line-by-line using Shift+Enter so multiline prompts never submit early."""
    text = str(prompt_text or "").strip()
    if not text:
        return False

    find_js = """
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const el = document.querySelector('flow-base-prompt-box flow-rich-text-editor .ProseMirror[contenteditable="true"]');
        return isVis(el) ? el : null;
    """
    try:
        editor = driver.execute_script(find_js)
    except Exception:
        editor = None

    if editor is None:
        return bool(fill_flow_prompt(driver, text))

    try:
        from selenium.webdriver.common.action_chains import ActionChains
        from selenium.webdriver.common.keys import Keys

        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", editor)
        editor.click()
        time.sleep(0.1)

        # Clear existing text inside ProseMirror
        ActionChains(driver).key_down(Keys.CONTROL).send_keys("a").key_up(Keys.CONTROL).send_keys(Keys.BACKSPACE).perform()
        time.sleep(0.1)

        lines = re.split(r"\r?\n", text)
        for idx, line in enumerate(lines):
            if line:
                ActionChains(driver).send_keys(line).perform()
            if idx < len(lines) - 1:
                ActionChains(driver).key_down(Keys.SHIFT).send_keys(Keys.ENTER).key_up(Keys.SHIFT).perform()

        time.sleep(0.15)
        actual = str(
            driver.execute_script("return String(arguments[0].textContent || '').trim();", editor) or ""
        ).strip()
        first_line = next((ln.strip() for ln in lines if ln.strip()), "")
        if actual and (not first_line or first_line[:24].lower() in actual.lower() or len(actual) >= min(10, len(first_line))):
            return True
    except Exception:
        pass

    return bool(fill_flow_prompt(driver, text))


def _locate_flow_submit_button(driver: Any) -> tuple[str, Any, Optional[tuple[int, int]]]:
    """
    Locate Flow's submit button in priority order:
      1. flow-base-prompt-box flow-generate-icon-button button[type="submit"]
      2. flow-prompt-box / flow-base-prompt-box flow-generate-icon-button button
      3. Visible submit/generate/arrow_forward button (or bottom-rightmost enabled action button) in flow-prompt-box

    Returns (state, web_element, (cx, cy)) where state is 'ready' | 'disabled' | 'hidden' | 'missing'.
    """
    script = """
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const isDisabled = el => Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true');
        const info = el => {
            const r = el.getBoundingClientRect();
            return {
                state: !isVis(el) ? 'hidden' : (isDisabled(el) ? 'disabled' : 'ready'),
                el,
                x: Math.round(r.left + r.width / 2),
                y: Math.round(r.top + r.height / 2),
            };
        };

        // 1. Primary phoma selector
        let btn = document.querySelector('flow-base-prompt-box flow-generate-icon-button button[type="submit"]');
        if (btn) return info(btn);

        // 2. Broader flow-generate-icon-button selector
        btn = document.querySelector('flow-prompt-box flow-generate-icon-button button, flow-base-prompt-box flow-generate-icon-button button, flow-generate-icon-button button');
        if (btn) return info(btn);

        // 3. Inside flow-prompt-box / flow-base-prompt-box
        const root = document.querySelector('flow-prompt-box, flow-base-prompt-box');
        if (!root) return { state: 'missing', el: null, x: null, y: null };

        const allBtns = Array.from(root.querySelectorAll('button, [role="button"]')).filter(b => isVis(b));
        const rejected = /(settings|tune|cài đặt|mute|volume|sound|âm thanh|mic|voice|close|remove|delete|clear|xóa|xoá|swap|hoán đổi|bắt đầu|kết thúc|\\bstart\\b|\\bend\\b|\\+)/i;
        const preferred = allBtns.find(b => {
            if (b.getAttribute('type') === 'submit') return true;
            const label = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '')).toLowerCase();
            return /(generate|create|send|submit|tạo|gửi|arrow_forward)/.test(label);
        });
        if (preferred) return info(preferred);

        const fallbackBtns = allBtns.filter(b => {
            if (isDisabled(b)) return false;
            const label = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '')).replace(/\\s+/g, ' ').trim();
            if (rejected.test(label)) return false;
            if (/(720p|1080p|giây|sec|banana|veo|imagen|\\bx[1-4]\\b)/i.test(label)) return false;
            return true;
        });
        if (fallbackBtns.length) {
            fallbackBtns.sort((a, b) => {
                const ra = a.getBoundingClientRect();
                const rb = b.getBoundingClientRect();
                return (rb.bottom - ra.bottom) || (rb.right - ra.right);
            });
            return info(fallbackBtns[0]);
        }
        return { state: 'missing', el: null, x: null, y: null };
    """
    try:
        res = driver.execute_script(script)
    except Exception:
        return "missing", None, None

    if not isinstance(res, dict):
        return "missing", None, None
    state = str(res.get("state") or "missing")
    el = res.get("el")
    x, y = res.get("x"), res.get("y")
    coords = (int(x), int(y)) if x is not None and y is not None else None
    return state, el, coords


def _capture_flow_pre_submit_counts(driver: Any) -> dict[str, int]:
    """Snapshot <main> busy/media/failed card counts immediately before clicking submit."""
    script = """
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const isIgnored = el => !!el.closest('aside, nav, header, .settings-content, flow-prompt-box, flow-base-prompt-box, flow-prompt-box-settings');
        const main = document.querySelector('main') || document.body;
        if (!main) return { busy_cards: 0, media_cards: 0, failed_cards: 0 };

        const busyEls = Array.from(main.querySelectorAll('mat-spinner, mat-progress-spinner, mat-progress-bar, [role="progressbar"]'))
            .filter(el => isVis(el) && !isIgnored(el));
        const pctMatches = (String(main.innerText || '').match(/\\b\\d{1,3}\\s*%/g) || []).length;
        const busyCards = Math.max(busyEls.length, pctMatches);

        const mediaCards = Array.from(main.querySelectorAll('video, img')).filter(el => {
            if (!isVis(el) || isIgnored(el)) return false;
            const r = el.getBoundingClientRect();
            return r.width >= 100 && r.height >= 60;
        }).length;

        const failedText = String(main.innerText || '').toLowerCase();
        const failedMatches = (failedText.match(/không thành công|this result was blocked|tạo thất bại|failed to generate|hoạt động bất thường|unusual activity/g) || []).length;

        return { busy_cards: busyCards, media_cards: mediaCards, failed_cards: failedMatches };
    """
    try:
        res = driver.execute_script(script)
        if isinstance(res, dict):
            return {
                "busy_cards": max(0, int(res.get("busy_cards") or 0)),
                "media_cards": max(0, int(res.get("media_cards") or 0)),
                "failed_cards": max(0, int(res.get("failed_cards") or 0)),
            }
    except Exception:
        pass
    return {"busy_cards": 0, "media_cards": 0, "failed_cards": 0}


def _did_flow_submit_take_effect(
    driver: Any,
    timeout: float = 12.0,
    had_attached_image: bool = False,
    before_counts: Optional[dict[str, int]] = None,
) -> bool:
    """
    Confirm submit took effect by comparing against pre-submit counts:
      1. Composer editor text cleared
      2. Submit button disabled or hidden
      3. Attached image chips inside flow-prompt-box cleared (when had_attached_image=True)
      4. busy_cards / media_cards / failed_cards increased vs before_counts
      5. A visible alert/toast appeared
    """
    base = before_counts or {"busy_cards": 0, "media_cards": 0, "failed_cards": 0}
    check_js = """
        const hadImg = Boolean(arguments[0]);
        const beforeBusy = Number(arguments[1] || 0);
        const beforeMedia = Number(arguments[2] || 0);
        const beforeFailed = Number(arguments[3] || 0);
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const isIgnored = el => !!el.closest('aside, nav, header, .settings-content, flow-prompt-box, flow-base-prompt-box, flow-prompt-box-settings');

        let editor = document.querySelector('flow-base-prompt-box flow-rich-text-editor .ProseMirror[contenteditable="true"]');
        if (!editor) {
            const cands = Array.from(document.querySelectorAll('textarea, [contenteditable="true"][role="textbox"], [contenteditable="true"]'))
                .filter(el => !el.closest('aside, nav, header') && isVis(el));
            editor = cands[cands.length - 1] || null;
        }
        const txt = editor ? String((editor.value !== undefined ? editor.value : editor.textContent) || '').trim() : '';
        if (editor && txt.length === 0) return true;

        const btn = document.querySelector('flow-base-prompt-box flow-generate-icon-button button[type="submit"], flow-generate-icon-button button');
        if (btn && (!isVis(btn) || btn.disabled || btn.getAttribute('aria-disabled') === 'true')) {
            return true;
        }

        if (hadImg) {
            const box = document.querySelector('flow-prompt-box');
            if (isVis(box)) {
                const loadedImgs = Array.from(box.querySelectorAll('img')).filter(im => {
                    if (!isVis(im)) return false;
                    const r = im.getBoundingClientRect();
                    const alt = (im.getAttribute('alt') || '').toLowerCase();
                    return r.width >= 24 && r.height >= 24 && im.complete && im.naturalWidth > 0 && !alt.includes('avatar') && !alt.includes('profile');
                });
                if (loadedImgs.length === 0) return true;
            }
        }

        const main = document.querySelector('main') || document.body;
        if (main) {
            const busyEls = Array.from(main.querySelectorAll('mat-spinner, mat-progress-spinner, mat-progress-bar, [role="progressbar"]'))
                .filter(el => isVis(el) && !isIgnored(el)).length;
            const pctMatches = (String(main.innerText || '').match(/\\b\\d{1,3}\\s*%/g) || []).length;
            const curBusy = Math.max(busyEls, pctMatches);
            if (curBusy > beforeBusy) return true;

            const curMedia = Array.from(main.querySelectorAll('video, img')).filter(el => {
                if (!isVis(el) || isIgnored(el)) return false;
                const r = el.getBoundingClientRect();
                return r.width >= 100 && r.height >= 60;
            }).length;
            if (curMedia > beforeMedia) return true;

            const failedText = String(main.innerText || '').toLowerCase();
            const curFailed = (failedText.match(/không thành công|this result was blocked|tạo thất bại|failed to generate|hoạt động bất thường|unusual activity/g) || []).length;
            if (curFailed > beforeFailed) return true;
        }

        const alertVis = Array.from(document.querySelectorAll('[role="alert"], mat-snack-bar-container, .mdc-snackbar, [data-sonner-toast]'))
            .some(el => isVis(el) && String(el.innerText || '').trim().length > 0);
        if (alertVis) return true;

        return false;
    """
    deadline = time.monotonic() + max(0.2, float(timeout))
    while time.monotonic() < deadline:
        try:
            if bool(
                driver.execute_script(
                    check_js,
                    bool(had_attached_image),
                    int(base.get("busy_cards") or 0),
                    int(base.get("media_cards") or 0),
                    int(base.get("failed_cards") or 0),
                )
            ):
                return True
        except Exception:
            return False
        time.sleep(0.25)
    return False


def _submit_flow_prompt_button(
    driver: Any,
    timeout: float = 15.0,
    had_attached_image: bool = False,
) -> bool:
    """
    Wait up to timeout for Flow's submit button to become enabled, then deliver EXACTLY ONE click
    (matching phoma: once one click succeeds without raising an exception, NEVER click a second time,
    because Flow keeps the prompt text, chip, and enabled button visible while cards generate):
      - Call btn_el.click(). ONLY if it raises (intercepted / not delivered), fall back to
        ActionChains, then CDP mouse event, then JS click.
      - Wait up to 12s in _did_flow_submit_take_effect so the new generating card mounts cleanly.
      - Return False only if every click attempt raised an exception or the button stayed disabled/missing.
    """
    if _is_flow_settings_panel_open(driver):
        _close_settings_popover(driver)

    deadline = time.monotonic() + max(0.5, float(timeout))
    saw_btn = False
    btn_el: Any = None
    coords: Optional[tuple[int, int]] = None

    while time.monotonic() < deadline:
        state, el, xy = _locate_flow_submit_button(driver)
        if state == "ready" and el is not None:
            btn_el = el
            coords = xy
            break
        if state in ("disabled", "hidden"):
            saw_btn = True
            time.sleep(0.35)
            continue
        if state == "missing" and not saw_btn:
            return bool(submit_flow_prompt(driver))
        time.sleep(0.25)

    if btn_el is None:
        return False if saw_btn else bool(submit_flow_prompt(driver))

    try:
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn_el)
    except Exception:
        pass

    before_counts = _capture_flow_pre_submit_counts(driver)

    def _cdp_mouse_click(target_xy: tuple[int, int]) -> None:
        cx, cy = target_xy
        driver.execute_cdp_cmd(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": cx, "y": cy, "button": "none", "clickCount": 0},
        )
        driver.execute_cdp_cmd(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1},
        )
        driver.execute_cdp_cmd(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1},
        )

    # Deliver EXACTLY ONE click (escalate ONLY if the previous call raised an exception)
    delivered_via = ""
    try:
        btn_el.click()
        delivered_via = "element"
    except Exception:
        try:
            from selenium.webdriver.common.action_chains import ActionChains

            ActionChains(driver).move_to_element(btn_el).pause(0.1).click(btn_el).perform()
            delivered_via = "action_chains"
        except Exception:
            if hasattr(driver, "execute_cdp_cmd") and coords is not None:
                try:
                    _cdp_mouse_click(coords)
                    delivered_via = "cdp"
                except Exception:
                    pass
            if not delivered_via:
                try:
                    driver.execute_script("arguments[0].click();", btn_el)
                    delivered_via = "js"
                except Exception:
                    return False

    # Wait for the new generating card to mount, but NEVER click submit a second time
    _did_flow_submit_take_effect(
        driver,
        timeout=12.0,
        had_attached_image=had_attached_image,
        before_counts=before_counts,
    )
    return True


def _select_flow_any_model(driver: Any, desired_model: str) -> str:
    """Open model dropdown inside flow-prompt-box-settings (fallback .settings-content) and pick best match."""
    inspect_combo_js = """
        const isVis = (el) => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const stripIcons = (el) => {
            try {
                const clone = el.cloneNode(true);
                clone.querySelectorAll('mat-icon, .mat-icon, .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols, svg').forEach(n => n.remove());
                return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
            } catch (e) {
                return (el.innerText || '').replace(/\\s+/g, ' ').trim();
            }
        };
        const root = Array.from(document.querySelectorAll('flow-prompt-box-settings, .settings-content')).find(isVis) || document;
        let modelBtn = root.querySelector(
            'button[aria-label="Select model family"], button[aria-label="Chọn nhóm mô hình"], button[aria-label*="mô hình" i], button[aria-label*="model" i], flow-prompt-box-settings > button[aria-haspopup="menu"]'
        );
        if (!isVis(modelBtn)) {
            const triggers = Array.from(root.querySelectorAll('button.mat-mdc-menu-trigger, button[aria-haspopup="menu"], [role="combobox"], button, [role="button"]'))
                .filter(el => !el.closest('aside, nav') && isVis(el));
            modelBtn = triggers.find(el => {
                if (el.querySelector('.model-select-trigger-content')) return true;
                const txt = stripIcons(el).toLowerCase();
                return (
                    (txt.includes('banana') || txt.includes('imagen') || txt.includes('veo ') || txt.includes('nano')) &&
                    !txt.includes('giây') && !/\\bx[1-4]\\b/.test(txt) && !/16:9|9:16|1:1/.test(txt)
                );
            }) || null;
        }
        if (!modelBtn) return '';
        const span = modelBtn.querySelector('.model-select-trigger-content');
        return stripIcons(span || modelBtn);
    """
    try:
        current_label = str(driver.execute_script(inspect_combo_js) or "")
    except Exception:
        return ""

    if current_label and match_model_option_score(current_label, desired_model) >= 950:
        return current_label

    open_combo_js = """
        const isVis = (el) => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const stripIcons = (el) => {
            try {
                const clone = el.cloneNode(true);
                clone.querySelectorAll('mat-icon, .mat-icon, .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols, svg').forEach(n => n.remove());
                return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
            } catch (e) {
                return (el.innerText || '').replace(/\\s+/g, ' ').trim();
            }
        };
        const root = Array.from(document.querySelectorAll('flow-prompt-box-settings, .settings-content')).find(isVis) || document;
        let modelBtn = root.querySelector(
            'button[aria-label="Select model family"], button[aria-label="Chọn nhóm mô hình"], button[aria-label*="mô hình" i], button[aria-label*="model" i], flow-prompt-box-settings > button[aria-haspopup="menu"]'
        );
        if (!isVis(modelBtn)) {
            const triggers = Array.from(root.querySelectorAll('button.mat-mdc-menu-trigger, button[aria-haspopup="menu"], [role="combobox"], button, [role="button"]'))
                .filter(el => !el.closest('aside, nav') && isVis(el));
            modelBtn = triggers.find(el => {
                if (el.querySelector('.model-select-trigger-content')) return true;
                const txt = stripIcons(el).toLowerCase();
                return (
                    (txt.includes('banana') || txt.includes('imagen') || txt.includes('veo ') || txt.includes('nano')) &&
                    !txt.includes('giây') && !/\\bx[1-4]\\b/.test(txt) && !/16:9|9:16|1:1/.test(txt)
                );
            }) || null;
        }
        if (!modelBtn) return false;
        modelBtn.scrollIntoView({block: 'center'});
        modelBtn.click();
        return true;
    """
    try:
        if not driver.execute_script(open_combo_js):
            return current_label
    except Exception:
        return current_label

    time.sleep(0.45)

    menu_sel = (
        '[role="menu"].flow-model-picker-panel button[role="menuitem"], '
        '.cdk-overlay-container .mat-mdc-menu-panel button[role="menuitem"], '
        '.cdk-overlay-container [role="menuitem"], '
        '[role="option"], [role="listbox"] li, div[role="menu"] button'
    )
    collect_opts_js = """
        const sel = arguments[0];
        const stripIcons = (el) => {
            try {
                const clone = el.cloneNode(true);
                clone.querySelectorAll('mat-icon, .mat-icon, .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols, svg').forEach(n => n.remove());
                return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
            } catch (e) {
                return (el.innerText || '').replace(/\\s+/g, ' ').trim();
            }
        };
        const phomaOpts = Array.from(document.querySelectorAll('[role="menu"].flow-model-picker-panel button[role="menuitem"]'))
            .filter(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
            });
        const opts = phomaOpts.length ? phomaOpts : Array.from(document.querySelectorAll(sel)).filter(el => {
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0 && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
        });
        return opts.map((el, idx) => ({ idx: idx, text: stripIcons(el) }));
    """
    try:
        opts = driver.execute_script(collect_opts_js, menu_sel) or []
    except Exception:
        opts = []

    best_idx = -1
    best_score = 0
    best_text = ""
    for opt in opts:
        txt = str(opt.get("text") or "")
        sc = match_model_option_score(txt, desired_model)
        if sc > best_score:
            best_score = sc
            best_idx = int(opt.get("idx", -1))
            best_text = txt

    if best_idx >= 0 and best_score >= 120:
        click_opt_js = """
            const sel = arguments[0];
            const targetIdx = arguments[1];
            const phomaOpts = Array.from(document.querySelectorAll('[role="menu"].flow-model-picker-panel button[role="menuitem"]'))
                .filter(el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0 && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
                });
            const opts = phomaOpts.length ? phomaOpts : Array.from(document.querySelectorAll(sel)).filter(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
            });
            if (opts[targetIdx]) {
                opts[targetIdx].scrollIntoView({block: 'center'});
                opts[targetIdx].click();
                return true;
            }
            return false;
        """
        try:
            driver.execute_script(click_opt_js, menu_sel, best_idx)
            time.sleep(0.35)
            return best_text
        except Exception:
            pass

    return current_label


def _select_flow_aspect_ratio_dropdown(driver: Any, ratio: str) -> str:
    """Handle aspect ratio when Flow renders it as a dropdown (e.g. '▭ 16:9 ▾') inside settings panel."""
    open_js = """
        const ratio = String(arguments[0] || '16:9').trim();
        const isVis = el => {
            if (!el || el.disabled) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const root = Array.from(document.querySelectorAll('flow-prompt-box-settings, .settings-content')).find(isVis) || document;
        const triggers = Array.from(root.querySelectorAll('button, [role="combobox"], [role="button"]')).filter(isVis);
        const btn = triggers.find(b => {
            const t = (b.innerText || '').replace(/\\s+/g, ' ').trim();
            return /(16:9|9:16|1:1|4:3|3:4)/.test(t) && !/banana|veo|imagen/i.test(t);
        });
        if (!btn) return '';
        const cur = (btn.innerText || '').replace(/\\s+/g, ' ').trim();
        if (cur.includes(ratio)) return 'already:' + ratio;
        btn.scrollIntoView({block: 'center'});
        btn.click();
        return 'opened';
    """
    try:
        state = str(driver.execute_script(open_js, ratio) or "")
    except Exception:
        return ""
    if state.startswith("already:"):
        return ratio
    if state == "opened":
        time.sleep(0.35)
        picked, _ = _click_menu_option(driver, (ratio,))
        if not picked:
            picked = _click_exact_option(driver, (ratio,))
        return picked or ratio
    return ""


def _close_settings_popover(driver: Any) -> None:
    try:
        driver.execute_script("""
            const backdrop = document.querySelector('.cdk-overlay-backdrop.cdk-overlay-backdrop-showing');
            if (backdrop) {
                backdrop.click();
            } else {
                const ta = Array.from(document.querySelectorAll('textarea, [contenteditable="true"][role="textbox"], [contenteditable="true"]'))
                    .find(el => !el.closest('aside, nav, header') && el.getBoundingClientRect().width > 60);
                if (ta) {
                    ta.click();
                    ta.focus();
                }
            }
        """)
        if _is_flow_settings_panel_open(driver):
            try:
                from selenium.webdriver.common.keys import Keys

                driver.switch_to.active_element.send_keys(Keys.ESCAPE)
                time.sleep(0.2)
            except Exception:
                pass
        if _is_flow_settings_panel_open(driver):
            driver.execute_script("""
                const isVis = (el) => {
                    if (!el || el.disabled) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const trig = document.querySelector('flow-base-prompt-box button.settings-trigger-button');
                if (isVis(trig)) { trig.click(); return; }
                const pill = Array.from(document.querySelectorAll('button, [role="button"]')).find(b => {
                    if (b.closest('aside, nav, header, .settings-content, flow-prompt-box-settings') || !isVis(b)) return false;
                    const t = (b.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                    return /(video|hình ảnh|image|veo|imagen|nano|banana)/.test(t) && /(720p|1080p|giây|sec|\\bx[1-4]\\b|·)/.test(t);
                });
                if (pill) pill.click();
            """)
    except Exception:
        pass
    time.sleep(0.25)


def _select_flow_settings_dropdown_option(
    driver: Any,
    match_tokens: tuple[str, ...],
    option_labels: tuple[str, ...],
) -> str:
    """Open a dropdown inside flow-prompt-box-settings whose current label matches match_tokens, then pick option_labels."""
    open_js = """
        const tokens = (arguments[0] || []).map(s => String(s || '').toLowerCase());
        const opts = (arguments[1] || []).map(s => String(s || '').toLowerCase());
        const isVis = el => {
            if (!el || el.disabled) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const root = Array.from(document.querySelectorAll('flow-prompt-box-settings, .settings-content')).find(isVis) || document;
        const triggers = Array.from(root.querySelectorAll('button, [role="combobox"], [role="button"]')).filter(isVis);
        const btn = triggers.find(b => {
            const t = (b.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            if (/banana|veo|imagen/i.test(t)) return false;
            return tokens.some(tok => tok && t.includes(tok));
        });
        if (!btn) return '';
        const cur = (btn.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
        const already = opts.find(o => o && cur.includes(o));
        if (already) return 'already:' + already;
        btn.scrollIntoView({block: 'center'});
        btn.click();
        return 'opened';
    """
    try:
        state = str(driver.execute_script(open_js, list(match_tokens), list(option_labels)) or "")
    except Exception:
        return ""
    if state.startswith("already:"):
        return state.split(":", 1)[1]
    if state == "opened":
        time.sleep(0.35)
        picked, _ = _click_menu_option(driver, option_labels)
        if not picked:
            picked = _click_exact_option(driver, option_labels)
        return picked or option_labels[0]
    return ""


def _read_flow_settings_trigger_label(driver: Any) -> str:
    script = """
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const trig = document.querySelector('flow-base-prompt-box button.settings-trigger-button');
        if (isVis(trig)) return String(trig.innerText || trig.textContent || '').replace(/\\s+/g, ' ').trim();
        return '';
    """
    try:
        return str(driver.execute_script(script) or "")
    except Exception:
        return ""


def _apply_flow_video_settings(
    driver: Any,
    flow_settings: VeoFlowSettings,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    Configure Flow popover for Video generation using phoma's flow-prompt-box-settings selectors
    so transitioning from Stage 1 (Nano Banana 3 Image) back to Stage 2 (Video -> Khung hình) always works.
    """
    log_cb = log_cb or (lambda _m: None)
    applied: dict[str, Any] = {}

    # Clear stale composer image chips before switching from Image -> Video mode
    _clear_composer_attached_images(driver)

    if not _open_flow_settings_panel(driver):
        log_cb("⚠ Không mở được bảng cài đặt flow-prompt-box-settings — thử apply_flow_settings...")
        return apply_flow_settings(driver, flow_settings, log_cb=log_cb)

    # 1. Mode: Video
    res_mode = _click_flow_toggle_option(driver, ("chế độ", "mode"), ("video",))
    if res_mode:
        applied["type"] = res_mode
        time.sleep(0.5)
        if not _is_flow_settings_panel_open(driver):
            _open_flow_settings_panel(driver)

    # 2. Video type: Khung hình (frames) or Thành phần (ingredients)
    mode_norm = str(flow_settings.mode or "frames").strip().lower()
    if mode_norm == "frames":
        type_targets = ("khung hình", "frames", "frame")
    else:
        type_targets = ("thành phần", "ingredients", "elements")
    res_vtype = _click_flow_toggle_option(driver, ("loại video", "video type"), type_targets)
    if not res_vtype:
        res_vtype = _select_flow_settings_dropdown_option(
            driver,
            ("khung hình", "thành phần", "frames", "ingredients", "elements"),
            type_targets,
        )
    if res_vtype:
        applied["mode"] = res_vtype
        time.sleep(0.3)

    # 3. Aspect ratio: 16:9 / 9:16
    ratio = str(flow_settings.aspect_ratio or "16:9").strip()
    res_ar = _click_flow_toggle_option(driver, ("tỷ lệ khung hình", "tỉ lệ khung hình", "aspect ratio"), (ratio,))
    if not res_ar:
        res_ar = _select_flow_aspect_ratio_dropdown(driver, ratio)
    if res_ar:
        applied["aspect_ratio"] = res_ar
        time.sleep(0.25)

    # 4. Veo Model
    if flow_settings.model:
        chosen_model = _select_flow_any_model(driver, flow_settings.model)
        if chosen_model:
            applied["model"] = chosen_model
        if not _is_flow_settings_panel_open(driver):
            _open_flow_settings_panel(driver)

    # 5. Duration: 4 giây / 6 giây / 8 giây
    dur = str(flow_settings.duration or "8 giây").strip()
    dur_num = re.search(r"\d+", dur)
    dur_targets = (dur.lower(), f"{dur_num.group(0)} giây", f"{dur_num.group(0)}s", f"{dur_num.group(0)} sec") if dur_num else (dur.lower(),)
    res_dur = _click_flow_toggle_option(driver, ("thời lượng", "duration"), dur_targets)
    if not res_dur:
        res_dur = _select_flow_settings_dropdown_option(driver, ("giây", "sec", "duration"), dur_targets)
    if res_dur:
        applied["duration"] = res_dur
        time.sleep(0.2)

    # 6. Output count: x1
    res_cnt = _click_flow_toggle_option(
        driver,
        ("số lượng kết quả đầu ra", "số lượng", "number of outputs", "outputs"),
        ("x1",),
    )
    if res_cnt:
        applied["outputs_per_prompt"] = "x1"
        time.sleep(0.2)

    _close_settings_popover(driver)

    trig_label = _read_flow_settings_trigger_label(driver).lower()
    if trig_label and any(tok in trig_label for tok in ("nano banana", "imagen", "hình ảnh")):
        log_cb(f"⚠ Composer vẫn hiển thị chế độ ảnh ('{trig_label}') — chạy fallback apply_flow_settings...")
        fb = apply_flow_settings(driver, flow_settings, log_cb=log_cb)
        if fb:
            return fb

    if not applied:
        return apply_flow_settings(driver, flow_settings, log_cb=log_cb)

    log_cb(f"🎬 Đã áp dụng cấu hình video Flow: {applied}")
    return applied


def _apply_flow_image_settings(
    driver: Any,
    aspect_ratio: str = "16:9",
    image_model: str = "Nano Banana 3",
    image_resolution: str = "2K",
    image_thinking: str = "Cao",
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Configure Flow popover for Image generation (Hình ảnh -> 16:9 -> Nano Banana 3 -> 2K -> Cao -> x1)."""
    log_cb = log_cb or (lambda _m: None)
    applied: dict[str, Any] = {}

    if not _open_flow_settings_panel(driver):
        log_cb("⚠ Không mở được bảng cài đặt composer Flow cho chế độ Hình ảnh.")
        return applied

    # 1. Tab: Hình ảnh
    res = _click_flow_toggle_option(driver, ("chế độ", "mode"), ("hình ảnh", "image"))
    if res:
        applied["type"] = res
        time.sleep(0.45)

    # 2. Tỷ lệ khung hình: 16:9 / 9:16 (flow-toggles or dropdown)
    ratio = str(aspect_ratio or "16:9").strip()
    res_ar = _click_flow_toggle_option(driver, ("tỷ lệ khung hình", "aspect ratio"), (ratio,))
    if not res_ar:
        res_ar = _select_flow_aspect_ratio_dropdown(driver, ratio)
    if res_ar:
        applied["aspect_ratio"] = res_ar
        time.sleep(0.25)

    # 3. Model ảnh: Nano Banana 3 (or user choice)
    if image_model:
        chosen_model = _select_flow_any_model(driver, image_model)
        if chosen_model:
            applied["model"] = chosen_model
        if not _is_flow_settings_panel_open(driver):
            _open_flow_settings_panel(driver)

    # 4. Độ phân giải ảnh: 2K / 1K
    img_res = str(image_resolution or "2K").strip().upper()
    res_q = _click_flow_toggle_option(
        driver,
        ("độ phân giải", "resolution", "kích thước", "size"),
        (img_res.lower(), img_res),
    )
    if res_q:
        applied["resolution"] = res_q
        time.sleep(0.2)

    # 5. Cấp độ tư duy: Cao / Trung bình / Thấp
    think_raw = str(image_thinking or "Cao").strip().lower()
    if "trung" in think_raw or "med" in think_raw:
        think_targets = ("trung bình", "medium")
    elif "thấp" in think_raw or "low" in think_raw:
        think_targets = ("thấp", "low")
    else:
        think_targets = ("cao", "high")
    res_th = _click_flow_toggle_option(
        driver,
        ("cấp độ tư duy", "tư duy", "thinking level", "thinking"),
        think_targets,
    )
    if res_th:
        applied["thinking"] = res_th
        time.sleep(0.2)

    # 6. Số lượng đầu ra: x1
    res_cnt = _click_flow_toggle_option(
        driver,
        ("số lượng kết quả đầu ra", "number of outputs", "outputs"),
        ("x1",),
    )
    if res_cnt:
        applied["outputs_per_prompt"] = "x1"
        time.sleep(0.2)

    _close_settings_popover(driver)
    log_cb(f"🎨 Đã áp dụng cấu hình ảnh Flow: {applied}")
    return applied


def _browser_fetch_media_bytes(driver: Any, url: str) -> Optional[bytes]:
    """Fetch media URL using browser session credentials (matching phoma's authenticated fetch fallback)."""
    src = str(url or "").strip()
    if not src:
        return None
    try:
        b64_str = driver.execute_async_script("""
            const url = arguments[0];
            const done = arguments[arguments.length - 1];
            fetch(url, { credentials: 'include' }).then(r => {
                if (!r.ok) return '';
                return r.blob().then(blob => new Promise(resolve => {
                    const reader = new FileReader();
                    reader.onloadend = () => resolve(String(reader.result || ''));
                    reader.onerror = () => resolve('');
                    reader.readAsDataURL(blob);
                }));
            }).then(res => done(res || '')).catch(() => done(''));
        """, src)
        if isinstance(b64_str, str) and "," in b64_str:
            raw = base64.b64decode(b64_str.split(",", 1)[1])
            if len(raw) > 2048:
                return raw
    except Exception:
        pass
    return None


def _find_downloaded_image_file(download_dir: Path, before_files: set[Path]) -> Optional[Path]:
    current_files = set(download_dir.iterdir())
    new_files = sorted(
        current_files - before_files,
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    for f in new_files:
        if not f.is_file():
            continue
        if f.suffix.lower() in (".crdownload", ".tmp", ".part"):
            continue
        if f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
            try:
                size1 = f.stat().st_size
                if size1 <= 4096:
                    continue
                time.sleep(0.4)
                size2 = f.stat().st_size
                if size1 == size2:
                    return f
            except OSError:
                continue
    return None


def _save_image_bytes_as_png(raw_bytes: bytes, dest: Path) -> Optional[Path]:
    """Strictly validate image bytes with QImage (>= 64x64) before writing PNG (never saves HTML redirects)."""
    if not raw_bytes or len(raw_bytes) < 512:
        return None
    img = QImage()
    if not img.loadFromData(raw_bytes) or img.isNull():
        return None
    if img.width() < 64 or img.height() < 64:
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    if img.save(str(dest), "PNG") and dest.is_file() and dest.stat().st_size > 2048:
        return dest
    return None


def _extract_image_bytes_via_canvas(driver: Any, img_src: str) -> Optional[bytes]:
    """Extract an already-loaded <img> (>= 128px) via offscreen canvas when same-origin/CORS allows."""
    try:
        b64_str = driver.execute_script("""
            const target = String(arguments[0] || '').trim();
            const isVis = el => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
            const imgs = Array.from(document.querySelectorAll('img')).filter(im => !im.closest('aside, nav, header, .settings-content, flow-prompt-box, flow-prompt-box-settings') && isVis(im));
            const el = (target ? imgs.find(im => (im.currentSrc || im.src || '').trim() === target) : null);
            if (!el || !el.complete || (el.naturalWidth || 0) < 128 || (el.naturalHeight || 0) < 64) return '';
            const c = document.createElement('canvas');
            c.width = el.naturalWidth;
            c.height = el.naturalHeight;
            const ctx = c.getContext('2d');
            if (!ctx) return '';
            ctx.drawImage(el, 0, 0);
            return c.toDataURL('image/png');
        """, img_src)
        if isinstance(b64_str, str) and b64_str.startswith("data:image/") and "," in b64_str:
            return base64.b64decode(b64_str.split(",", 1)[1])
    except Exception:
        pass
    return None


def _click_card_download_button(driver: Any, img_item: dict[str, Any]) -> bool:
    """Click the direct Download button (⬇) inside Flow's card toolbar [ ⬇ | ↺ | 🗑 ]."""
    script = """
        const targetImg = String(arguments[0] || '').trim();
        const targetCardId = String(arguments[1] || '').trim();
        const isVis = el => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const isSidebar = el => !!el.closest('aside, nav, header, .settings-content, flow-prompt-box, flow-prompt-box-settings');
        let anchor = null;
        if (targetImg) {
            anchor = Array.from(document.querySelectorAll('img')).find(im => !isSidebar(im) && (im.currentSrc || im.src || '').trim() === targetImg) || null;
        }
        if (!anchor && targetCardId) {
            anchor = Array.from(document.querySelectorAll('[data-media-id], [data-tile-id], [data-id], [data-item-id]'))
                .find(el => !isSidebar(el) && (el.getAttribute('data-media-id') || el.getAttribute('data-tile-id') || el.getAttribute('data-id') || el.getAttribute('data-item-id') || '') === targetCardId) || null;
        }
        if (!anchor) return null;
        const iconText = el => Array.from(el.querySelectorAll('mat-icon, .mat-icon, .google-symbols, .material-symbols-outlined, .material-icons'))
            .map(n => (n.innerText || n.textContent || '').trim().toLowerCase())
            .join(' ');
        let container = anchor.parentElement;
        for (let depth = 0; depth < 6 && container && !['MAIN', 'BODY'].includes(container.tagName); depth++) {
            const btns = Array.from(container.querySelectorAll('button, [role="button"], a[download]')).filter(b => isVis(b) && !isSidebar(b));
            const dlBtn = btns.find(b => {
                const lbl = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '')).toLowerCase();
                const ic = iconText(b);
                return lbl.includes('tải xuống') || lbl.includes('download') || ic.includes('download') || ic.includes('file_download');
            });
            if (dlBtn) {
                dlBtn.scrollIntoView({block: 'center'});
                return dlBtn;
            }
            const bigImgs = Array.from(container.querySelectorAll('img')).filter(im => im.getBoundingClientRect().width >= 140);
            if (bigImgs.length > 1) break;
            container = container.parentElement;
        }
        return null;
    """
    try:
        dl_btn = driver.execute_script(
            script,
            str(img_item.get("img_src") or img_item.get("src") or ""),
            str(img_item.get("card_id") or ""),
        )
        if dl_btn is None:
            return False
        try:
            dl_btn.click()
        except Exception:
            driver.execute_script("arguments[0].click();", dl_btn)
        return True
    except Exception:
        return False


def _download_flow_generated_image(
    driver: Any,
    img_item: dict[str, Any],
    download_dir: Path,
    output_path: Path,
    *,
    preferred_resolution: str = "2K",
    log_cb: Optional[Callable[[str], None]] = None,
) -> Path:
    """
    Download newly generated image from Google Flow and save strictly as a valid PNG:
      1. Direct card Download button (⬇) inside card toolbar
      2. Authenticated browser fetch (credentials: 'include')
      3. Offscreen canvas extraction
      4. requests.Session with driver cookies
      5. Context menu download fallback
    """
    log_cb = log_cb or (lambda _m: None)
    dl_dir = Path(download_dir).resolve()
    dl_dir.mkdir(parents=True, exist_ok=True)
    dest = Path(output_path).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)

    before_files = set(dl_dir.iterdir())
    img_src = str(img_item.get("img_src") or img_item.get("src") or "").strip()
    prefer_2k = "2k" in str(preferred_resolution or "2K").lower()
    res_labels = (
        ("2k", "kích thước gốc", "original", "1k")
        if prefer_2k
        else ("1k", "kích thước gốc", "original", "2k")
    )

    def _poll_dl_dir(wait_sec: float) -> Optional[Path]:
        start_wait = time.monotonic()
        while time.monotonic() - start_wait < wait_sec:
            found = _find_downloaded_image_file(dl_dir, before_files)
            if found is not None:
                saved = _save_image_bytes_as_png(found.read_bytes(), dest)
                try:
                    found.unlink(missing_ok=True)
                except OSError:
                    pass
                if saved is not None:
                    return saved
            time.sleep(0.45)
        return None

    # Method 1: Direct card Download button [ ⬇ | ↺ | 🗑 ]
    if _click_card_download_button(driver, img_item):
        time.sleep(0.45)
        if _has_open_menu_overlay(driver):
            _click_menu_option(driver, res_labels)
        saved = _poll_dl_dir(12.0)
        _dismiss_flow_overlays(driver)
        if saved is not None:
            log_cb(f"✔ Đã tải ảnh mới từ Flow (nút ⬇ {preferred_resolution}): {saved.name}")
            return saved

    # Method 2: Authenticated browser fetch (credentials: 'include')
    if img_src.startswith("data:image/") and "," in img_src:
        try:
            saved = _save_image_bytes_as_png(base64.b64decode(img_src.split(",", 1)[1]), dest)
            if saved is not None:
                return saved
        except Exception:
            pass

    if img_src:
        raw_bytes = _browser_fetch_media_bytes(driver, img_src)
        if raw_bytes:
            saved = _save_image_bytes_as_png(raw_bytes, dest)
            if saved is not None:
                log_cb(f"✔ Đã tải ảnh mới từ Flow (browser fetch): {saved.name}")
                return saved

    # Method 3: Offscreen canvas extraction
    if img_src:
        raw_canvas = _extract_image_bytes_via_canvas(driver, img_src)
        if raw_canvas:
            saved = _save_image_bytes_as_png(raw_canvas, dest)
            if saved is not None:
                log_cb(f"✔ Đã tải ảnh mới từ Flow (canvas): {saved.name}")
                return saved

    # Method 4: Direct HTTP download with driver cookies (strictly validated)
    if img_src.lower().startswith(("http://", "https://")):
        try:
            sess = requests.Session()
            for c in (driver.get_cookies() or []):
                if c.get("name"):
                    sess.cookies.set(c["name"], c.get("value", ""), domain=c.get("domain"))
            resp = sess.get(img_src, timeout=30)
            resp.raise_for_status()
            ctype = str(resp.headers.get("content-type") or "").lower()
            if "text/html" not in ctype and len(resp.content) > 2048:
                saved = _save_image_bytes_as_png(resp.content, dest)
                if saved is not None:
                    log_cb(f"✔ Đã tải ảnh mới từ Flow (URL): {saved.name}")
                    return saved
        except Exception:
            pass

    # Method 5: Context menu fallback
    opened_context_menu = False
    try:
        target_el = _locate_target_media_element(driver, img_item)
        if target_el is not None:
            try:
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", target_el)
                time.sleep(0.15)
                from selenium.webdriver.common.action_chains import ActionChains

                ActionChains(driver).move_to_element(target_el).pause(0.25).context_click(target_el).perform()
                time.sleep(0.45)
                opened_context_menu = _has_open_menu_overlay(driver)
            except Exception:
                pass

        if not opened_context_menu:
            try:
                ok_ctx = driver.execute_script("""
                    const targetImg = String(arguments[0] || '');
                    const isVis = el => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
                    const imgs = Array.from(document.querySelectorAll('img')).filter(im => !im.closest('aside, nav, header, .settings-content') && isVis(im));
                    const el = (targetImg ? imgs.find(im => (im.currentSrc || im.src || '').trim() === targetImg) : null) || imgs[imgs.length - 1];
                    if (!el) return false;
                    el.scrollIntoView({block: 'center'});
                    const r = el.getBoundingClientRect();
                    el.dispatchEvent(new MouseEvent('contextmenu', {bubbles: true, cancelable: true, button: 2, buttons: 2, clientX: r.left + r.width/2, clientY: r.top + r.height/2}));
                    return true;
                """, img_src)
                if ok_ctx:
                    time.sleep(0.45)
                    opened_context_menu = _has_open_menu_overlay(driver)
            except Exception:
                pass

        if opened_context_menu:
            dl_lbl, has_submenu = _click_menu_option(
                driver,
                ("tải xuống", "download"),
                icon_cues=("download", "file_download"),
            )
            if dl_lbl:
                time.sleep(0.45 if has_submenu else 0.35)
                _click_menu_option(driver, res_labels)
                saved = _poll_dl_dir(12.0)
                if saved is not None:
                    log_cb(f"✔ Đã tải ảnh mới từ Flow ({preferred_resolution}): {saved.name}")
                    return saved
    finally:
        if opened_context_menu:
            _dismiss_flow_overlays(driver)

    raise ProviderError("Không thể tải ảnh mới hợp lệ (PNG) đã tạo từ Google Flow.")


_FLOW_POLICY_BLOCK_RE = re.compile(
    r"this result was blocked|kết quả này đã bị chặn|bị chặn vì|prominent person|"
    r"người nổi tiếng|public figure|celebrity|violat|policy|chính sách|safety|"
    r"an toàn|inappropriate|không phù hợp|guideline|minor|child",
    re.I,
)


def _snapshot_flow_failed_card_signatures(driver: Any) -> list[tuple[str, str, str]]:
    """
    Scan visible failed/blocked cards inside <main> and return list of (sig, kind, snippet):
      - kind == 'policy' for prominent-person / policy / safety blocks (never retry / never rotate!)
      - kind == 'failed' for other transient generation failures
    """
    script = """
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const isIgnored = el => !!el.closest('aside, nav, header, .settings-content, flow-prompt-box, flow-base-prompt-box, flow-prompt-box-settings');
        const main = document.querySelector('main') || document.body;
        if (!main) return [];
        const errRe = /không thành công|this result was blocked|kết quả này đã bị chặn|bị chặn vì|prominent person|người nổi tiếng|public figure|celebrity|tạo thất bại|không thể tạo|không tạo được|failed to generate|unable to generate|couldn't generate|could not generate|something went wrong|đã xảy ra lỗi|hoạt động bất thường|unusual activity/i;
        const nodes = Array.from(main.querySelectorAll('article, li, [data-media-id], [data-tile-id], [data-id], [data-item-id], div, section'))
            .filter(el => {
                if (!isVis(el) || isIgnored(el)) return false;
                const r = el.getBoundingClientRect();
                if (r.width < 120 || r.height < 60 || r.height > 650) return false;
                const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                if (!t || t.length > 500) return false;
                return errRe.test(t);
            });
        // Keep innermost matching card per error block so we don't duplicate parent wrappers
        const innermost = nodes.filter(el => !nodes.some(other => other !== el && el.contains(other)));
        return innermost.map((el, idx) => {
            const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 260);
            const cid = (
                el.getAttribute('data-media-id') ||
                el.getAttribute('data-tile-id') ||
                el.getAttribute('data-id') ||
                el.getAttribute('data-item-id') ||
                ''
            ).trim();
            const r = el.getBoundingClientRect();
            const sig = cid ? ('id:' + cid) : ('txt:' + Math.round(r.top / 40) + ':' + txt.slice(0, 120));
            return { sig, text: txt, idx };
        });
    """
    try:
        rows = driver.execute_script(script)
    except Exception:
        return []
    if not isinstance(rows, list):
        return []
    out: list[tuple[str, str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        sig = str(row.get("sig") or "").strip()
        txt = str(row.get("text") or "").strip()
        if not sig or not txt:
            continue
        kind = "policy" if _FLOW_POLICY_BLOCK_RE.search(txt) else "failed"
        out.append((sig, kind, txt[:180]))
    return out


class VeoFlowProvider(IProvider):
    """
    Provider kết nối Google Flow (Veo 3 / Veo 3.1 / Veo 2 & Nano Banana 3) cho Tạo Video Playlist (AI).
    - Dùng chung VeoFlowAccountStore với Veo 3 Flow Studio (Chrome Profile hoặc Cookie).
    - Hỗ trợ Bước 1: vẽ lại ảnh thumbnail mới từ thumbnail YouTube bằng model ảnh (Nano Banana 3 - 2K - Cao).
    - Hỗ trợ Bước 2: tạo video từ ảnh mới ở chế độ 'frames' (Khung hình / Bắt đầu) hoặc 'ingredients' khi không có ảnh.
    - Tự động chuyển về Veo 3.1 - Lite [Lower Priority] khi hết tín dụng và xoay vòng tài khoản khả dụng.
    """

    def __init__(
        self,
        model: str = "Veo 3.1 - Lite [Lower Priority]",
        account_id: str = "",
        resolution: str = "1080p",
        headless: bool = False,
        image_model: str = "Nano Banana 3",
        image_resolution: str = "2K",
        image_thinking: str = "Cao",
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
        self.image_model = str(image_model or "").strip() or VEO_FLOW_IMAGE_MODELS[0]
        self.image_resolution = "1K" if str(image_resolution or "2K").strip().upper() == "1K" else "2K"
        self.image_thinking = str(image_thinking or "Cao").strip() or "Cao"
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
        self._applied_settings_key: Optional[tuple[str, ...]] = None

        self._known_video_keys: set[str] = set()
        self._known_failed_cards: int = 0
        self._known_blocked_card_sigs: set[str] = set()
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
                for sig, _k, _sn in _snapshot_flow_failed_card_signatures(self._driver):
                    self._known_blocked_card_sigs.add(sig)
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
        self._known_blocked_card_sigs.clear()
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
            self._known_blocked_card_sigs = {
                sig for sig, _k, _sn in _snapshot_flow_failed_card_signatures(driver)
            }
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

    def _snapshot_error_baselines(self, driver: Any) -> None:
        self._known_failed_cards, _ = count_flow_failed_cards(driver)
        for sig, _k, _sn in _snapshot_flow_failed_card_signatures(driver):
            self._known_blocked_card_sigs.add(sig)

    def _check_driver_errors(self, driver: Any) -> tuple[str, str]:
        """Combine check_flow_page_errors with new blocked/prominent-person card detection."""
        for sig, kind, snippet in _snapshot_flow_failed_card_signatures(driver):
            if sig in self._known_blocked_card_sigs:
                continue
            self._known_blocked_card_sigs.add(sig)
            if kind == "policy":
                return (
                    "policy",
                    f"Google Flow chặn tạo kết quả (chính sách / gương mặt người nổi tiếng): {snippet}",
                )
            return ("unusual_activity", snippet)
        return check_flow_page_errors(driver, known_failed_cards=self._known_failed_cards)

    def _ensure_settings_applied(
        self,
        driver: Any,
        flow_settings: VeoFlowSettings,
        *,
        force: bool = False,
        progress: Optional[Callable[[int, str], None]] = None,
    ) -> dict[str, Any]:
        key = ("video", flow_settings.model, flow_settings.mode, flow_settings.aspect_ratio, flow_settings.duration)
        if not force and self._applied_settings_key == key:
            return {"model": self._effective_model}

        applied = _apply_flow_video_settings(
            driver,
            flow_settings,
            log_cb=lambda m: self._emit_progress(progress, 20, m),
        )
        need_retry = not applied or (
            is_lower_priority_veo_model(flow_settings.model)
            and not is_lower_priority_veo_model(str((applied or {}).get("model") or ""))
        )
        if need_retry:
            time.sleep(1.0)
            applied = _apply_flow_video_settings(
                driver,
                flow_settings,
                log_cb=lambda m: self._emit_progress(progress, 20, m),
            )

        self._lower_priority_verified = is_lower_priority_veo_model(str((applied or {}).get("model") or ""))
        self._applied_settings_key = key
        return applied or {}

    def _ensure_image_settings_applied(
        self,
        driver: Any,
        aspect_ratio: str,
        *,
        force: bool = False,
        progress: Optional[Callable[[int, str], None]] = None,
    ) -> dict[str, Any]:
        key = ("image", self.image_model, aspect_ratio, self.image_resolution, self.image_thinking)
        if not force and self._applied_settings_key == key:
            return {"model": self.image_model}

        applied = _apply_flow_image_settings(
            driver,
            aspect_ratio=aspect_ratio,
            image_model=self.image_model,
            image_resolution=self.image_resolution,
            image_thinking=self.image_thinking,
            log_cb=lambda m: self._emit_progress(progress, 20, m),
        )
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
        applied_fb = _apply_flow_video_settings(
            driver,
            fb_settings,
            log_cb=lambda m: self._emit_progress(progress, 24, m),
        )
        chosen_fb = str((applied_fb or {}).get("model") or "")
        if is_lower_priority_veo_model(chosen_fb):
            self._effective_model = VEO_LOW_PRIORITY_FALLBACK_MODEL
            self._lower_priority_verified = True
            self._applied_settings_key = (
                "video",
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

    def _with_account_session(
        self,
        operation: Callable[[Any, VeoFlowAccount], Path],
        *,
        progress: Optional[Callable[[int, str], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
        action_label: str = "xử lý trên Google Flow",
    ) -> Path:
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
                return operation(driver, account)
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
                raise ProviderError(f"Lỗi {action_label} ({account.name}): {exc}") from exc

    def _run_image_redesign_on_driver(
        self,
        driver: Any,
        reference_image: Path,
        prompt: str,
        aspect_ratio: str,
        final_dest: Path,
        progress: Optional[Callable[[int, str], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> Path:
        unusual_f5_count = 0
        clean_prompt = str(prompt or "").strip() or DEFAULT_FLOW_IMAGE_REDESIGN_PROMPT
        ref_path = Path(reference_image).resolve()

        while True:
            if cancelled and cancelled():
                raise ProviderError("Tác vụ đã bị dừng bởi người dùng.")

            was_on_dashboard = _has_new_project_button(driver)
            if not ensure_flow_project_workspace(
                driver,
                start_url=self.start_url,
                create_new_project=False,
                log_cb=lambda m: self._emit_progress(progress, 18, m),
            ):
                raise ProviderError("Không tìm thấy khung nhập prompt trên Google Flow.")

            self._emit_progress(progress, 22, f"Đang tải ảnh gốc '{ref_path.name}' lên Google Flow ({self.image_model})...")
            attached = _attach_image_to_flow_composer(
                driver,
                ref_path,
                mode="image",
                log_cb=lambda m: self._emit_progress(progress, 22, m),
            )
            if not attached:
                raise ProviderError(
                    f"Không thể đính kèm ảnh gốc '{ref_path.name}' lên Google Flow để tạo ảnh mới."
                )

            self._ensure_image_settings_applied(driver, aspect_ratio, force=was_on_dashboard, progress=progress)

            # Snapshot ALL existing <main> items & failed cards AFTER upload and IMMEDIATELY BEFORE submit
            # so uploaded reference cards or old blocked cards are NEVER mistaken for new output/errors.
            for base_v in snapshot_flow_videos(driver):
                self._known_video_keys.update(_video_item_identifiers(base_v))
            self._snapshot_error_baselines(driver)

            self._emit_progress(progress, 26, f"Đang gửi prompt tạo ảnh mới ({self.image_model} • {self.image_resolution})...")
            if not _fill_flow_prosemirror_prompt(driver, clean_prompt):
                raise ProviderError("Không thể điền prompt tạo ảnh mới trên Google Flow.")
            time.sleep(0.35)
            if not _submit_flow_prompt_button(driver, timeout=15.0, had_attached_image=True):
                raise ProviderError("Không bấm được nút Tạo ảnh trên Google Flow.")
            _wait_composer_cleared(driver, timeout=1.0)

            err_kind, err_msg = self._check_driver_errors(driver)
            if err_kind in ("quota", "credits_dialog"):
                raise VeoQuotaExceededError(err_msg)
            if err_kind == "session":
                raise VeoSessionExpiredError(err_msg)
            if err_kind == "policy":
                raise VeoPromptRejectedError(err_msg)
            if err_kind == "unusual_activity":
                if has_interactive_captcha_challenge(driver):
                    raise VeoSessionExpiredError(
                        "Phát hiện xác minh CAPTCHA tương tác trên Google Flow — dừng tài khoản này để chuyển TK khác."
                    )
                unusual_f5_count += 1
                if unusual_f5_count > self.max_unusual_retries:
                    raise VeoQuotaExceededError(
                        f"Google Flow liên tục báo hoạt động bất thường khi tạo ảnh sau {self.max_unusual_retries} lần F5."
                    )
                time.sleep(min(15.0, 3.0 * unusual_f5_count))
                flow_dummy = self._build_flow_settings(self.model, "ingredients", aspect_ratio, "8 giây")
                ok_rec = recover_flow_workspace_via_f5(
                    driver,
                    flow_dummy,
                    start_url=self.start_url,
                    log_cb=lambda m: self._emit_progress(progress, 26, m),
                )
                if not ok_rec:
                    raise VeoSessionExpiredError("Không khôi phục được Google Flow sau khi F5.")
                self._applied_settings_key = None
                self._snapshot_error_baselines(driver)
                continue

            start_wait = time.monotonic()
            img_timeout = min(self.generation_timeout, 240.0)
            target_img_item: Optional[dict[str, Any]] = None
            retry_after_recovery = False

            while time.monotonic() - start_wait < img_timeout:
                if cancelled and cancelled():
                    raise ProviderError("Tác vụ đã bị dừng bởi người dùng.")

                err_kind, err_msg = self._check_driver_errors(driver)
                if err_kind in ("quota", "credits_dialog"):
                    raise VeoQuotaExceededError(err_msg)
                if err_kind == "session":
                    raise VeoSessionExpiredError(err_msg)
                if err_kind == "policy":
                    raise VeoPromptRejectedError(err_msg)
                if err_kind == "unusual_activity":
                    if has_interactive_captcha_challenge(driver):
                        raise VeoSessionExpiredError(
                            "Phát hiện xác minh CAPTCHA tương tác trên Google Flow — dừng tài khoản này để chuyển TK khác."
                        )
                    unusual_f5_count += 1
                    if unusual_f5_count > self.max_unusual_retries:
                        raise VeoQuotaExceededError(
                            f"Google Flow liên tục báo hoạt động bất thường khi tạo ảnh sau {self.max_unusual_retries} lần F5."
                        )
                    time.sleep(min(15.0, 3.0 * unusual_f5_count))
                    flow_dummy = self._build_flow_settings(self.model, "ingredients", aspect_ratio, "8 giây")
                    ok_rec = recover_flow_workspace_via_f5(
                        driver,
                        flow_dummy,
                        start_url=self.start_url,
                        log_cb=lambda m: self._emit_progress(progress, 30, m),
                    )
                    if not ok_rec:
                        raise VeoSessionExpiredError("Không khôi phục được Google Flow sau khi F5.")
                    self._applied_settings_key = None
                    self._snapshot_error_baselines(driver)
                    retry_after_recovery = True
                    break

                all_items = snapshot_flow_videos(driver)
                new_images = [
                    it for it in all_items
                    if str(it.get("img_src") or it.get("src") or "").strip()
                    and not bool(it.get("loading") or it.get("uploading"))
                    and not (self._known_video_keys & _video_item_identifiers(it))
                ]
                if new_images:
                    target_img_item = new_images[0]
                    break

                elapsed = int(time.monotonic() - start_wait)
                pct = min(80, int(28 + (elapsed / 60.0) * 52))
                self._emit_progress(
                    progress,
                    pct,
                    f"Google Flow đang vẽ lại ảnh ({self.image_model} • {self.image_resolution}) • {elapsed}s...",
                )
                time.sleep(2.0)

            if retry_after_recovery:
                continue

            if target_img_item is None:
                raise ProviderError(
                    f"Quá thời gian chờ ({int(img_timeout)}s) nhưng Google Flow chưa tạo xong ảnh mới."
                )

            dl_dir = self._download_dir
            if dl_dir is None:
                dl_dir = Path(tempfile.mkdtemp(prefix="veo_playlist_dl_", dir=CACHE_DIR))
                self._download_dir = dl_dir

            try:
                saved = _download_flow_generated_image(
                    driver,
                    target_img_item,
                    dl_dir,
                    final_dest,
                    preferred_resolution=self.image_resolution,
                    log_cb=lambda m: self._emit_progress(progress, 92, m),
                )
            finally:
                # Always mark the generated image card as consumed so Stage 2 (Veo video) never picks it up!
                self._known_video_keys.update(_video_item_identifiers(target_img_item))
                _mark_video_card_downloaded(driver, target_img_item)

            self._emit_progress(progress, 100, f"Đã tạo xong ảnh mới ({self.image_model}): {saved.name}")
            return saved

    def redesign_image(
        self,
        reference_image: Path,
        prompt: str,
        width: int = 1280,
        height: int = 704,
        output_path: Optional[Path] = None,
        progress: Optional[Callable[[int, str], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> Path:
        """Stage 1: Upload reference thumbnail to Google Flow Image mode (Nano Banana 3 - 2K - Cao) and download redesigned PNG."""
        ok, msg = self.check_health()
        if not ok:
            raise CookieExpiredError(msg)

        final_dest = (
            Path(output_path).resolve()
            if output_path
            else Path(tempfile.mktemp(prefix="flow_img_", suffix=".png", dir=CACHE_DIR))
        )
        final_dest.parent.mkdir(parents=True, exist_ok=True)
        aspect_ratio = _map_resolution_to_aspect_ratio(width, height)

        return self._with_account_session(
            lambda driver, _acc: self._run_image_redesign_on_driver(
                driver=driver,
                reference_image=reference_image,
                prompt=prompt,
                aspect_ratio=aspect_ratio,
                final_dest=final_dest,
                progress=progress,
                cancelled=cancelled,
            ),
            progress=progress,
            cancelled=cancelled,
            action_label="tạo ảnh mới trên Google Flow",
        )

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
                attached = _attach_image_to_flow_composer(
                    driver,
                    Path(image_path),
                    mode="frames",
                    log_cb=lambda m: self._emit_progress(progress, 22, m),
                )
                if not attached:
                    raise ProviderError(
                        f"Không thể đính kèm ảnh thumbnail '{Path(image_path).name}' lên Google Flow."
                    )

            # Snapshot ALL existing <main> items & failed cards AFTER upload and IMMEDIATELY BEFORE submit
            # so uploaded reference images or old blocked cards are NEVER mistaken for new output/errors.
            for base_v in snapshot_flow_videos(driver):
                self._known_video_keys.update(_video_item_identifiers(base_v))
            self._snapshot_error_baselines(driver)

            self._emit_progress(progress, 26, f"Đang gửi prompt lên Google Flow ({self._effective_model})...")
            if not _fill_flow_prosemirror_prompt(driver, prompt):
                raise ProviderError("Không thể điền prompt vào ô nhập Google Flow.")
            time.sleep(0.35)
            if not _submit_flow_prompt_button(driver, timeout=15.0, had_attached_image=has_ref_image):
                raise ProviderError("Không bấm được nút Tạo/Gửi prompt trên Google Flow.")
            composer_cleared = bool(_wait_composer_cleared(driver, timeout=1.0))

            err_kind, err_msg = self._check_driver_errors(driver)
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
                self._snapshot_error_baselines(driver)
                continue

            # Poll until a new ready video appears
            start_wait = time.monotonic()
            target_video: Optional[dict[str, Any]] = None
            retry_after_recovery = False

            while time.monotonic() - start_wait < self.generation_timeout:
                if cancelled and cancelled():
                    raise ProviderError("Tác vụ đã bị dừng bởi người dùng.")

                err_kind, err_msg = self._check_driver_errors(driver)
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
                    self._snapshot_error_baselines(driver)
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

            try:
                raw_dl = download_flow_video_1080p(
                    driver,
                    target_video,
                    dl_dir,
                    target_resolution=self.resolution,
                    timeout=self.download_timeout,
                    cancel_check=cancelled,
                    log_cb=lambda m: self._emit_progress(progress, 90, m),
                )
            except Exception as dl_exc:
                # Fallback: browser-authenticated fetch (matching phoma's credentials:'include' pattern)
                vid_url = str(
                    target_video.get("resolved_src")
                    or target_video.get("video_src")
                    or target_video.get("src")
                    or ""
                ).strip()
                raw_bytes = _browser_fetch_media_bytes(driver, vid_url) if vid_url.lower().startswith(("http://", "https://", "blob:")) else None
                if raw_bytes:
                    raw_dl = dl_dir / f"flow_fetch_{int(time.time() * 1000)}.mp4"
                    raw_dl.write_bytes(raw_bytes)
                    self._emit_progress(progress, 92, f"✔ Đã tải video qua phiên trình duyệt: {raw_dl.name}")
                else:
                    raise dl_exc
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

        return self._with_account_session(
            lambda driver, acc: self._run_job_on_driver(
                driver=driver,
                account=acc,
                image_path=image_path,
                prompt=prompt,
                has_ref_image=has_ref_image,
                mode=mode,
                aspect_ratio=aspect_ratio,
                duration=duration,
                final_dest=final_dest,
                progress=progress,
                cancelled=cancelled,
            ),
            progress=progress,
            cancelled=cancelled,
            action_label="tạo video trên Google Flow",
        )
