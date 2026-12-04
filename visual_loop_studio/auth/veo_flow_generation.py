"""Automation engine, 1080p downloader/upscaler, and multi-account batch runner for Google Flow (Veo 3)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import requests
from PySide6.QtCore import QThread, Signal

from auth.veo_flow_auth import (
    VEO_FLOW_START_URL,
    VeoFlowAccount,
    _cookies_target_flow_google_com_only,
    account_uses_saved_profile,
    clean_chrome_profile_locks,
    create_veo_flow_chrome_driver,
    inject_veo_flow_cookies,
    is_veo_flow_host,
    profile_has_saved_session,
    wait_for_veo_flow_login,
)
from render.ffprobe import probe_media
from utils.paths import CACHE_DIR
from utils.process import hidden_process_kwargs


class VeoQuotaExceededError(RuntimeError):
    """Raised when a Google Flow account runs out of credits or hits rate limits."""


class VeoSessionExpiredError(RuntimeError):
    """Raised when the Google session expires or redirects to login."""


class VeoPromptRejectedError(RuntimeError):
    """Raised when a specific prompt fails Flow safety/policy moderation."""


@dataclass
class VeoFlowSettings:
    start_url: str = VEO_FLOW_START_URL
    model: str = "Veo 3.1 - Lite [Lower Priority]"
    mode: str = "ingredients"  # "ingredients" ("Thành phần") | "frames" ("Khung hình")
    aspect_ratio: str = "16:9"  # "16:9" | "9:16"
    duration: str = "8 giây"  # "4 giây" | "6 giây" | "8 giây"
    outputs_per_prompt: int = 1  # 1..4
    target_resolution: str = "1080p"  # "1080p" | "720p"
    ensure_1080p_ffmpeg: bool = True
    style_suffix: str = ""
    generation_timeout: float = 900.0
    download_timeout: float = 240.0
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"


def parse_prompt_lines(raw_text: str) -> list[str]:
    """Split line-separated prompts while ignoring empty lines."""
    return [line.strip() for line in str(raw_text or "").splitlines() if line.strip()]


def compose_veo_prompt(prompt_text: str, style_suffix: str = "") -> str:
    """Append optional shared style suffix to a prompt without duplicating it."""
    base = str(prompt_text or "").strip()
    suffix = str(style_suffix or "").strip()
    if not base:
        return ""
    if not suffix:
        return base
    if suffix.casefold() in base.casefold():
        return base
    sep = " " if base.endswith((",", ".", ";", ":")) else ", "
    return f"{base}{sep}{suffix}"


def _slugify_prompt(prompt_text: str, max_len: int = 42) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", str(prompt_text or "").strip())
    slug = re.sub(r"[^\w\-\.]+", "_", cleaned).strip("_")
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("_")
    return slug or "video"


def build_veo_output_path(
    output_dir: Path,
    prompt_id: int,
    prompt_text: str,
    variant_index: int = 1,
    total_variants: int = 1,
) -> Path:
    """Build standardized output filename compatible with Resume scanning."""
    slug = _slugify_prompt(prompt_text)
    if int(total_variants or 1) > 1:
        filename = f"Prompt{int(prompt_id):04d}_v{int(variant_index)}_{slug}.mp4"
    else:
        filename = f"Prompt{int(prompt_id):04d}_{slug}.mp4"
    return Path(output_dir) / filename


def scan_completed_prompt_ids(output_dir: Path | str, outputs_per_prompt: int = 1) -> set[int]:
    """Scan output directory for completed Prompt####_*.mp4 files > 10 KB."""
    root = Path(output_dir)
    if not root.is_dir():
        return set()
    needed = max(1, int(outputs_per_prompt or 1))
    counts: Counter[int] = Counter()
    for f in root.iterdir():
        try:
            if not f.is_file() or f.stat().st_size <= 10240:
                continue
        except OSError:
            continue
        m = re.match(r"^Prompt(\d{1,6})_.*\.(mp4|mov|webm|mkv)$", f.name, re.I)
        if m:
            counts[int(m.group(1))] += 1
    return {pid for pid, cnt in counts.items() if cnt >= needed}


def is_veo_quota_exhausted(text: str) -> bool:
    """Detect Google Flow quota/credit exhaustion without false-positiving on free 0-credit notices."""
    if not text:
        return False
    cleaned = text.lower()
    # Explicitly ignore Flow's standard info label: "Quá trình tạo sẽ tốn 0 tín dụng" / "will cost 0 credits"
    cleaned = re.sub(r"(?:sẽ\s*tốn|tốn|cost|costs|uses?)\s*0\s*(?:tín dụng|credits?)", " ", cleaned)
    cleaned = re.sub(r"\bfree\s*\(0\s*(?:tín dụng|credits?)\)", " ", cleaned)

    markers = (
        "không đủ tín dụng",
        "hết tín dụng",
        "hết lượt tạo",
        "not enough credits",
        "out of credits",
        "insufficient credits",
        "no credits left",
        "0 credits remaining",
        "còn 0 tín dụng",
        "credit limit",
        "daily limit reached",
        "reached your daily limit",
        "quota exceeded",
        "too many requests",
        "rate limit exceeded",
        "upgrade to continue",
        "nâng cấp gói",
    )
    return any(m in cleaned for m in markers)


def is_veo_policy_error(text: str) -> bool:
    """Detect Flow safety/policy prompt rejection messages."""
    if not text:
        return False
    lower = text.lower()
    markers = (
        "violat",
        "policy",
        "chính sách",
        "safety",
        "an toàn",
        "moderation",
        "inappropriate",
        "không phù hợp",
        "unable to generate",
        "couldn't generate",
        "could not generate",
        "failed to generate",
        "không thể tạo",
        "tạo thất bại",
        "something went wrong",
        "đã xảy ra lỗi",
    )
    return any(m in lower for m in markers)


def is_veo_session_expired(url: str, text: str) -> bool:
    """Detect whether the Flow tab got signed out or redirected to Google login."""
    u = str(url or "").lower()
    if "accounts.google.com" in u:
        return True
    lower = str(text or "").lower()
    markers = (
        "sign in with google",
        "đăng nhập bằng google",
        "continue with google",
        "session expired",
        "phiên đã hết hạn",
        "đăng nhập để tiếp tục",
        "sign in to continue",
    )
    return any(m in lower for m in markers)


def _normalize_model_text(text: str) -> str:
    return re.sub(r"[^a-z0-9.]+", " ", str(text or "").lower()).strip()


def match_model_option_score(option_text: str, desired_model: str) -> int:
    """Score how closely a UI dropdown option matches the desired Veo model name."""
    opt_norm = _normalize_model_text(option_text)
    des_norm = _normalize_model_text(desired_model)
    if not opt_norm or not des_norm:
        return 0
    if opt_norm == des_norm:
        return 1000

    score = 0
    if des_norm in opt_norm:
        score += 650
    elif opt_norm in des_norm and len(opt_norm) >= 6:
        score += 350

    opt_tokens = set(opt_norm.split())
    des_tokens = set(des_norm.split())
    common = opt_tokens & des_tokens
    score += len(common) * 40

    # Key distinguishing tokens must align or be penalized so "Lite" doesn't match "Fast"
    distinguishers = ("lite", "fast", "quality", "lower", "priority", "3.1", "3", "2")
    for tok in distinguishers:
        in_des = tok in des_tokens
        in_opt = tok in opt_tokens
        if in_des and in_opt:
            score += 90
        elif in_des != in_opt:
            score -= 70

    # Bonus for shorter tighter matches when base score ties
    score -= min(30, abs(len(opt_norm) - len(des_norm)) // 4)
    return max(0, score)


def dismiss_flow_popups(driver: Any) -> None:
    """Best-effort dismissal of onboarding/cookie banners without closing settings popovers."""
    script = """
        const btns = Array.from(document.querySelectorAll('button, [role="button"]')).filter(el => {
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        });
        for (const b of btns) {
            const t = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).trim().toLowerCase();
            if (
                t === 'got it' ||
                t === 'đã hiểu' ||
                t === 'accept all' ||
                t === 'chấp nhận tất cả' ||
                t === 'skip' ||
                t === 'bỏ qua'
            ) {
                try { b.click(); } catch(e) {}
            }
        }
    """
    try:
        driver.execute_script(script)
    except Exception:
        pass


def _composer_visible(driver: Any) -> bool:
    script = """
        const isSidebar = el => !!el.closest('aside, nav');
        const nodes = Array.from(document.querySelectorAll('textarea, [contenteditable="true"][role="textbox"], [contenteditable="true"]'));
        return nodes.some(el => {
            if (isSidebar(el)) return false;
            const ph = ((el.getAttribute('placeholder') || '') + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
            if (ph.includes('search') || ph.includes('tìm kiếm')) return false;
            const r = el.getBoundingClientRect();
            return r.width > 60 && r.height > 18;
        });
    """
    try:
        return bool(driver.execute_script(script))
    except Exception:
        return False


def _has_new_project_button(driver: Any) -> bool:
    """Return True if Google Flow dashboard's 'Dự án mới' / 'New project' button is visible."""
    script = """
        const stripIcons = (el) => {
            try {
                const clone = el.cloneNode(true);
                clone.querySelectorAll('mat-icon, .mat-icon, .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols, svg').forEach(n => n.remove());
                return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            } catch (e) {
                return (el.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            }
        };
        const isVis = (el) => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const exactBtns = Array.from(document.querySelectorAll('button.new-project-button, button[mat-fab].new-project-button'));
        if (exactBtns.some(isVis)) return true;
        const els = Array.from(document.querySelectorAll('button, a, [role="button"]')).filter(el => !el.closest('aside, nav') && isVis(el));
        return els.some(el => {
            const t = stripIcons(el);
            const aria = (el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            return (
                t === 'dự án mới' || aria === 'dự án mới' ||
                t === 'new project' || aria === 'new project' ||
                t === 'tạo dự án mới' || aria === 'tạo dự án mới'
            );
        });
    """
    try:
        return bool(driver.execute_script(script))
    except Exception:
        return False


def ensure_flow_project_workspace(
    driver: Any,
    start_url: str = VEO_FLOW_START_URL,
    log_cb: Callable[[str], None] | None = None,
    *,
    create_new_project: bool = False,
) -> bool:
    """Ensure the browser is inside an active Google Flow project workspace with composer visible."""
    log_cb = log_cb or (lambda _m: None)
    cur_url = str(getattr(driver, "current_url", "") or "")
    if not is_veo_flow_host(cur_url):
        driver.get(start_url or VEO_FLOW_START_URL)
        time.sleep(2.5)
        cur_url = str(getattr(driver, "current_url", "") or "")

    dismiss_flow_popups(driver)
    in_project_url = "/project/" in cur_url.lower()
    has_new_btn = _has_new_project_button(driver)

    if not create_new_project and not has_new_btn and _composer_visible(driver):
        return True

    if create_new_project and not has_new_btn and not (in_project_url and _composer_visible(driver)):
        hyd_deadline = time.monotonic() + 8.0
        while time.monotonic() < hyd_deadline:
            has_new_btn = _has_new_project_button(driver)
            cur_url = str(getattr(driver, "current_url", "") or "")
            in_project_url = "/project/" in cur_url.lower()
            if has_new_btn or (in_project_url and _composer_visible(driver)):
                break
            time.sleep(0.5)

    click_project_script = """
        const stripIcons = (el) => {
            try {
                const clone = el.cloneNode(true);
                clone.querySelectorAll('mat-icon, .mat-icon, .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols, svg').forEach(n => n.remove());
                return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
            } catch (e) {
                return (el.innerText || '').replace(/\\s+/g, ' ').trim();
            }
        };
        const isVis = (el) => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const doClick = (el, label) => {
            el.scrollIntoView({block: 'center'});
            try { el.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true})); } catch (e) {}
            try { el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true})); } catch (e) {}
            try { el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true})); } catch (e) {}
            el.click();
            return label || 'Dự án mới';
        };
        const primaryBtns = Array.from(document.querySelectorAll('button.new-project-button, button[mat-fab].new-project-button')).filter(isVis);
        if (primaryBtns.length) {
            return doClick(primaryBtns[0], stripIcons(primaryBtns[0]) || 'Dự án mới');
        }
        const targets = ['dự án mới', 'new project', 'tạo dự án mới', 'tạo dự án', 'create with flow', 'tạo bằng flow', 'start creating'];
        const els = Array.from(document.querySelectorAll('button, a, [role="button"]')).filter(el => !el.closest('aside, nav') && isVis(el));
        for (const t of targets) {
            const found = els.find(el => {
                const clean = stripIcons(el).toLowerCase();
                const aria = (el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                return clean.includes(t) || aria.includes(t);
            });
            if (found) {
                return doClick(found, stripIcons(found) || found.getAttribute('aria-label') || t);
            }
        }
        return '';
    """

    def _try_click_new_project() -> str:
        try:
            lbl = str(driver.execute_script(click_project_script) or "")
            if lbl:
                return lbl
        except Exception:
            pass
        try:
            from selenium.webdriver.common.by import By

            for elem in driver.find_elements(By.CSS_SELECTOR, "button.new-project-button"):
                if elem.is_displayed() and elem.is_enabled():
                    elem.click()
                    return "Dự án mới"
        except Exception:
            pass
        return ""

    clicked_new_project = False
    clicked_label = _try_click_new_project()
    if clicked_label:
        clicked_new_project = True
        log_cb(f"📂 Đã bấm nút '{clicked_label}' để tạo dự án mới.")

    deadline = time.monotonic() + 25.0
    while time.monotonic() < deadline:
        dismiss_flow_popups(driver)
        if "accounts.google.com" in str(getattr(driver, "current_url", "") or "").lower():
            raise VeoSessionExpiredError("Phiên Google đã chuyển hướng về trang đăng nhập.")
        if not clicked_new_project and _has_new_project_button(driver):
            lbl2 = _try_click_new_project()
            if lbl2:
                clicked_new_project = True
                log_cb(f"📂 Đã bấm nút '{lbl2}' để tạo dự án mới.")
        if not _has_new_project_button(driver) and _composer_visible(driver):
            time.sleep(1.2)
            return True
        time.sleep(0.8)
    return (not _has_new_project_button(driver)) and _composer_visible(driver)


def _is_settings_popover_open(driver: Any) -> bool:
    """Return True if Google Flow's composer settings overlay (.settings-content) is open."""
    check_open_js = """
        const isVis = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const panel = Array.from(document.querySelectorAll('div.settings-content, .settings-content')).find(isVis);
        if (panel && panel.querySelector('flow-toggles, mat-button-toggle, button.mat-button-toggle-button, button[aria-label="Chọn nhóm mô hình"]')) {
            return true;
        }
        const btns = Array.from(document.querySelectorAll('button[role="radio"], button, [role="tab"]'))
            .filter(el => !el.closest('aside, nav') && isVis(el));
        const texts = btns.map(b => (b.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase());
        return (
            texts.some(t => /(^|\\s)16:9(\\s|$)/.test(t) || /(^|\\s)9:16(\\s|$)/.test(t)) &&
            texts.some(t => /(^|\\s)x[1-4](\\s|$)/.test(t))
        );
    """
    try:
        return bool(driver.execute_script(check_open_js))
    except Exception:
        return False


def _open_settings_popover(driver: Any) -> bool:
    """Click the Flow composer settings pill/button to reveal .settings-content."""
    if _is_settings_popover_open(driver):
        return True

    open_js = """
        const stripIcons = (el) => {
            try {
                const clone = el.cloneNode(true);
                clone.querySelectorAll('mat-icon, .mat-icon, .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols, svg').forEach(n => n.remove());
                return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            } catch (e) {
                return (el.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            }
        };
        const isVis = (el) => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const isRejectedComposerBtn = (b, txt, aria) => {
            const combined = (txt + ' ' + aria).trim();
            if (/\\b(add|attach|upload|tải lên|mute|volume|sound|âm thanh|mic|arrow_forward|send|submit|gửi)\\b/.test(combined)) return true;
            if (txt === '+' || txt === 'tạo' || aria === 'tạo') return true;
            return false;
        };
        const isSummaryText = (txt) => (
            (txt.includes('video') || txt.includes('hình ảnh') || txt.includes('image') || txt.includes('veo') || txt.includes('imagen') || txt.includes('nano')) &&
            (txt.includes('720p') || txt.includes('1080p') || txt.includes('giây') || txt.includes('sec') || txt.includes('16:9') || txt.includes('9:16') || /\\bx[1-4]\\b/.test(txt) || txt.includes('·'))
        );

        const isSidebar = el => !!el.closest('aside, nav, header');
        const cands = Array.from(document.querySelectorAll('textarea, [contenteditable="true"][role="textbox"], [contenteditable="true"]'))
            .filter(el => {
                if (isSidebar(el)) return false;
                const ph = ((el.getAttribute('placeholder') || '') + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
                if (ph.includes('search') || ph.includes('tìm kiếm')) return false;
                return isVis(el);
            });
        const composer = cands[cands.length - 1];
        if (composer) {
            let parent = composer.parentElement;
            for (let depth = 0; depth < 6 && parent && !['BODY', 'MAIN', 'HEADER', 'NAV', 'ASIDE'].includes(parent.tagName); depth++) {
                const btns = Array.from(parent.querySelectorAll('button, [role="button"]')).filter(b => {
                    if (isSidebar(b) || !isVis(b)) return false;
                    const t = stripIcons(b);
                    const aria = (b.getAttribute('aria-label') || '').toLowerCase();
                    return !isRejectedComposerBtn(b, t, aria);
                });
                const p1 = btns.find(b => isSummaryText(stripIcons(b)));
                if (p1) {
                    p1.scrollIntoView({block: 'center'});
                    p1.click();
                    return true;
                }
                const p2 = btns.find(b => {
                    const hasPopup = b.getAttribute('aria-haspopup');
                    return hasPopup === 'menu' || hasPopup === 'dialog' || b.classList.contains('mat-mdc-menu-trigger');
                });
                if (p2) {
                    p2.scrollIntoView({block: 'center'});
                    p2.click();
                    return true;
                }
                parent = parent.parentElement;
            }
        }

        // Strict fallback: bottom half of viewport ONLY (never header gear icons)
        const vh = window.innerHeight || 900;
        const bottomBtns = Array.from(document.querySelectorAll('button, [role="button"]')).filter(b => {
            if (isSidebar(b) || !isVis(b)) return false;
            const r = b.getBoundingClientRect();
            return r.top > vh * 0.50;
        });
        const fb = bottomBtns.find(b => {
            const t = stripIcons(b);
            return /(video|hình ảnh|image|veo|imagen|nano)/.test(t) && /(720p|1080p|giây|sec|16:9|9:16|\\bx[1-4]\\b|·)/.test(t);
        });
        if (fb) {
            fb.scrollIntoView({block: 'center'});
            fb.click();
            return true;
        }
        return false;
    """
    for _attempt in range(3):
        try:
            if driver.execute_script(open_js):
                wait_deadline = time.monotonic() + 2.5
                while time.monotonic() < wait_deadline:
                    if _is_settings_popover_open(driver):
                        return True
                    time.sleep(0.25)
        except Exception:
            pass
        time.sleep(0.8)
    return _is_settings_popover_open(driver)


def _click_settings_toggle(
    driver: Any,
    group_aria_labels: tuple[str, ...],
    option_labels: tuple[str, ...],
) -> str:
    """Click an option button inside Google Flow's Angular `<flow-toggles>` inside `.settings-content`."""
    script = """
        const groupTargets = arguments[0].map(s => s.toLowerCase().trim());
        const optTargets = arguments[1].map(s => s.toLowerCase().trim());
        const isVis = (el) => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const getBtnLabel = (btn) => {
            const toggleTxt = btn.querySelector('.toggle-text');
            if (toggleTxt) {
                return (toggleTxt.innerText || toggleTxt.textContent || '').replace(/\\s+/g, ' ').trim();
            }
            try {
                const clone = btn.cloneNode(true);
                clone.querySelectorAll('mat-icon, .mat-icon, .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols, svg').forEach(n => n.remove());
                return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
            } catch (e) {
                return (btn.innerText || '').replace(/\\s+/g, ' ').trim();
            }
        };
        const isChecked = (btn) => {
            if (btn.getAttribute('aria-checked') === 'true') return true;
            const host = btn.closest('mat-button-toggle');
            return Boolean(host && host.classList.contains('mat-button-toggle-checked'));
        };

        const root = Array.from(document.querySelectorAll('.settings-content')).find(isVis) || document;
        let candidates = [];
        const groups = Array.from(root.querySelectorAll('flow-toggles'));
        for (const g of groups) {
            const gAria = (g.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            if (gAria && groupTargets.some(gt => gAria === gt || gAria.includes(gt))) {
                candidates = Array.from(g.querySelectorAll('button.mat-button-toggle-button, button[role="radio"]')).filter(isVis);
                if (candidates.length) break;
            }
        }
        if (!candidates.length) {
            candidates = Array.from(root.querySelectorAll('button.mat-button-toggle-button, button[role="radio"]')).filter(isVis);
        }

        let chosen = null;
        let chosenLabel = '';
        for (const ot of optTargets) {
            chosen = candidates.find(b => getBtnLabel(b).toLowerCase() === ot);
            if (chosen) {
                chosenLabel = getBtnLabel(chosen);
                break;
            }
        }
        if (!chosen) {
            for (const ot of optTargets) {
                chosen = candidates.find(b => {
                    const lbl = getBtnLabel(b).toLowerCase();
                    return lbl.includes(ot) && lbl.length <= ot.length + 12;
                });
                if (chosen) {
                    chosenLabel = getBtnLabel(chosen);
                    break;
                }
            }
        }
        if (!chosen) return '';
        if (!isChecked(chosen)) {
            chosen.scrollIntoView({block: 'center'});
            chosen.click();
        }
        return chosenLabel;
    """
    try:
        res = driver.execute_script(script, list(group_aria_labels), list(option_labels))
        return str(res or "")
    except Exception:
        return ""


def _click_exact_option(driver: Any, labels: tuple[str, ...]) -> str:
    """Click the first visible button/tab matching any exact or clean text label inside a menu/popover."""
    script = """
        const targets = arguments[0].map(s => s.toLowerCase().trim());
        const cleanLabel = (el) => {
            try {
                const clone = el.cloneNode(true);
                clone.querySelectorAll('mat-icon, .mat-icon, .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols, svg').forEach(n => n.remove());
                return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            } catch (e) {
                return (el.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            }
        };
        const isSummaryPill = (txt) => (
            (txt.includes('720p') || txt.includes('1080p')) &&
            (txt.includes('·') || txt.includes('giây') || /\\bx[1-4]\\b/.test(txt))
        );
        const els = Array.from(document.querySelectorAll('button, [role="tab"], [role="button"], [role="option"], [role="menuitem"]'))
            .filter(el => {
                if (el.closest('aside, nav')) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && !el.disabled;
            });
        for (const t of targets) {
            const exact = els.find(el => {
                const full = cleanLabel(el);
                if (isSummaryPill(full)) return false;
                const aria = (el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                if (full === t || aria === t) return true;
                const lines = (el.innerText || '').split(/\\r?\\n/).map(s => s.trim().toLowerCase()).filter(Boolean);
                return lines.some(line => line === t);
            });
            if (exact) {
                exact.click();
                return (cleanLabel(exact) || exact.innerText || t).trim();
            }
        }
        for (const t of targets) {
            const partial = els.find(el => {
                const raw = cleanLabel(el) || (el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                if (!raw || isSummaryPill(raw)) return false;
                return raw.includes(t) && raw.length <= t.length + 18;
            });
            if (partial) {
                partial.click();
                return (cleanLabel(partial) || partial.innerText || t).trim();
            }
        }
        return '';
    """
    try:
        res = driver.execute_script(script, list(labels))
        return str(res or "")
    except Exception:
        return ""


def _select_flow_model(driver: Any, desired_model: str) -> str:
    """Inspect/open the model selector inside Flow's settings popover and choose the best matching Veo model."""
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
        const root = Array.from(document.querySelectorAll('.settings-content')).find(isVis) || document;
        let modelBtn = root.querySelector('button[aria-label="Chọn nhóm mô hình"], button[aria-label*="mô hình" i], button[aria-label*="model" i]');
        if (!isVis(modelBtn)) {
            const triggers = Array.from(root.querySelectorAll('button.mat-mdc-menu-trigger, button[aria-haspopup="menu"], [role="combobox"], button, [role="button"]'))
                .filter(el => !el.closest('aside, nav') && isVis(el));
            modelBtn = triggers.find(el => {
                if (el.querySelector('.model-select-trigger-content')) return true;
                const txt = stripIcons(el).toLowerCase();
                return (txt.includes('veo ') || txt.includes('imagen') || txt.includes('nano')) && !txt.includes('giây') && !/\\bx[1-4]\\b/.test(txt);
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

    if not current_label:
        return ""

    if match_model_option_score(current_label, desired_model) >= 950:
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
        const root = Array.from(document.querySelectorAll('.settings-content')).find(isVis) || document;
        let modelBtn = root.querySelector('button[aria-label="Chọn nhóm mô hình"], button[aria-label*="mô hình" i], button[aria-label*="model" i]');
        if (!isVis(modelBtn)) {
            const triggers = Array.from(root.querySelectorAll('button.mat-mdc-menu-trigger, button[aria-haspopup="menu"], [role="combobox"], button, [role="button"]'))
                .filter(el => !el.closest('aside, nav') && isVis(el));
            modelBtn = triggers.find(el => {
                if (el.querySelector('.model-select-trigger-content')) return true;
                const txt = stripIcons(el).toLowerCase();
                return (txt.includes('veo ') || txt.includes('imagen') || txt.includes('nano')) && !txt.includes('giây') && !/\\bx[1-4]\\b/.test(txt);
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

    collect_opts_js = """
        const stripIcons = (el) => {
            try {
                const clone = el.cloneNode(true);
                clone.querySelectorAll('mat-icon, .mat-icon, .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols, svg').forEach(n => n.remove());
                return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
            } catch (e) {
                return (el.innerText || '').replace(/\\s+/g, ' ').trim();
            }
        };
        const opts = Array.from(document.querySelectorAll(
            '.cdk-overlay-container .mat-mdc-menu-panel button[role="menuitem"], .cdk-overlay-container [role="menuitem"], [role="option"], [role="listbox"] li, div[role="menu"] button'
        )).filter(el => {
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0 && !el.disabled;
        });
        return opts.map((el, idx) => ({
            idx: idx,
            text: stripIcons(el)
        }));
    """
    try:
        opts = driver.execute_script(collect_opts_js) or []
    except Exception:
        opts = []

    best_idx = -1
    best_score = 0
    best_text = ""
    for opt in opts:
        txt = str(opt.get("text") or "")
        if "veo" not in txt.lower():
            continue
        sc = match_model_option_score(txt, desired_model)
        if sc > best_score:
            best_score = sc
            best_idx = int(opt.get("idx", -1))
            best_text = txt

    if best_idx >= 0 and best_score >= 120:
        click_opt_js = """
            const targetIdx = arguments[0];
            const opts = Array.from(document.querySelectorAll(
                '.cdk-overlay-container .mat-mdc-menu-panel button[role="menuitem"], .cdk-overlay-container [role="menuitem"], [role="option"], [role="listbox"] li, div[role="menu"] button'
            )).filter(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && !el.disabled;
            });
            if (opts[targetIdx]) {
                opts[targetIdx].scrollIntoView({block: 'center'});
                opts[targetIdx].click();
                return true;
            }
            return false;
        """
        try:
            driver.execute_script(click_opt_js, best_idx)
            time.sleep(0.35)
            return best_text
        except Exception:
            pass

    # If nothing matched, close only the submenu without closing .settings-content
    try:
        driver.execute_script("""
            const btn = document.querySelector('button[aria-label="Chọn nhóm mô hình"][aria-expanded="true"], button.mat-mdc-menu-trigger[aria-expanded="true"]');
            if (btn) btn.click();
        """)
    except Exception:
        pass
    return current_label


def apply_flow_settings(
    driver: Any,
    settings: VeoFlowSettings,
    log_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Apply Video mode, Ingredients/Frames, Aspect Ratio, Veo Model, Duration, and x1..x4 count."""
    log_cb = log_cb or (lambda _m: None)
    applied: dict[str, Any] = {}

    if not _open_settings_popover(driver):
        log_cb("⚠ Không mở được menu cài đặt composer Flow, giữ nguyên thiết lập hiện tại.")
        return applied

    # 1. Chế độ: Video tab
    res = _click_settings_toggle(driver, ("chế độ", "mode"), ("video",))
    if res:
        applied["type"] = res
        time.sleep(0.45)

    # 2. Loại video: Thành phần (Ingredients) or Khung hình (Frames)
    mode_norm = str(settings.mode or "ingredients").lower()
    if mode_norm == "frames":
        res = _click_settings_toggle(driver, ("loại video", "video type"), ("khung hình", "frames", "frame"))
    else:
        res = _click_settings_toggle(driver, ("loại video", "video type"), ("thành phần", "ingredients", "elements"))
    if res:
        applied["mode"] = res
        time.sleep(0.3)

    # 3. Tỷ lệ khung hình: 16:9 / 9:16
    ratio = str(settings.aspect_ratio or "16:9").strip()
    if ratio in ("16:9", "9:16", "1:1"):
        res = _click_settings_toggle(driver, ("tỷ lệ khung hình", "aspect ratio"), (ratio,))
        if res:
            applied["aspect_ratio"] = res
            time.sleep(0.25)

    # 4. Model selection
    if settings.model:
        chosen_model = _select_flow_model(driver, settings.model)
        if chosen_model:
            applied["model"] = chosen_model
        if not _is_settings_popover_open(driver):
            _open_settings_popover(driver)

    # 5. Thời lượng video: "4 giây" / "6 giây" / "8 giây"
    dur_digits = re.search(r"(\d+)", str(settings.duration or "8"))
    sec = dur_digits.group(1) if dur_digits else "8"
    res = _click_settings_toggle(
        driver,
        ("thời lượng video", "video duration", "duration"),
        (f"{sec} giây", f"{sec}s", f"{sec} sec"),
    )
    if res:
        applied["duration"] = res
        time.sleep(0.25)

    # 6. Số lượng kết quả đầu ra: x1..x4
    cnt = max(1, min(4, int(settings.outputs_per_prompt or 1)))
    res = _click_settings_toggle(
        driver,
        ("số lượng kết quả đầu ra", "number of outputs", "outputs"),
        (f"x{cnt}",),
    )
    if res:
        applied["outputs_per_prompt"] = f"x{cnt}"
        time.sleep(0.25)

    # Close .settings-content cleanly before submitting prompts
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
        if _is_settings_popover_open(driver):
            driver.execute_script("""
                const isVis = (el) => {
                    if (!el || el.disabled) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const pill = Array.from(document.querySelectorAll('button, [role="button"]')).find(b => {
                    if (b.closest('aside, nav, header, .settings-content') || !isVis(b)) return false;
                    const t = (b.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                    return /(video|hình ảnh|image|veo|imagen|nano)/.test(t) && /(720p|1080p|giây|sec|\\bx[1-4]\\b|·)/.test(t);
                });
                if (pill) pill.click();
            """)
    except Exception:
        pass
    time.sleep(0.3)
    log_cb(f"⚙ Đã áp dụng cấu hình Flow: {applied}")
    return applied


def attach_flow_reference_image(
    driver: Any,
    image_path: Path,
    log_cb: Callable[[str], None] | None = None,
) -> bool:
    """Attach a reference image via file input if running in Frames/Image-to-Video mode."""
    log_cb = log_cb or (lambda _m: None)
    img = Path(image_path).resolve()
    if not img.is_file():
        return False
    try:
        from selenium.webdriver.common.by import By

        file_inputs = driver.find_elements(By.CSS_SELECTOR, "input[type='file']")
        if not file_inputs:
            # Click '+' add button next to composer to mount hidden file input
            driver.execute_script("""
                const btns = Array.from(document.querySelectorAll('button, [role="button"]')).filter(el => {
                    if (el.closest('aside, nav')) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                });
                const addBtn = btns.find(b => {
                    const t = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).trim().toLowerCase();
                    return t === '+' || t === 'add' || t.includes('upload') || t.includes('tải lên') || t.includes('frame');
                });
                if (addBtn) addBtn.click();
            """)
            time.sleep(0.5)
            file_inputs = driver.find_elements(By.CSS_SELECTOR, "input[type='file']")

        if file_inputs:
            file_inputs[-1].send_keys(str(img))
            time.sleep(1.5)
            log_cb(f"🖼 Đã đính kèm ảnh khung hình: {img.name}")
            return True
    except Exception as exc:
        log_cb(f"⚠ Không thể đính kèm ảnh {img.name}: {exc}")
    return False


def fill_flow_prompt(driver: Any, prompt_text: str) -> bool:
    """Fill prompt into Google Flow's composer input and trigger React/Slate input events."""
    clean_prompt = str(prompt_text or "").strip()
    if not clean_prompt:
        return False

    script = """
        const val = arguments[0];
        const isSidebar = el => !!el.closest('aside, nav');
        const cands = Array.from(document.querySelectorAll('textarea, [contenteditable="true"][role="textbox"], [contenteditable="true"]'))
            .filter(el => {
                if (isSidebar(el)) return false;
                const ph = ((el.getAttribute('placeholder') || '') + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
                if (ph.includes('search') || ph.includes('tìm kiếm')) return false;
                const r = el.getBoundingClientRect();
                return r.width > 60 && r.height > 18;
            });
        if (!cands.length) return false;
        const el = cands[cands.length - 1];
        el.scrollIntoView({block: 'center'});
        el.click();
        el.focus();

        let inserted = false;
        try {
            if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
                el.select();
            } else {
                document.execCommand('selectAll', false, null);
            }
            inserted = document.execCommand('insertText', false, val);
        } catch(e) {}

        const cur = (el.value || el.innerText || '').trim();
        if (!inserted || cur.length < Math.min(5, val.length)) {
            if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
                const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
                const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                if (setter) setter.call(el, val);
                else el.value = val;
                el.dispatchEvent(new Event('input', {bubbles: true, composed: true}));
                el.dispatchEvent(new Event('change', {bubbles: true, composed: true}));
            } else {
                el.innerText = val;
                el.dispatchEvent(new Event('input', {bubbles: true, composed: true}));
            }
        }
        return ((el.value || el.innerText || '').trim().length >= Math.min(5, val.length));
    """
    try:
        if driver.execute_script(script, clean_prompt):
            time.sleep(0.3)
            return True
    except Exception:
        pass

    try:
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys

        for sel in ("textarea", "[contenteditable='true'][role='textbox']", "[contenteditable='true']"):
            elems = driver.find_elements(By.CSS_SELECTOR, sel)
            for el in reversed(elems):
                if not el.is_displayed():
                    continue
                el.click()
                el.send_keys(Keys.CONTROL, "a")
                el.send_keys(Keys.BACKSPACE)
                el.send_keys(clean_prompt)
                time.sleep(0.3)
                return True
    except Exception:
        pass
    return False


def submit_flow_prompt(driver: Any) -> bool:
    """Click the Flow composer submit arrow/button or press Enter."""
    script = """
        const isSidebar = el => !!el.closest('aside, nav');
        const cands = Array.from(document.querySelectorAll('textarea, [contenteditable="true"][role="textbox"], [contenteditable="true"]'))
            .filter(el => !isSidebar(el) && el.getBoundingClientRect().width > 60);
        const ta = cands[cands.length - 1];
        if (!ta) return false;
        const bar = ta.closest('form, div[class*="composer" i], div[class*="prompt" i], div.relative, div') || ta.parentElement;
        if (bar) {
            const btns = Array.from(bar.querySelectorAll('button, [role="button"]')).filter(b => {
                if (b === ta || isSidebar(b) || b.disabled || b.getAttribute('aria-disabled') === 'true') return false;
                const r = b.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) return false;
                const label = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '')).toLowerCase();
                if (/stop|dừng|cancel|hủy|delete|xóa|mute|sound|âm thanh|mic|voice|attach|upload|settings|tune|cài đặt/.test(label)) return false;
                return true;
            });
            const preferred = btns.find(b => {
                const label = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).toLowerCase();
                return /generate|create|send|submit|tạo|gửi|arrow_forward/.test(label) || (b.getAttribute('type') === 'submit');
            }) || btns[btns.length - 1];
            if (preferred) {
                preferred.scrollIntoView({block: 'center'});
                preferred.click();
                return true;
            }
        }
        return false;
    """
    try:
        if driver.execute_script(script):
            return True
    except Exception:
        pass

    try:
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys

        for el in reversed(driver.find_elements(By.CSS_SELECTOR, "textarea, [contenteditable='true']")):
            if el.is_displayed():
                el.send_keys(Keys.RETURN)
                return True
    except Exception:
        pass
    return False


def snapshot_flow_videos(driver: Any) -> list[dict[str, Any]]:
    """Capture current video elements/cards in Flow workspace with stable keys."""
    script = """
        const videos = Array.from(document.querySelectorAll('video'));
        const out = [];
        videos.forEach((v, idx) => {
            const r = v.getBoundingClientRect();
            const src = (v.currentSrc || v.src || (v.querySelector('source') ? v.querySelector('source').src : '') || '').trim();
            const poster = (v.getAttribute('poster') || '').trim();
            const card = v.closest('[data-testid], [data-index], article, li, div');
            const cardId = (card && (card.getAttribute('data-id') || card.getAttribute('id') || card.getAttribute('data-index'))) || '';
            const key = src || cardId || ('video_' + idx + '_' + poster);
            out.push({
                index: idx,
                key: key,
                src: src,
                poster: poster,
                ready_state: Number(v.readyState || 0),
                width: Number(v.videoWidth || r.width || 0),
                height: Number(v.videoHeight || r.height || 0)
            });
        });
        return out;
    """
    try:
        res = driver.execute_script(script)
        return list(res) if isinstance(res, list) else []
    except Exception:
        return []


def is_flow_generating(driver: Any) -> tuple[bool, str]:
    """Detect whether Google Flow currently has an active generation job in progress."""
    script = """
        const body = (document.body && document.body.innerText) ? document.body.innerText : '';
        const lower = body.toLowerCase();
        const cues = [
            'generating',
            'in queue',
            'queued',
            'rendering',
            'creating video',
            'đang tạo',
            'trong hàng đợi',
            'đang xử lý',
            'đang kết xuất'
        ];
        for (const c of cues) {
            if (lower.includes(c)) return [true, c];
        }
        const pct = body.match(/\\b\\d{1,3}%\\b/);
        if (pct) return [true, pct[0]];
        const spinners = document.querySelectorAll('[role="progressbar"], .animate-spin, svg.animate-spin');
        for (const s of spinners) {
            const r = s.getBoundingClientRect();
            if (r.width > 0 && r.height > 0) return [true, 'spinner'];
        }
        return [false, ''];
    """
    try:
        res = driver.execute_script(script)
        if isinstance(res, (list, tuple)) and len(res) == 2:
            return bool(res[0]), str(res[1] or "")
    except Exception:
        pass
    return False, ""


def check_flow_page_errors(driver: Any) -> tuple[str, str]:
    """Check visible alerts/toasts/dialogs on Google Flow for quota, session, or policy errors.

    Returns `(error_type, message)` where `error_type` is `""`, `"quota"`, `"session"`, or `"policy"`.
    """
    cur_url = str(getattr(driver, "current_url", "") or "")
    script = """
        const selectors = [
            '[role="alert"]',
            '[data-sonner-toast]',
            '[data-testid*="error" i]',
            '[data-testid*="toast" i]',
            '.toast',
            '.text-destructive',
            '[role="dialog"]'
        ];
        const msgs = [];
        for (const el of document.querySelectorAll(selectors.join(','))) {
            const r = el.getBoundingClientRect();
            if (r.width <= 0 && r.height <= 0 && el.getAttribute('role') !== 'alert') continue;
            const txt = (el.innerText || '').trim();
            if (txt) msgs.push(txt);
        }
        const bodyTop = (document.body && document.body.innerText) ? document.body.innerText.slice(0, 2500) : '';
        return { alerts: msgs, body: bodyTop };
    """
    alerts_text = ""
    body_text = ""
    try:
        res = driver.execute_script(script)
        if isinstance(res, dict):
            alerts_text = "\n".join(str(x) for x in (res.get("alerts") or []))
            body_text = str(res.get("body") or "")
    except Exception:
        pass

    combined = f"{alerts_text}\n{body_text}".strip()
    if is_veo_session_expired(cur_url, body_text):
        return "session", "Phiên Google Flow đã hết hạn hoặc bị đăng xuất."
    if is_veo_quota_exhausted(combined):
        snippet = (alerts_text or combined).strip().splitlines()[0][:140]
        return "quota", f"Tài khoản hết tín dụng / chạm giới hạn Veo: {snippet}"
    if alerts_text and is_veo_policy_error(alerts_text):
        return "policy", f"Prompt bị Google Flow từ chối / lỗi tạo: {alerts_text.strip()[:140]}"
    return "", ""


def wait_for_flow_videos_ready(
    driver: Any,
    baseline_keys: set[str],
    expected_count: int = 1,
    *,
    timeout: float = 900.0,
    poll_interval: float = 3.0,
    cancel_check: Callable[[], bool] | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Wait until `expected_count` new Flow videos finish rendering; never return baseline videos."""
    cancel_check = cancel_check or (lambda: False)
    log_cb = log_cb or (lambda _m: None)
    needed = max(1, int(expected_count or 1))
    start_time = time.monotonic()
    last_log_time = start_time
    saw_generating = False

    while time.monotonic() - start_time < timeout:
        if cancel_check():
            return []

        err_kind, err_msg = check_flow_page_errors(driver)
        if err_kind == "quota":
            raise VeoQuotaExceededError(err_msg)
        if err_kind == "session":
            raise VeoSessionExpiredError(err_msg)
        if err_kind == "policy":
            raise VeoPromptRejectedError(err_msg)

        all_videos = snapshot_flow_videos(driver)
        new_ready = [
            v for v in all_videos
            if v.get("key") and v["key"] not in baseline_keys and str(v.get("src") or "").strip()
        ]

        generating, gen_hint = is_flow_generating(driver)
        if generating:
            saw_generating = True

        if len(new_ready) >= needed and not generating:
            log_cb(f"✔ Flow đã tạo xong {len(new_ready)} video mới sau {int(time.monotonic() - start_time)}s!")
            return new_ready[:needed]

        # Even if other videos on account are generating, if we already have all expected playable new srcs
        # and waited past initial spin-up, return them when all are readyState >= 1
        if len(new_ready) >= needed and all(int(v.get("ready_state") or 0) >= 1 for v in new_ready[:needed]):
            log_cb(f"✔ Đã đủ {len(new_ready)} video mới sẵn sàng tải!")
            return new_ready[:needed]

        now = time.monotonic()
        if now - last_log_time >= 12.0:
            elapsed = int(now - start_time)
            state_note = f"({gen_hint})" if saw_generating and gen_hint else "(đang chờ hàng đợi Veo 3)"
            log_cb(f"⏳ Đang đợi Flow tạo video {state_note}... {elapsed}s (mới xong: {len(new_ready)}/{needed})")
            last_log_time = now

        time.sleep(poll_interval)

    all_videos = snapshot_flow_videos(driver)
    partial_ready = [
        v for v in all_videos
        if v.get("key") and v["key"] not in baseline_keys and str(v.get("src") or "").strip()
    ]
    if partial_ready:
        log_cb(f"⚠ Hết thời gian chờ đủ {needed} video, tải {len(partial_ready)} video đã xong.")
        return partial_ready[:needed]
    raise TimeoutError(f"Quá thời gian chờ ({int(timeout)}s) nhưng Google Flow chưa xuất video mới.")


def _find_downloaded_video_file(download_dir: Path, before_files: set[Path]) -> Path | None:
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
        if f.suffix.lower() in (".mp4", ".webm", ".mov", ".mkv"):
            try:
                size1 = f.stat().st_size
                if size1 <= 10240:
                    continue
                time.sleep(0.8)
                size2 = f.stat().st_size
                if size1 == size2:
                    return f
            except OSError:
                continue
    return None


def _download_via_requests(src_url: str, driver: Any, dest_file: Path) -> Path | None:
    if not src_url or not src_url.lower().startswith("http"):
        return None
    sess = requests.Session()
    try:
        for c in (driver.get_cookies() or []):
            if c.get("name"):
                sess.cookies.set(c["name"], c.get("value", ""), domain=c.get("domain"))
    except Exception:
        pass
    try:
        with sess.get(src_url, stream=True, timeout=90) as resp:
            resp.raise_for_status()
            with open(dest_file, "wb") as out:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        out.write(chunk)
        if dest_file.is_file() and dest_file.stat().st_size > 10240:
            return dest_file
    except Exception:
        pass
    return None


def download_flow_video_1080p(
    driver: Any,
    video_item: dict[str, Any],
    download_dir: Path,
    *,
    target_resolution: str = "1080p",
    timeout: float = 240.0,
    cancel_check: Callable[[], bool] | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> Path:
    """Trigger Google Flow UI download (preferring 1080p upscale option) and wait for file completion."""
    cancel_check = cancel_check or (lambda: False)
    log_cb = log_cb or (lambda _m: None)
    dl_dir = Path(download_dir).resolve()
    dl_dir.mkdir(parents=True, exist_ok=True)

    for old in dl_dir.iterdir():
        if old.is_file():
            try:
                old.unlink()
            except OSError:
                pass

    before_files = set(dl_dir.iterdir())
    target_src = str(video_item.get("src") or "")
    target_idx = int(video_item.get("index") or 0)
    want_1080 = "1080" in str(target_resolution or "1080p")

    # 1. Hover card and click Download button belonging to this video card
    click_card_dl_js = """
        const targetSrc = arguments[0];
        const targetIdx = arguments[1];
        const videos = Array.from(document.querySelectorAll('video'));
        let targetVideo = videos.find(v => (v.currentSrc || v.src || '').trim() === targetSrc && targetSrc);
        if (!targetVideo && videos[targetIdx]) targetVideo = videos[targetIdx];
        if (!targetVideo && videos.length) targetVideo = videos[videos.length - 1];
        if (!targetVideo) return 'no_video';

        targetVideo.scrollIntoView({block: 'center'});
        targetVideo.dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));
        targetVideo.dispatchEvent(new MouseEvent('mouseenter', {bubbles: true}));

        let card = targetVideo.parentElement;
        for (let i = 0; i < 6 && card; i++) {
            card.dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));
            const btns = Array.from(card.querySelectorAll('button, a, [role="button"]')).filter(b => {
                const label = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '')).toLowerCase();
                return label.includes('download') || label.includes('tải xuống') || label.includes('more_vert');
            });
            const dl = btns.find(b => {
                const label = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '')).toLowerCase();
                return label.includes('download') || label.includes('tải xuống');
            });
            if (dl) {
                dl.click();
                return 'clicked_download';
            }
            const more = btns.find(b => ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).toLowerCase().includes('more_vert'));
            if (more) {
                more.click();
                return 'clicked_more';
            }
            card = card.parentElement;
        }
        return 'no_btn';
    """
    try:
        step1_res = str(driver.execute_script(click_card_dl_js, target_src, target_idx) or "")
    except Exception:
        step1_res = ""

    opened_modal = False
    if step1_res == "no_btn":
        open_modal_js = """
            const targetSrc = arguments[0];
            const targetIdx = arguments[1];
            const videos = Array.from(document.querySelectorAll('video'));
            let targetVideo = videos.find(v => (v.currentSrc || v.src || '').trim() === targetSrc && targetSrc);
            if (!targetVideo && videos[targetIdx]) targetVideo = videos[targetIdx];
            if (!targetVideo && videos.length) targetVideo = videos[videos.length - 1];
            if (!targetVideo) return false;
            targetVideo.scrollIntoView({block: 'center'});
            targetVideo.click();
            return true;
        """
        try:
            if driver.execute_script(open_modal_js, target_src, target_idx):
                opened_modal = True
                time.sleep(0.6)
                modal_btn_js = """
                    const btns = Array.from(document.querySelectorAll('button, a, [role="button"]')).filter(b => {
                        if (b.closest('aside, nav')) return false;
                        const r = b.getBoundingClientRect();
                        return r.width > 0 && r.height > 0 && !b.disabled;
                    });
                    const dl = btns.find(b => {
                        const label = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '')).toLowerCase();
                        return label.includes('download') || label.includes('tải xuống');
                    });
                    if (dl) { dl.click(); return 'clicked_download'; }
                    const more = btns.find(b => ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).toLowerCase().includes('more_vert'));
                    if (more) { more.click(); return 'clicked_more'; }
                    return 'no_btn';
                """
                step1_res = str(driver.execute_script(modal_btn_js) or "")
        except Exception:
            pass

    time.sleep(0.5)

    try:
        # If we opened a "..." menu, click Download / Tải xuống item next
        if step1_res == "clicked_more":
            _click_exact_option(driver, ("tải xuống", "download"))
            time.sleep(0.5)

        # 2. If a resolution menu opened (720p / 1080p / Upscaled (1080p)), choose 1080p!
        res_labels = (
            ("đã nâng cấp (1080p)", "upscaled (1080p)", "1080p", "nâng cấp lên 1080p", "upscale to 1080p", "720p", "original", "kích thước gốc")
            if want_1080
            else ("720p", "original", "kích thước gốc", "1080p")
        )
        picked_res = _click_exact_option(driver, res_labels)
        if picked_res:
            log_cb(f"📥 Đã chọn chất lượng tải về trên Flow: {picked_res}")

        # 3. Wait for downloaded file (and click any post-upscale toast "Tải xuống" button if Flow upscales first)
        deadline = time.monotonic() + timeout
        last_toast_check = 0.0
        while time.monotonic() < deadline:
            if cancel_check():
                raise RuntimeError("Người dùng đã dừng tác vụ khi đang tải video.")

            found = _find_downloaded_video_file(dl_dir, before_files)
            if found is not None:
                size_mb = round(found.stat().st_size / (1024 * 1024), 2)
                log_cb(f"✔ Đã tải video từ Flow: {found.name} ({size_mb} MB)")
                return found

            now = time.monotonic()
            if now - last_toast_check >= 3.0:
                last_toast_check = now
                # If Flow finished upscaling 1080p and popped a toast notification with Download / Tải xuống
                toast_click_js = """
                    const toasts = document.querySelectorAll('[data-sonner-toast], [role="status"], [role="alert"], .toast');
                    for (const t of toasts) {
                        const txt = (t.innerText || '').toLowerCase();
                        if (txt.includes('1080') || txt.includes('upscal') || txt.includes('nâng cấp') || txt.includes('ready') || txt.includes('sẵn sàng')) {
                            const btn = Array.from(t.querySelectorAll('button, a')).find(b => {
                                const l = (b.innerText || '').toLowerCase();
                                return l.includes('download') || l.includes('tải');
                            });
                            if (btn) { btn.click(); return true; }
                        }
                    }
                    return false;
                """
                try:
                    if driver.execute_script(toast_click_js):
                        log_cb("📥 Phát hiện nút tải bản 1080p hoàn tất trên toast, đang tải về...")
                except Exception:
                    pass

            time.sleep(1.0)

        # 4. Fallback: direct HTTP download of video stream src if browser UI download failed
        if target_src.lower().startswith("http"):
            log_cb("⚠ Thử tải trực tiếp qua stream URL dự phòng của Google Flow...")
            fallback_path = dl_dir / f"flow_fallback_{int(time.time())}.mp4"
            dl_fb = _download_via_requests(target_src, driver, fallback_path)
            if dl_fb is not None:
                return dl_fb

        raise TimeoutError("Hết thời gian chờ tải video 1080p từ Google Flow.")
    finally:
        if opened_modal:
            try:
                from selenium.webdriver.common.keys import Keys
                driver.switch_to.active_element.send_keys(Keys.ESCAPE)
            except Exception:
                try:
                    driver.execute_script("""
                        const closeBtn = Array.from(document.querySelectorAll('button, [role="button"]')).find(b => {
                            const l = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).toLowerCase();
                            return l === 'close' || l === 'đóng' || l.includes('close');
                        });
                        if (closeBtn) closeBtn.click();
                    """)
                except Exception:
                    pass
            time.sleep(0.3)


def ensure_video_1080p(
    input_video: Path | str,
    output_video: Path | str,
    *,
    aspect_ratio: str = "16:9",
    ensure_1080p_ffmpeg: bool = True,
    ffmpeg_path: str = "ffmpeg",
    ffprobe_path: str = "ffprobe",
    log_cb: Callable[[str], None] | None = None,
) -> tuple[Path, int, int, bool]:
    """Verify video resolution; copy cleanly if already 1080p+, or upscale to Full HD via FFmpeg."""
    log_cb = log_cb or (lambda _m: None)
    src = Path(input_video).resolve()
    dst = Path(output_video).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not src.is_file():
        raise FileNotFoundError(f"Không tìm thấy video đầu vào: {src}")

    info = probe_media(str(src), ffprobe_path)
    width = int(getattr(info, "width", 0) or 0)
    height = int(getattr(info, "height", 0) or 0)

    is_already_1080 = (max(width, height) >= 1920) or (min(width, height) >= 1080)
    if is_already_1080 or not ensure_1080p_ffmpeg:
        if src != dst:
            shutil.copy2(src, dst)
        return dst, width, height, False

    is_vertical = (aspect_ratio == "9:16") or (height > width and width > 0)
    target_w, target_h = (1080, 1920) if is_vertical else (1920, 1080)
    log_cb(f"🔧 Video web đang là {width}x{height}, đang nâng cấp chuẩn {target_w}x{target_h} bằng FFmpeg...")

    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-y",
        "-i", str(src),
        "-vf", f"scale={target_w}:{target_h}:flags=lanczos",
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "17",
        "-pix_fmt", "yuv420p",
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(dst),
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **hidden_process_kwargs(),
    )
    if res.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
        raise RuntimeError(f"FFmpeg nâng cấp 1080p thất bại: {res.stderr}")

    out_info = probe_media(str(dst), ffprobe_path)
    out_w = int(getattr(out_info, "width", target_w) or target_w)
    out_h = int(getattr(out_info, "height", target_h) or target_h)
    log_cb(f"✔ Đã chuẩn hóa Full HD {out_w}x{out_h}: {dst.name}")
    return dst, out_w, out_h, True


class VeoFlowBatchRunnerThread(QThread):
    """Multi-account parallel batch runner for Google Flow (Veo 3)."""

    progress_signal = Signal(int, str)
    stats_signal = Signal(int, int, int, int)  # total, completed, failed, remaining
    log_signal = Signal(str)
    worker_status_signal = Signal(int, str)
    account_completed_signal = Signal(str, int)  # account_id, video_count
    account_email_found_signal = Signal(str, str)  # account_id, detected_email
    account_status_signal = Signal(str, str, str)  # account_id, status_key, status_msg
    batch_finished_signal = Signal(bool, str)

    def __init__(
        self,
        accounts: list[VeoFlowAccount],
        prompt_items: list[tuple[int, str, Path | None]],
        output_dir: Path,
        settings: VeoFlowSettings,
        *,
        concurrency: int = 1,
        headless: bool = False,
        total_prompts: int | None = None,
        initial_completed: int = 0,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.accounts = [acc for acc in accounts if acc.enabled]
        self.prompt_items = list(prompt_items)
        self.output_dir = Path(output_dir).resolve()
        self.settings = settings
        self.concurrency = max(1, min(20, int(concurrency or 1)))
        self.headless = bool(headless)
        self.total_prompts = int(total_prompts) if total_prompts is not None else len(self.prompt_items)
        self.initial_completed = max(0, int(initial_completed or 0))
        self._stopped = False
        self._paused = False

    def stop(self) -> None:
        self._stopped = True

    def toggle_pause(self) -> bool:
        self._paused = not self._paused
        return self._paused

    def run(self) -> None:
        if not self.accounts:
            self.batch_finished_signal.emit(False, "Không có tài khoản Veo 3 nào được tick để chạy.")
            return
        if not self.prompt_items:
            self.batch_finished_signal.emit(False, "Không có prompt nào để xử lý.")
            return

        self.output_dir.mkdir(parents=True, exist_ok=True)

        def _natural_key(s: str) -> list[int | str]:
            return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]

        sorted_accounts = sorted(self.accounts, key=lambda a: _natural_key(a.name or a.account_id))
        account_pool = list(sorted_accounts)
        account_lock = threading.Lock()

        # Queue entries: (prompt_id, prompt_text, optional_image, retry_count)
        work_queue: list[tuple[int, str, Path | None, int]] = [
            (pid, ptxt, img, 0) for pid, ptxt, img in self.prompt_items
        ]
        queue_lock = threading.Lock()
        stats_lock = threading.Lock()

        total_items = max(self.total_prompts, len(self.prompt_items) + self.initial_completed)
        completed_count = self.initial_completed
        failed_count = 0

        self.stats_signal.emit(
            total_items,
            completed_count,
            failed_count,
            max(0, total_items - (completed_count + failed_count)),
        )

        effective_concurrency = max(1, min(self.concurrency, len(sorted_accounts)))
        self.log_signal.emit(
            f"🚀 Bắt đầu Farm Veo 3 Flow: {len(self.prompt_items)} prompt "
            f"| Model: {self.settings.model} | Tỉ lệ: {self.settings.aspect_ratio} "
            f"| {self.settings.duration} | x{self.settings.outputs_per_prompt} | {self.settings.target_resolution} "
            f"| {len(sorted_accounts)} tài khoản ({effective_concurrency} luồng song song)."
        )

        def worker_task(worker_id: int) -> None:
            nonlocal completed_count, failed_count
            if worker_id > 1:
                time.sleep(round((worker_id - 1) * 2.5, 1))

            while not self._stopped:
                acc: VeoFlowAccount | None = None
                with account_lock:
                    if account_pool:
                        acc = account_pool.pop(0)
                if acc is None:
                    self.worker_status_signal.emit(worker_id, "Sẵn sàng (Hết tài khoản)")
                    break

                with queue_lock:
                    if not work_queue:
                        self.worker_status_signal.emit(worker_id, "Sẵn sàng (Hết việc)")
                        break

                tag = f"Luồng {worker_id}: {acc.combo_label}"
                self.worker_status_signal.emit(worker_id, f"Mở Chrome [{acc.name}]...")
                self.account_status_signal.emit(acc.account_id, "running", "▶ Đang chạy tạo video")
                self.log_signal.emit(f"⚙ [{tag}]: Đang khởi tạo Google Flow...")

                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                temp_dl_dir = Path(tempfile.mkdtemp(prefix=f"veo_w{worker_id}_", dir=CACHE_DIR))
                use_saved_profile = account_uses_saved_profile(acc)
                if use_saved_profile:
                    worker_profile = Path(acc.profile_dir).resolve()
                    clean_chrome_profile_locks(worker_profile)
                else:
                    worker_profile = temp_dl_dir / "cookie_profile"
                    worker_profile.mkdir(parents=True, exist_ok=True)

                driver = None
                account_done_videos = 0
                account_ended_cleanly = True
                try:
                    if use_saved_profile and not profile_has_saved_session(worker_profile):
                        if acc.cookies:
                            use_saved_profile = False
                            worker_profile = temp_dl_dir / "cookie_profile"
                            worker_profile.mkdir(parents=True, exist_ok=True)
                        else:
                            raise VeoSessionExpiredError("Tài khoản chưa có cookie hoặc phiên Chrome đăng nhập Google.")
                    elif not use_saved_profile and not acc.cookies:
                        raise VeoSessionExpiredError("Tài khoản chưa có cookie hoặc phiên Chrome đăng nhập Google.")

                    driver = create_veo_flow_chrome_driver(
                        worker_profile,
                        download_dir=temp_dl_dir,
                        headless=self.headless,
                    )
                    driver.set_page_load_timeout(45)

                    start_url = self.settings.start_url or VEO_FLOW_START_URL
                    if use_saved_profile:
                        self.worker_status_signal.emit(worker_id, f"Mở Chrome Profile [{acc.name}]...")
                        self.log_signal.emit(f"⚙ [{tag}]: Đang mở Chrome Profile đã đăng nhập của {acc.name}...")
                        driver.get(start_url)
                    else:
                        self.worker_status_signal.emit(worker_id, "Nạp cookie...")
                        inject_veo_flow_cookies(driver, acc.cookies, target_url=start_url)

                    is_ok, detected_email, status_msg = wait_for_veo_flow_login(
                        driver,
                        timeout=18.0,
                        cancel_check=lambda: self._stopped,
                    )
                    if (
                        not is_ok
                        and not self._stopped
                        and not use_saved_profile
                        and acc.cookies
                        and _cookies_target_flow_google_com_only(acc.cookies)
                        and "labs.google" in start_url.lower()
                    ):
                        driver.get("https://flow.google.com/")
                        is_ok, found_email2, status_msg = wait_for_veo_flow_login(
                            driver,
                            timeout=12.0,
                            cancel_check=lambda: self._stopped,
                        )
                        if found_email2:
                            detected_email = found_email2

                    if detected_email and not acc.email:
                        acc.email = detected_email
                        self.account_email_found_signal.emit(acc.account_id, detected_email)
                    if not is_ok:
                        raise VeoSessionExpiredError(status_msg or "Chưa đăng nhập Google Flow.")

                    self.log_signal.emit(f"✔ [{tag}]: Đăng nhập thành công ({acc.email or 'Google Account'}).")
                    if not ensure_flow_project_workspace(
                        driver,
                        start_url=start_url,
                        create_new_project=True,
                        log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                    ):
                        raise RuntimeError("Không mở được Dự án mới trên Google Flow.")
                    applied_cfg = apply_flow_settings(
                        driver,
                        self.settings,
                        log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                    )
                    if not applied_cfg:
                        self.log_signal.emit(f"⚠ [{tag}]: Chưa xác nhận được bảng cài đặt Flow, thử lại 1 lần...")
                        time.sleep(1.5)
                        apply_flow_settings(
                            driver,
                            self.settings,
                            log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                        )

                    while not self._stopped:
                        while self._paused and not self._stopped:
                            self.worker_status_signal.emit(worker_id, "Đang tạm dừng")
                            time.sleep(1.0)
                        if self._stopped:
                            break

                        item = None
                        with queue_lock:
                            if work_queue:
                                item = work_queue.pop(0)
                        if item is None:
                            break

                        prompt_id, prompt_text, image_path, retries = item
                        final_prompt = compose_veo_prompt(prompt_text, self.settings.style_suffix)
                        self.worker_status_signal.emit(worker_id, f"Đang tạo Prompt #{prompt_id:04d}...")
                        self.log_signal.emit(f"📝 [{tag}] [Prompt #{prompt_id:04d}]: {final_prompt[:90]}")

                        try:
                            was_on_dashboard = _has_new_project_button(driver)
                            if not ensure_flow_project_workspace(
                                driver,
                                start_url=start_url,
                                create_new_project=False,
                                log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                            ):
                                raise RuntimeError("Không tìm thấy khung nhập prompt trên Google Flow.")
                            if was_on_dashboard:
                                apply_flow_settings(
                                    driver,
                                    self.settings,
                                    log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                                )

                            baseline_videos = snapshot_flow_videos(driver)
                            baseline_keys = {str(v.get("key") or "") for v in baseline_videos if v.get("key")}

                            if image_path is not None and self.settings.mode == "frames":
                                attach_flow_reference_image(
                                    driver,
                                    image_path,
                                    log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                                )

                            if not fill_flow_prompt(driver, final_prompt):
                                raise RuntimeError("Không thể điền prompt vào ô nhập Google Flow.")
                            time.sleep(0.5)

                            if not submit_flow_prompt(driver):
                                raise RuntimeError("Không bấm được nút Tạo/Gửi prompt trên Google Flow.")

                            expected = max(1, min(4, int(self.settings.outputs_per_prompt or 1)))
                            self.log_signal.emit(
                                f"🚀 [{tag}] [Prompt #{prompt_id:04d}]: Đã gửi prompt ({self.settings.model}), "
                                f"đang chờ {expected} video..."
                            )

                            new_videos = wait_for_flow_videos_ready(
                                driver,
                                baseline_keys=baseline_keys,
                                expected_count=expected,
                                timeout=float(self.settings.generation_timeout or 900.0),
                                cancel_check=lambda: self._stopped,
                                log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                            )
                            if self._stopped:
                                with queue_lock:
                                    work_queue.insert(0, (prompt_id, prompt_text, image_path, retries))
                                break

                            saved_paths: list[Path] = []
                            for v_idx, v_item in enumerate(new_videos, start=1):
                                if self._stopped:
                                    break
                                self.worker_status_signal.emit(
                                    worker_id,
                                    f"Tải 1080p Prompt #{prompt_id:04d} ({v_idx}/{len(new_videos)})...",
                                )
                                raw_dl = download_flow_video_1080p(
                                    driver,
                                    v_item,
                                    temp_dl_dir,
                                    target_resolution=self.settings.target_resolution,
                                    timeout=float(self.settings.download_timeout or 240.0),
                                    cancel_check=lambda: self._stopped,
                                    log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                                )
                                dest_path = build_veo_output_path(
                                    self.output_dir,
                                    prompt_id,
                                    prompt_text,
                                    variant_index=v_idx,
                                    total_variants=len(new_videos),
                                )
                                final_path, out_w, out_h, upscaled = ensure_video_1080p(
                                    raw_dl,
                                    dest_path,
                                    aspect_ratio=self.settings.aspect_ratio,
                                    ensure_1080p_ffmpeg=self.settings.ensure_1080p_ffmpeg,
                                    ffmpeg_path=self.settings.ffmpeg_path,
                                    ffprobe_path=self.settings.ffprobe_path,
                                    log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                                )
                                saved_paths.append(final_path)
                                res_tag = f"{out_w}x{out_h}" + (" (FFmpeg 1080p)" if upscaled else "")
                                self.log_signal.emit(
                                    f"🎉 [{tag}] [Prompt #{prompt_id:04d}]: Lưu -> {final_path.name} [{res_tag}]"
                                )
                                try:
                                    raw_dl.unlink(missing_ok=True)
                                except OSError:
                                    pass

                            if saved_paths:
                                account_done_videos += len(saved_paths)
                                self.account_completed_signal.emit(acc.account_id, len(saved_paths))
                                with stats_lock:
                                    completed_count += 1
                                    rem = max(0, total_items - (completed_count + failed_count))
                                    self.stats_signal.emit(total_items, completed_count, failed_count, rem)
                                    pct = int((min(completed_count + failed_count, total_items) / max(1, total_items)) * 100)
                                    self.progress_signal.emit(pct, f"Đã xong {completed_count}/{total_items} prompt")
                            else:
                                raise RuntimeError("Không lưu được file video đầu ra nào.")

                        except (VeoQuotaExceededError, VeoSessionExpiredError) as acc_err:
                            # Re-queue current prompt for another enabled account!
                            with queue_lock:
                                if retries < 2:
                                    work_queue.insert(0, (prompt_id, prompt_text, image_path, retries + 1))
                                else:
                                    with stats_lock:
                                        failed_count += 1
                                        rem = max(0, total_items - (completed_count + failed_count))
                                        self.stats_signal.emit(total_items, completed_count, failed_count, rem)
                            if isinstance(acc_err, VeoQuotaExceededError):
                                self.account_status_signal.emit(acc.account_id, "quota", f"⛔ {acc_err}")
                            else:
                                self.account_status_signal.emit(acc.account_id, "expired", f"🔴 {acc_err}")
                            self.log_signal.emit(f"🔄 [{tag}]: {acc_err} -> Chuyển Prompt #{prompt_id:04d} sang tài khoản khác!")
                            account_ended_cleanly = False
                            break

                        except Exception as prompt_err:
                            with stats_lock:
                                failed_count += 1
                                rem = max(0, total_items - (completed_count + failed_count))
                                self.stats_signal.emit(total_items, completed_count, failed_count, rem)
                            self.log_signal.emit(f"❌ [{tag}] [Prompt #{prompt_id:04d}] Lỗi: {prompt_err}")
                            time.sleep(2.0)

                    if account_ended_cleanly and not self._stopped:
                        self.account_status_signal.emit(
                            acc.account_id,
                            "done" if account_done_videos > 0 else "active",
                            "✔ Đã hoàn tất" if account_done_videos > 0 else "🟢 Đang hoạt động",
                        )

                except VeoSessionExpiredError as sess_err:
                    self.account_status_signal.emit(acc.account_id, "need_login", f"🟡 {sess_err}")
                    self.log_signal.emit(f"⚠ [{tag}]: {sess_err}")
                except Exception as exc:
                    self.account_status_signal.emit(acc.account_id, "error", f"Lỗi: {str(exc)[:80]}")
                    self.log_signal.emit(f"❌ [{tag}] Lỗi phiên Chrome: {exc}")
                finally:
                    if driver is not None:
                        try:
                            driver.quit()
                        except Exception:
                            pass
                    shutil.rmtree(temp_dl_dir, ignore_errors=True)

        threads = [
            threading.Thread(target=worker_task, args=(i + 1,), daemon=True)
            for i in range(effective_concurrency)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        if self._stopped:
            summary = f"Đã dừng Farm Veo 3. Hoàn thành: {completed_count}/{total_items}, Lỗi: {failed_count}."
            self.log_signal.emit(f"🛑 {summary}")
            self.batch_finished_signal.emit(False, summary)
        else:
            summary = f"Hoàn tất Farm Veo 3: {completed_count}/{total_items} prompt thành công, {failed_count} lỗi."
            self.progress_signal.emit(100, summary)
            self.log_signal.emit(f"🏁 {summary}")
            self.batch_finished_signal.emit(failed_count == 0, summary)
