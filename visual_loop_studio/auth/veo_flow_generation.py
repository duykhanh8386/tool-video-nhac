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
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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


class VeoUnusualActivityError(RuntimeError):
    """Raised when Google Flow flags unusual activity or transient generation failure requiring F5 recovery."""


VEO_LOW_PRIORITY_FALLBACK_MODEL = "Veo 3.1 - Lite [Lower Priority]"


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
    pipeline_size: int = 5
    max_unusual_retries: int = 5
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


def is_lower_priority_veo_model(model_name: str) -> bool:
    """Return True if `model_name` selects a 0-credit Google Flow Lower Priority tier."""
    low = str(model_name or "").strip().lower()
    if not low:
        return False
    if "lower priority" in low or "ưu tiên thấp" in low:
        return True
    return "lite" in low and bool(re.search(r"\blow\b", low))


_VEO_HARD_QUOTA_MARKERS: tuple[str, ...] = (
    "hết lượt tạo",
    "daily limit reached",
    "reached your daily limit",
    "quota exceeded",
    "too many requests",
    "rate limit exceeded",
)

_VEO_CREDIT_EXHAUSTION_MARKERS: tuple[str, ...] = (
    "không đủ tín dụng",
    "hết tín dụng",
    "not enough credits",
    "out of credits",
    "insufficient credits",
    "no credits left",
    "0 credits remaining",
    "còn 0 tín dụng",
    "credit limit",
    "upgrade to continue",
    "nâng cấp gói",
)


def _clean_zero_credit_cost_notices(text: str) -> str:
    """Normalize text and strip Flow's benign 0-credit generation cost notices."""
    cleaned = str(text or "").lower()
    # Explicitly ignore Flow's standard info label: "Quá trình tạo sẽ tốn 0 tín dụng" / "will cost 0 credits"
    cleaned = re.sub(r"(?:sẽ\s*tốn|tốn|cost|costs|uses?)\s*0\s*(?:tín dụng|credits?)", " ", cleaned)
    cleaned = re.sub(r"\bfree\s*\(0\s*(?:tín dụng|credits?)\)", " ", cleaned)
    return cleaned


def is_veo_hard_quota_limit(text: str) -> bool:
    """Detect hard rate/daily generation limits that block even 0-credit Lower Priority runs."""
    if not text:
        return False
    cleaned = _clean_zero_credit_cost_notices(text)
    return any(m in cleaned for m in _VEO_HARD_QUOTA_MARKERS)


def is_veo_credit_exhausted(text: str) -> bool:
    """Detect paid credit-balance exhaustion notices on Google Flow."""
    if not text:
        return False
    cleaned = _clean_zero_credit_cost_notices(text)
    return any(m in cleaned for m in _VEO_CREDIT_EXHAUSTION_MARKERS)


def is_veo_quota_exhausted(text: str) -> bool:
    """Detect Google Flow quota/credit exhaustion without false-positiving on free 0-credit notices."""
    if not text:
        return False
    return is_veo_hard_quota_limit(text) or is_veo_credit_exhausted(text)


def _extract_matching_line(text: str, markers: tuple[str, ...], max_len: int = 140) -> str:
    """Return the first non-empty line in `text` matching one of `markers`, falling back to line 1."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    for ln in lines:
        cleaned = _clean_zero_credit_cost_notices(ln)
        if any(m in cleaned for m in markers):
            return ln[:max_len]
    return lines[0][:max_len] if lines else ""


def is_veo_queue_full_error(text: str) -> bool:
    """Detect temporary Google Flow concurrent generation slot limits (not credit exhaustion)."""
    if not text:
        return False
    lower = text.lower()
    markers = (
        "too many concurrent",
        "concurrent generation",
        "queue is full",
        "hàng đợi đầy",
        "tối đa",
        "generation limit",
        "wait for current",
        "đợi video hiện tại",
        "chờ tạo xong",
        "too many videos at once",
        "quá nhiều video cùng lúc",
        "please wait until",
    )
    return any(m in lower for m in markers)


def is_veo_unusual_activity_error(text: str) -> bool:
    """Detect Google Flow unusual-activity flags or transient generation failures recoverable via F5."""
    if not text:
        return False
    lower = text.lower()
    markers = (
        "hoạt động bất thường",
        "hành vi bất thường",
        "lưu lượng truy cập bất thường",
        "unusual activity",
        "suspicious activity",
        "unusual traffic",
        "không tạo được video",
        "không thể tạo video",
        "không thể tạo",
        "tạo thất bại",
        "tạo video thất bại",
        "failed to generate",
        "unable to generate",
        "couldn't generate",
        "could not generate",
        "generation failed",
        "something went wrong",
        "đã xảy ra lỗi",
        "try again later",
        "thử lại sau",
        "vui lòng thử lại",
        "please try again",
        "tạm thời không thể",
        "temporarily unavailable",
    )
    return any(m in lower for m in markers)


def is_veo_policy_error(text: str) -> bool:
    """Detect strict Flow safety/policy prompt rejection messages."""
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
        "guideline",
        "nguyên tắc",
        "content blocked",
    )
    return any(m in lower for m in markers)


def has_interactive_captcha_challenge(driver: Any) -> bool:
    """Detect visible interactive CAPTCHA / human verification challenges without bypassing them."""
    script = """
        const selectors = [
            'iframe[src*="recaptcha/api2/bframe"]',
            'iframe[src*="hcaptcha"]',
            'iframe[src*="challenges.cloudflare.com"]'
        ];
        for (const frame of document.querySelectorAll(selectors.join(','))) {
            const r = frame.getBoundingClientRect();
            if (r.width > 120 && r.height > 120) return true;
        }
        return false;
    """
    try:
        return bool(driver.execute_script(script))
    except Exception:
        return False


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


def _dismiss_flow_dialogs(driver: Any) -> None:
    """Best-effort dismissal of credit/upsell modal dialogs without clicking upgrade/buy actions."""
    script = """
        const isVis = (el) => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const dialogs = Array.from(document.querySelectorAll('[role="dialog"], .mat-mdc-dialog-container')).filter(isVis);
        for (const dlg of dialogs) {
            const btns = Array.from(dlg.querySelectorAll('button, [role="button"]')).filter(isVis);
            const closeBtn = btns.find(b => {
                const lbl = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '')).replace(/\\s+/g, ' ').trim().toLowerCase();
                if (!lbl || /upgrade|nâng cấp|buy|mua|subscribe|đăng ký|get credits|nhận tín dụng/.test(lbl)) return false;
                return /^(close|đóng|dismiss|cancel|hủy|huỷ|skip|bỏ qua|not now|để sau|got it|đã hiểu|ok)$/.test(lbl)
                    || /(close|đóng|dismiss|cancel|hủy|huỷ|not now|để sau)/.test(lbl);
            });
            if (closeBtn) {
                try { closeBtn.click(); return true; } catch (e) {}
            }
        }
        const backdrop = document.querySelector('.cdk-overlay-backdrop.cdk-overlay-backdrop-showing');
        if (backdrop && isVis(backdrop)) {
            try { backdrop.click(); return true; } catch (e) {}
        }
        return false;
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
            return r.width > 0 && r.height > 0 && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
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


def _wait_composer_cleared(driver: Any, timeout: float = 2.5) -> bool:
    """Wait briefly until the Flow prompt composer clears after submit so sequential submits never concatenate."""
    script = """
        const isSidebar = el => !!el.closest('aside, nav, header');
        const cands = Array.from(document.querySelectorAll('textarea, [contenteditable="true"][role="textbox"], [contenteditable="true"]'))
            .filter(el => !isSidebar(el) && el.getBoundingClientRect().width > 60);
        if (!cands.length) return true;
        const el = cands[cands.length - 1];
        const cur = (el.value !== undefined ? el.value : (el.innerText || '')).trim();
        return cur.length === 0;
    """
    deadline = time.monotonic() + max(0.2, float(timeout))
    while time.monotonic() < deadline:
        try:
            if driver.execute_script(script):
                return True
        except Exception:
            return False
        time.sleep(0.2)
    return False


def _mark_video_card_downloaded(driver: Any, video_item: dict[str, Any]) -> None:
    """Mark the downloaded card in-DOM so future snapshot polls never re-download it."""
    script = """
        const targetSrc = String(arguments[0] || '');
        const targetImg = String(arguments[1] || '');
        const targetCardId = String(arguments[2] || '');
        const stampCard = (el) => {
            if (!el) return;
            let card = el.closest('[data-media-id], [data-tile-id], [data-id], [data-item-id], article, li') || el.parentElement;
            for (let i = 0; i < 6 && card && !['MAIN', 'BODY', 'SECTION'].includes(card.tagName); i++) {
                const mediaCount = card.querySelectorAll('video, img').length;
                if (mediaCount <= 2) {
                    card.dataset.vlsVeoDownloaded = '1';
                    if (card.parentElement && card.parentElement.querySelectorAll('video, img').length > 2) {
                        break;
                    }
                }
                card = card.parentElement;
            }
            if (el.dataset) el.dataset.vlsVeoDownloaded = '1';
        };
        if (targetSrc) {
            const v = Array.from(document.querySelectorAll('video')).find(x => (x.currentSrc || x.src || '').trim() === targetSrc);
            if (v) { stampCard(v); return true; }
        }
        if (targetImg) {
            const im = Array.from(document.querySelectorAll('img')).find(x => (x.currentSrc || x.src || '').trim() === targetImg);
            if (im) { stampCard(im); return true; }
        }
        if (targetCardId) {
            const c = Array.from(document.querySelectorAll('[data-media-id], [data-tile-id], [data-id], [data-item-id], [id], a[href]')).find(
                x => (x.getAttribute('data-media-id') || x.getAttribute('data-tile-id') || x.getAttribute('data-id') || x.getAttribute('data-item-id') || x.getAttribute('id') || x.getAttribute('href') || '') === targetCardId
            );
            if (c) { stampCard(c); return true; }
        }
        return false;
    """
    try:
        driver.execute_script(
            script,
            str(video_item.get("resolved_src") or video_item.get("src") or ""),
            str(video_item.get("img_src") or ""),
            str(video_item.get("card_id") or ""),
        )
    except Exception:
        pass


def _is_video_item_ready(item: dict[str, Any]) -> bool:
    """Return True if a Flow media card snapshot represents a finished downloadable video or tile."""
    if not isinstance(item, dict) or not str(item.get("key") or "").strip():
        return False
    return bool(
        str(item.get("src") or "").strip()
        or str(item.get("img_src") or "").strip()
        or str(item.get("poster") or "").strip()
        or item.get("kind") == "tile"
    )


_VOLATILE_MEDIA_QUERY_KEYS = frozenset({
    "expires",
    "signature",
    "x-goog-signature",
    "x-goog-date",
    "x-goog-credential",
    "x-goog-expires",
    "x-goog-signedheaders",
    "x-goog-algorithm",
    "googleaccessid",
    "token",
    "authuser",
    "key",
    "sig",
    "t",
    "_ts",
})


def _normalize_media_url(url: str) -> str:
    """Strip volatile signed/expiry query parameters so saved URLs stay comparable after F5."""
    raw = str(url or "").strip()
    if not raw or not raw.lower().startswith(("http://", "https://")):
        return raw
    try:
        parts = urlsplit(raw)
        kept = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in _VOLATILE_MEDIA_QUERY_KEYS
        ]
        if len(kept) == len(parse_qsl(parts.query, keep_blank_values=True)) and not parts.fragment:
            return raw
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept, doseq=True), ""))
    except Exception:
        return raw


def _video_item_identifiers(item: dict[str, Any]) -> set[str]:
    """Return all stable identifiers associated with a Flow video/tile item."""
    if not isinstance(item, dict):
        return set()
    ids: set[str] = set()
    for field_name in ("key", "src", "resolved_src", "img_src", "poster", "card_id"):
        val = str(item.get(field_name) or "").strip()
        if val:
            ids.add(val)
            norm = _normalize_media_url(val)
            if norm:
                ids.add(norm)
    return ids


def snapshot_flow_videos(driver: Any) -> list[dict[str, Any]]:
    """Capture completed video elements and thumbnail tiles in Flow workspace with stable keys."""
    script = """
        const isSidebar = el => !!el.closest('aside, nav, header, .settings-content');
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const findCard = (el) => {
            let cur = el.parentElement;
            let best = el.parentElement || el;
            for (let i = 0; i < 6 && cur && !['MAIN', 'BODY'].includes(cur.tagName); i++) {
                const bigMedias = Array.from(cur.querySelectorAll('video, img')).filter(m => {
                    const r = m.getBoundingClientRect();
                    return r.width >= 100 && r.height >= 60;
                });
                if (bigMedias.length > 1) break;
                best = cur;
                cur = cur.parentElement;
            }
            return best;
        };
        const isCardBusyOrFailed = (card) => {
            if (!card) return false;
            if (card.dataset && card.dataset.vlsVeoDownloaded === '1') return true;
            const busyEl = card.querySelector('mat-spinner, mat-progress-spinner, [role="progressbar"], .animate-spin, svg.animate-spin');
            if (busyEl && isVis(busyEl)) return true;
            const txt = (card.innerText || '').toLowerCase();
            if (/\\b\\d{1,3}%\\b/.test(txt)) return true;
            if (/đang tạo|generating|trong hàng đợi|queued|đang xử lý|đang kết xuất|failed|thất bại|không thể tạo|unable to generate/.test(txt)) {
                return true;
            }
            return false;
        };
        const cardMeta = (card, mediaEl) => {
            const cardId = (card && (
                card.getAttribute('data-media-id') ||
                card.getAttribute('data-tile-id') ||
                card.getAttribute('data-id') ||
                card.getAttribute('data-item-id') ||
                card.getAttribute('id') ||
                (card.querySelector('a[href]') ? card.querySelector('a[href]').getAttribute('href') : '')
            )) || '';
            let hint = (
                (mediaEl && (mediaEl.getAttribute('aria-label') || mediaEl.getAttribute('alt') || mediaEl.getAttribute('title'))) ||
                (card && (card.getAttribute('aria-label') || card.getAttribute('title'))) ||
                ''
            ).trim();
            if (!hint && card) {
                const imgInside = card.querySelector('img[alt]');
                if (imgInside && imgInside.getAttribute('alt')) hint = imgInside.getAttribute('alt').trim();
            }
            if (!hint && card) {
                try {
                    const clone = card.cloneNode(true);
                    clone.querySelectorAll('mat-icon, .mat-icon, .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols, svg, button').forEach(n => n.remove());
                    const rawTxt = (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (rawTxt.length >= 6 && rawTxt.length <= 240) hint = rawTxt;
                } catch (e) {}
            }
            return { cardId, hint };
        };

        const out = [];
        const seenCards = new Set();

        // Pass 1: mounted <video> elements
        Array.from(document.querySelectorAll('video')).forEach((v) => {
            if (isSidebar(v) || !isVis(v)) return;
            const r = v.getBoundingClientRect();
            if (r.width < 80 || r.height < 45) return;
            if (v.dataset && v.dataset.vlsVeoDownloaded === '1') return;
            const card = findCard(v);
            if (card) seenCards.add(card);
            if (isCardBusyOrFailed(card)) return;
            const src = (v.currentSrc || v.src || (v.querySelector('source') ? v.querySelector('source').src : '') || '').trim();
            const poster = (v.getAttribute('poster') || '').trim();
            const siblingImg = card ? card.querySelector('img') : null;
            const imgSrc = siblingImg ? (siblingImg.currentSrc || siblingImg.src || '').trim() : '';
            const meta = cardMeta(card, v);
            const key = src || meta.cardId || poster || imgSrc || ('video_' + out.length + '_' + Math.round(r.width) + 'x' + Math.round(r.height));
            out.push({
                index: out.length,
                kind: 'video',
                key: key,
                src: src,
                img_src: imgSrc,
                poster: poster,
                card_id: meta.cardId,
                prompt_hint: meta.hint,
                ready_state: Number(v.readyState || 0),
                width: Number(v.videoWidth || r.width || 0),
                height: Number(v.videoHeight || r.height || 0)
            });
        });

        // Pass 2: completed video thumbnail tiles before hover mounts <video>
        Array.from(document.querySelectorAll('img')).forEach((img) => {
            if (isSidebar(img) || !isVis(img)) return;
            const r = img.getBoundingClientRect();
            if (r.width < 140 || r.height < 80) return;
            if (!img.complete || (img.naturalWidth || 0) <= 100) return;
            const altLow = (img.getAttribute('alt') || '').toLowerCase();
            const srcStr = (img.currentSrc || img.src || '').trim();
            if (!srcStr || altLow.includes('avatar') || altLow.includes('profile') || srcStr.includes('/a/')) return;
            if (img.dataset && img.dataset.vlsVeoDownloaded === '1') return;

            const card = findCard(img);
            if (card && seenCards.has(card)) return;
            if (isCardBusyOrFailed(card)) return;
            if (card) {
                const hasTileCue = Boolean(
                    card.querySelector('mat-icon, svg, button, a[href], [role="button"]') ||
                    card.closest('main, [class*="grid" i], [class*="gallery" i]')
                );
                if (!hasTileCue) return;
                seenCards.add(card);
            }
            const meta = cardMeta(card, img);
            const key = meta.cardId || srcStr;
            out.push({
                index: out.length,
                kind: 'tile',
                key: key,
                src: '',
                img_src: srcStr,
                poster: '',
                card_id: meta.cardId,
                prompt_hint: meta.hint,
                ready_state: 4,
                width: Number(img.naturalWidth || r.width || 0),
                height: Number(img.naturalHeight || r.height || 0)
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


_FLOW_COUNT_CARDS_JS_HELPER = """
    const collectMediaCards = () => {
        const isSidebar = el => !!el.closest('aside, nav, header, .settings-content');
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const findCard = (el) => {
            let cur = el.parentElement;
            let best = el.parentElement || el;
            for (let i = 0; i < 6 && cur && !['MAIN', 'BODY'].includes(cur.tagName); i++) {
                const bigMedias = Array.from(cur.querySelectorAll('video, img')).filter(m => {
                    const r = m.getBoundingClientRect();
                    return r.width >= 100 && r.height >= 60;
                });
                if (bigMedias.length > 1) break;
                best = cur;
                cur = cur.parentElement;
            }
            return best;
        };
        const cards = new Set();
        const root = document.querySelector('main') || document.body;
        if (!root) return [];
        Array.from(root.querySelectorAll('video, img, [role="progressbar"], mat-spinner, mat-progress-spinner')).forEach(el => {
            if (isSidebar(el) || !isVis(el)) return;
            const card = findCard(el);
            if (card && !isSidebar(card)) cards.add(card);
        });
        return Array.from(cards);
    };
"""


def count_flow_generating_cards(driver: Any) -> int:
    """Count distinct visible media cards inside Flow workspace that are still actively generating."""
    script = _FLOW_COUNT_CARDS_JS_HELPER + """
        const isVis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        let count = 0;
        for (const card of collectMediaCards()) {
            const busyEl = card.querySelector('mat-spinner, mat-progress-spinner, [role="progressbar"], .animate-spin, svg.animate-spin');
            const txt = (card.innerText || '').toLowerCase();
            if ((busyEl && isVis(busyEl)) || /\\b\\d{1,3}%\\b|đang tạo|generating|trong hàng đợi|queued|đang xử lý|đang kết xuất/.test(txt)) {
                if (!/failed|thất bại|không thể tạo|không tạo được|hoạt động bất thường|unusual activity/.test(txt)) {
                    count++;
                }
            }
        }
        return count;
    """
    try:
        return max(0, int(driver.execute_script(script) or 0))
    except Exception:
        return 0


def count_flow_failed_cards(driver: Any) -> tuple[int, str]:
    """Count distinct visible failed/unusual-activity cards inside `<main>` and return `(count, first_snippet)`."""
    script = _FLOW_COUNT_CARDS_JS_HELPER + """
        let count = 0;
        let firstSnippet = '';
        for (const card of collectMediaCards()) {
            const txt = (card.innerText || '').replace(/\\s+/g, ' ').trim();
            const low = txt.toLowerCase();
            if (/hoạt động bất thường|unusual activity|suspicious activity|lưu lượng truy cập bất thường|không tạo được video|không thể tạo|tạo thất bại|failed to generate|unable to generate|couldn't generate|could not generate|something went wrong|đã xảy ra lỗi/.test(low)) {
                count++;
                if (!firstSnippet) firstSnippet = txt.slice(0, 140);
            }
        }
        return { count: count, snippet: firstSnippet };
    """
    try:
        res = driver.execute_script(script)
        if isinstance(res, dict):
            return max(0, int(res.get("count") or 0)), str(res.get("snippet") or "")
    except Exception:
        pass
    return 0, ""


def check_flow_page_errors(driver: Any, *, known_failed_cards: int = 0) -> tuple[str, str]:
    """Check visible alerts/toasts/dialogs and failed cards on Google Flow.

    Returns `(error_type, message)` where `error_type` is `""`, `"quota"`,
    `"credits"`, `"credits_dialog"`, `"session"`, `"policy"`, `"queue_full"`,
    or `"unusual_activity"`.
    """
    cur_url = str(getattr(driver, "current_url", "") or "")
    script = _FLOW_COUNT_CARDS_JS_HELPER + """
        const alertSelectors = [
            '[role="alert"]',
            'mat-snack-bar-container',
            '.mdc-snackbar',
            '.mat-mdc-snack-bar-label',
            '[aria-live="assertive"]',
            '[role="status"]',
            '[data-sonner-toast]',
            '[data-testid*="error" i]',
            '[data-testid*="toast" i]',
            '.toast',
            '.text-destructive'
        ];
        const msgs = [];
        for (const el of document.querySelectorAll(alertSelectors.join(','))) {
            const r = el.getBoundingClientRect();
            if (r.width <= 0 && r.height <= 0 && el.getAttribute('role') !== 'alert') continue;
            const isToast = el.getAttribute('role') === 'alert'
                || !!el.closest('mat-snack-bar-container, .mdc-snackbar, [data-sonner-toast], .toast');
            if (!isToast && el.closest('header, nav, aside, .settings-content')) continue;
            const txt = (el.innerText || '').trim();
            if (txt) msgs.push(txt);
        }
        const dialogMsgs = [];
        for (const dlg of document.querySelectorAll('[role="dialog"]')) {
            const r = dlg.getBoundingClientRect();
            if (r.width <= 0 && r.height <= 0) continue;
            const txt = (dlg.innerText || '').trim();
            if (txt) dialogMsgs.push(txt);
        }
        let failedCardCount = 0;
        let failedCardSnippet = '';
        for (const card of collectMediaCards()) {
            const txt = (card.innerText || '').replace(/\\s+/g, ' ').trim();
            const low = txt.toLowerCase();
            if (/hoạt động bất thường|unusual activity|suspicious activity|lưu lượng truy cập bất thường|không tạo được video|không thể tạo|tạo thất bại|failed to generate|unable to generate|couldn't generate|could not generate|something went wrong|đã xảy ra lỗi/.test(low)) {
                failedCardCount++;
                if (!failedCardSnippet) failedCardSnippet = txt.slice(0, 140);
            }
        }
        const bodyTop = (document.body && document.body.innerText) ? document.body.innerText.slice(0, 2500) : '';
        return {
            alerts: msgs,
            dialogs: dialogMsgs,
            body: bodyTop,
            failedCardCount: failedCardCount,
            failedCardSnippet: failedCardSnippet
        };
    """
    alerts_text = ""
    dialogs_text = ""
    body_text = ""
    failed_card_count = 0
    failed_card_snippet = ""
    try:
        res = driver.execute_script(script)
        if isinstance(res, dict):
            alerts_text = "\n".join(str(x) for x in (res.get("alerts") or []))
            dialogs_text = "\n".join(str(x) for x in (res.get("dialogs") or []))
            body_text = str(res.get("body") or "")
            failed_card_count = int(res.get("failedCardCount") or 0)
            failed_card_snippet = str(res.get("failedCardSnippet") or "")
    except Exception:
        pass

    all_alerts_text = "\n".join(x for x in (alerts_text, dialogs_text) if x).strip()
    combined = f"{all_alerts_text}\n{body_text}".strip()
    if is_veo_session_expired(cur_url, body_text):
        return "session", "Phiên Google Flow đã hết hạn hoặc bị đăng xuất."
    if all_alerts_text and is_veo_queue_full_error(all_alerts_text):
        snippet = all_alerts_text.splitlines()[0][:140]
        return "queue_full", snippet
    if is_veo_hard_quota_limit(combined):
        source = all_alerts_text if (all_alerts_text and is_veo_hard_quota_limit(all_alerts_text)) else body_text
        snippet = _extract_matching_line(source, _VEO_HARD_QUOTA_MARKERS)
        return "quota", f"Tài khoản chạm giới hạn lượt tạo Veo: {snippet}"
    if dialogs_text and is_veo_credit_exhausted(dialogs_text):
        snippet = _extract_matching_line(dialogs_text, _VEO_CREDIT_EXHAUSTION_MARKERS)
        return "credits_dialog", f"Tài khoản hết tín dụng Veo: {snippet}"
    if alerts_text and is_veo_credit_exhausted(alerts_text):
        snippet = _extract_matching_line(alerts_text, _VEO_CREDIT_EXHAUSTION_MARKERS)
        return "credits", f"Tài khoản hết tín dụng Veo: {snippet}"
    if all_alerts_text and is_veo_policy_error(all_alerts_text):
        return "policy", f"Prompt bị Google Flow từ chối / lỗi tạo: {all_alerts_text[:140]}"

    explicit_unusual_markers = (
        "hoạt động bất thường",
        "hành vi bất thường",
        "lưu lượng truy cập bất thường",
        "unusual activity",
        "suspicious activity",
    )
    body_low = body_text.lower()
    explicit_body_unusual = any(m in body_low for m in explicit_unusual_markers)
    if alerts_text and is_veo_unusual_activity_error(alerts_text):
        return "unusual_activity", alerts_text.strip().splitlines()[0][:140]
    if explicit_body_unusual:
        return "unusual_activity", _extract_matching_line(body_text, explicit_unusual_markers)
    if failed_card_count > int(known_failed_cards or 0):
        return "unusual_activity", failed_card_snippet or f"Phát hiện thẻ tạo video thất bại mới ({failed_card_count})."
    return "", ""


def recover_flow_workspace_via_f5(
    driver: Any,
    settings: VeoFlowSettings,
    start_url: str = VEO_FLOW_START_URL,
    log_cb: Callable[[str], None] | None = None,
) -> bool:
    """Reload (F5) Google Flow workspace, confirm session, and re-apply Flow settings."""
    log_cb = log_cb or (lambda _m: None)
    log_cb("🔄 Đang F5 tải lại trang Google Flow để khôi phục phiên tạo video...")
    cur_url = str(getattr(driver, "current_url", "") or "").strip()
    try:
        driver.refresh()
    except Exception:
        driver.get(cur_url or start_url or VEO_FLOW_START_URL)
    time.sleep(2.5)

    is_ok, _email, msg = wait_for_veo_flow_login(driver, timeout=15.0)
    if not is_ok:
        cur_after = str(getattr(driver, "current_url", "") or "").lower()
        if "accounts.google.com" in cur_after or "đăng nhập" in msg.lower():
            raise VeoSessionExpiredError(msg or "Phiên Google Flow đã bị đăng xuất sau khi F5.")

    if has_interactive_captcha_challenge(driver):
        log_cb("⚠ Phát hiện thử thách xác minh CAPTCHA tương tác trên trang — dừng tự động gửi lại.")
        return False

    if not ensure_flow_project_workspace(
        driver,
        start_url=start_url,
        create_new_project=False,
        log_cb=log_cb,
    ):
        log_cb("⚠ Không quay lại được workspace Google Flow sau khi F5.")
        return False

    time.sleep(2.5)
    apply_flow_settings(driver, settings, log_cb=log_cb)
    return True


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
        if err_kind in ("quota", "credits", "credits_dialog"):
            raise VeoQuotaExceededError(err_msg)
        if err_kind == "session":
            raise VeoSessionExpiredError(err_msg)
        if err_kind == "policy":
            raise VeoPromptRejectedError(err_msg)

        all_videos = snapshot_flow_videos(driver)
        new_ready = [
            v for v in all_videos
            if _is_video_item_ready(v) and not (baseline_keys & _video_item_identifiers(v))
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
        if _is_video_item_ready(v) and not (baseline_keys & _video_item_identifiers(v))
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


def _locate_target_media_element(driver: Any, video_item: dict[str, Any]) -> Any:
    """Locate the target `<video>`, tile `<img>`, or card WebElement corresponding to `video_item`."""
    script = """
        const targetSrc = String(arguments[0] || '');
        const targetImg = String(arguments[1] || '');
        const targetPoster = String(arguments[2] || '');
        const targetCardId = String(arguments[3] || '');
        const targetIdx = Number(arguments[4] || 0);
        const isVis = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const isSidebar = (el) => !!el.closest('aside, nav, header, .settings-content');

        const videos = Array.from(document.querySelectorAll('video')).filter(v => !isSidebar(v) && isVis(v));
        if (targetSrc) {
            const bySrc = videos.find(v => (v.currentSrc || v.src || (v.querySelector('source') ? v.querySelector('source').src : '') || '').trim() === targetSrc);
            if (bySrc) return bySrc;
        }
        const imgs = Array.from(document.querySelectorAll('img')).filter(im => !isSidebar(im) && isVis(im) && im.getBoundingClientRect().width >= 140);
        if (targetImg) {
            const byImg = imgs.find(im => (im.currentSrc || im.src || '').trim() === targetImg);
            if (byImg) return byImg;
        }
        if (targetPoster) {
            const byPoster = videos.find(v => (v.getAttribute('poster') || '').trim() === targetPoster);
            if (byPoster) return byPoster;
        }
        if (targetCardId) {
            const card = Array.from(document.querySelectorAll('[data-media-id], [data-tile-id], [data-id], [data-item-id], [id], a[href]')).find(
                x => !isSidebar(x) && (x.getAttribute('data-media-id') || x.getAttribute('data-tile-id') || x.getAttribute('data-id') || x.getAttribute('data-item-id') || x.getAttribute('id') || x.getAttribute('href') || '') === targetCardId
            );
            if (card && isVis(card)) return card.querySelector('video, img') || card;
        }
        const combined = [...videos, ...imgs];
        if (combined[targetIdx]) return combined[targetIdx];
        return combined.length ? combined[combined.length - 1] : null;
    """
    try:
        el = driver.execute_script(
            script,
            str(video_item.get("src") or ""),
            str(video_item.get("img_src") or ""),
            str(video_item.get("poster") or ""),
            str(video_item.get("card_id") or ""),
            int(video_item.get("index") or 0),
        )
        return el if el and hasattr(el, "tag_name") else None
    except Exception:
        return None


def _has_open_menu_overlay(driver: Any) -> bool:
    """Return True if an Angular Material / ARIA popup menu with items is currently open."""
    script = """
        const items = Array.from(document.querySelectorAll(
            '.cdk-overlay-container [role="menuitem"], .cdk-overlay-container .mat-mdc-menu-item, [role="menu"] button, [role="menu"] [role="menuitem"]'
        ));
        return items.some(el => {
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        });
    """
    try:
        return bool(driver.execute_script(script))
    except Exception:
        return False


def _click_menu_option(
    driver: Any,
    labels: tuple[str, ...],
    icon_cues: tuple[str, ...] = (),
) -> tuple[str, bool]:
    """Click an open menu option inside `.cdk-overlay-container` / `[role="menu"]`.

    Returns `(clicked_label, is_submenu_trigger)`.
    """
    script = """
        const targets = arguments[0].map(s => s.toLowerCase().trim());
        const iconTargets = arguments[1].map(s => s.toLowerCase().trim());
        const isVis = (el) => {
            if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const cleanLabel = (el) => {
            try {
                const clone = el.cloneNode(true);
                clone.querySelectorAll('mat-icon, .mat-icon, .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols, svg').forEach(n => n.remove());
                return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            } catch (e) {
                return (el.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            }
        };
        const iconText = (el) => Array.from(el.querySelectorAll('mat-icon, .mat-icon, .google-symbols'))
            .map(n => (n.innerText || n.textContent || '').trim().toLowerCase())
            .join(' ');
        const isSummaryPill = (txt) => (
            (txt.includes('720p') || txt.includes('1080p')) &&
            (txt.includes('·') || txt.includes('giây') || /\\bx[1-4]\\b/.test(txt))
        );

        let opts = Array.from(document.querySelectorAll(
            '.cdk-overlay-container [role="menuitem"], .cdk-overlay-container .mat-mdc-menu-item, .cdk-overlay-container [role="option"], [role="menu"] button, [role="menu"] [role="menuitem"], [role="menu"] a'
        )).filter(isVis);

        for (const t of targets) {
            const exact = opts.find(el => {
                const full = cleanLabel(el);
                if (isSummaryPill(full)) return false;
                const aria = (el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                return full === t || aria === t;
            });
            if (exact) {
                const hasSub = exact.getAttribute('aria-haspopup') === 'menu' || exact.classList.contains('mat-mdc-menu-submenu-trigger');
                exact.scrollIntoView({block: 'center'});
                try { exact.dispatchEvent(new MouseEvent('mouseenter', {bubbles: true})); } catch (e) {}
                exact.click();
                return [cleanLabel(exact) || t, hasSub];
            }
        }
        for (const t of targets) {
            const partial = opts.find(el => {
                const full = cleanLabel(el);
                const aria = (el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                const iTxt = iconText(el);
                if (isSummaryPill(full)) return false;
                if (full.includes(t) && full.length <= t.length + 24) return true;
                if (aria.includes(t) && aria.length <= t.length + 24) return true;
                return iconTargets.some(ic => iTxt.includes(ic));
            });
            if (partial) {
                const hasSub = partial.getAttribute('aria-haspopup') === 'menu' || partial.classList.contains('mat-mdc-menu-submenu-trigger');
                partial.scrollIntoView({block: 'center'});
                try { partial.dispatchEvent(new MouseEvent('mouseenter', {bubbles: true})); } catch (e) {}
                partial.click();
                return [cleanLabel(partial) || t, hasSub];
            }
        }
        return ['', false];
    """
    try:
        res = driver.execute_script(script, list(labels), list(icon_cues))
        if isinstance(res, (list, tuple)) and len(res) >= 2:
            return str(res[0] or ""), bool(res[1])
    except Exception:
        pass
    return "", False


def _dismiss_flow_overlays(driver: Any) -> None:
    """Close any open popup menu, CDK overlay, or preview modal cleanly."""
    try:
        driver.execute_script("""
            const backdrops = Array.from(document.querySelectorAll('.cdk-overlay-backdrop.cdk-overlay-backdrop-showing'));
            if (backdrops.length) {
                backdrops.forEach(b => { try { b.click(); } catch (e) {} });
                return true;
            }
            const closeBtns = Array.from(document.querySelectorAll('button, [role="button"]')).filter(b => {
                const r = b.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) return false;
                const l = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).replace(/\\s+/g, ' ').trim().toLowerCase();
                return l === 'close' || l === 'đóng' || l === 'arrow_back' || l === 'back' || l === 'quay lại';
            });
            if (closeBtns.length) {
                closeBtns[0].click();
                return true;
            }
            return false;
        """)
    except Exception:
        pass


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
    """Trigger Google Flow download (hover + right-click context menu or hover button) preferring 1080p."""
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
    target_img = str(video_item.get("img_src") or "")
    target_poster = str(video_item.get("poster") or "")
    target_card_id = str(video_item.get("card_id") or "")
    target_idx = int(video_item.get("index") or 0)
    want_1080 = "1080" in str(target_resolution or "1080p")
    res_labels = (
        ("đã nâng cấp (1080p)", "upscaled (1080p)", "1080p", "nâng cấp lên 1080p", "upscale to 1080p", "720p", "kích thước gốc", "original")
        if want_1080
        else ("720p", "kích thước gốc", "original", "1080p")
    )

    step1_res = ""
    opened_modal = False
    opened_context_menu = False
    resolved_src = target_src

    try:
        # Step 1A: Real hover + right-click (context_click) directly on the video/tile card!
        target_el = _locate_target_media_element(driver, video_item)
        if target_el is not None:
            try:
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", target_el)
                time.sleep(0.15)
            except Exception:
                pass
            try:
                from selenium.webdriver.common.action_chains import ActionChains

                ActionChains(driver).move_to_element(target_el).pause(0.25).context_click(target_el).perform()
                time.sleep(0.45)
                opened_context_menu = _has_open_menu_overlay(driver)
            except Exception:
                pass

        # JS contextmenu fallback when ActionChains didn't open the menu (or for mock tests)
        if not opened_context_menu:
            js_ctx_script = """
                const targetSrc = String(arguments[0] || '');
                const targetImg = String(arguments[1] || '');
                const targetCardId = String(arguments[2] || '');
                const targetIdx = Number(arguments[3] || 0);
                const isVis = (el) => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const isSidebar = (el) => !!el.closest('aside, nav, header, .settings-content');
                const videos = Array.from(document.querySelectorAll('video')).filter(v => !isSidebar(v) && isVis(v));
                const imgs = Array.from(document.querySelectorAll('img')).filter(im => !isSidebar(im) && isVis(im) && im.getBoundingClientRect().width >= 140);
                let el = null;
                if (targetSrc) el = videos.find(v => (v.currentSrc || v.src || '').trim() === targetSrc);
                if (!el && targetImg) el = imgs.find(im => (im.currentSrc || im.src || '').trim() === targetImg);
                if (!el && targetCardId) {
                    const card = Array.from(document.querySelectorAll('[data-media-id], [data-tile-id], [data-id], [data-item-id], [id], a[href]')).find(
                        x => !isSidebar(x) && (x.getAttribute('data-media-id') || x.getAttribute('data-tile-id') || x.getAttribute('data-id') || x.getAttribute('data-item-id') || x.getAttribute('id') || x.getAttribute('href') || '') === targetCardId
                    );
                    if (card) el = card.querySelector('video, img') || card;
                }
                if (!el) {
                    const combined = [...videos, ...imgs];
                    el = combined[targetIdx] || combined[combined.length - 1] || null;
                }
                if (!el) return false;
                el.scrollIntoView({block: 'center'});
                const r = el.getBoundingClientRect();
                const cx = r.left + r.width / 2;
                const cy = r.top + r.height / 2;
                el.dispatchEvent(new MouseEvent('mouseenter', {bubbles: true, clientX: cx, clientY: cy}));
                el.dispatchEvent(new MouseEvent('mouseover', {bubbles: true, clientX: cx, clientY: cy}));
                el.dispatchEvent(new MouseEvent('contextmenu', {bubbles: true, cancelable: true, view: window, button: 2, buttons: 2, clientX: cx, clientY: cy}));
                return true;
            """
            try:
                if driver.execute_script(js_ctx_script, target_src, target_img, target_card_id, target_idx):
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
                step1_res = "clicked_context_download"
                log_cb(f"🖱 Đã chuột phải mở menu tải video trên Flow ({dl_lbl}).")
                time.sleep(0.45 if has_submenu else 0.35)
                if has_submenu:
                    # Hover download submenu if needed & pick 1080p/720p
                    try:
                        from selenium.webdriver.common.action_chains import ActionChains
                        from selenium.webdriver.common.by import By

                        for menu_el in driver.find_elements(By.CSS_SELECTOR, ".cdk-overlay-container [role='menuitem'], .cdk-overlay-container .mat-mdc-menu-item"):
                            if dl_lbl.lower() in (menu_el.text or "").lower():
                                ActionChains(driver).move_to_element(menu_el).pause(0.25).perform()
                                time.sleep(0.35)
                                break
                    except Exception:
                        pass
            else:
                _dismiss_flow_overlays(driver)
                time.sleep(0.2)

        # Step 1B: Fallback to card hover Download / more_vert buttons (supports both <video> and tile <img>)
        if not step1_res:
            click_card_dl_js = """
                const targetSrc = String(arguments[0] || '');
                const targetIdx = Number(arguments[1] || 0);
                const targetImg = String(arguments[2] || '');
                const targetCardId = String(arguments[3] || '');
                const isSidebar = el => !!el.closest('aside, nav, header');
                const videos = Array.from(document.querySelectorAll('video')).filter(v => !isSidebar(v));
                const imgs = Array.from(document.querySelectorAll('img')).filter(im => !isSidebar(im) && im.getBoundingClientRect().width >= 140);

                let targetVideo = videos.find(v => (v.currentSrc || v.src || '').trim() === targetSrc && targetSrc);
                if (!targetVideo && targetImg) targetVideo = imgs.find(im => (im.currentSrc || im.src || '').trim() === targetImg);
                if (!targetVideo && targetCardId) {
                    const card = Array.from(document.querySelectorAll('[data-media-id], [data-tile-id], [data-id], [data-item-id], [id], a[href]')).find(
                        x => (x.getAttribute('data-media-id') || x.getAttribute('data-tile-id') || x.getAttribute('data-id') || x.getAttribute('data-item-id') || x.getAttribute('id') || x.getAttribute('href') || '') === targetCardId
                    );
                    if (card) targetVideo = card.querySelector('video, img') || card;
                }
                const combined = [...videos, ...imgs];
                if (!targetVideo && combined[targetIdx]) targetVideo = combined[targetIdx];
                if (!targetVideo && combined.length) targetVideo = combined[combined.length - 1];
                if (!targetVideo) return 'no_video';

                targetVideo.scrollIntoView({block: 'center'});
                targetVideo.dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));
                targetVideo.dispatchEvent(new MouseEvent('mouseenter', {bubbles: true}));

                let card = targetVideo.parentElement || targetVideo;
                for (let i = 0; i < 6 && card && !['MAIN', 'BODY'].includes(card.tagName); i++) {
                    card.dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));
                    card.dispatchEvent(new MouseEvent('mouseenter', {bubbles: true}));
                    const btns = Array.from(card.querySelectorAll('button, a, [role="button"]')).filter(b => {
                        const r = b.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0 || b.disabled) return false;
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
                step1_res = str(driver.execute_script(click_card_dl_js, target_src, target_idx, target_img, target_card_id) or "")
            except Exception:
                step1_res = ""

        # Step 1C: Modal/preview fallback if card hover icons weren't found
        if step1_res in ("no_btn", ""):
            if target_el is not None:
                try:
                    target_el.click()
                    opened_modal = True
                except Exception:
                    pass
            if not opened_modal:
                open_modal_js = """
                    const targetSrc = String(arguments[0] || '');
                    const targetIdx = Number(arguments[1] || 0);
                    const targetImg = String(arguments[2] || '');
                    const videos = Array.from(document.querySelectorAll('video'));
                    const imgs = Array.from(document.querySelectorAll('img')).filter(im => !im.closest('aside, nav, header') && im.getBoundingClientRect().width >= 140);
                    let targetVideo = videos.find(v => (v.currentSrc || v.src || '').trim() === targetSrc && targetSrc);
                    if (!targetVideo && targetImg) targetVideo = imgs.find(im => (im.currentSrc || im.src || '').trim() === targetImg);
                    const combined = [...videos, ...imgs];
                    if (!targetVideo && combined[targetIdx]) targetVideo = combined[targetIdx];
                    if (!targetVideo && combined.length) targetVideo = combined[combined.length - 1];
                    if (!targetVideo) return false;
                    targetVideo.scrollIntoView({block: 'center'});
                    targetVideo.click();
                    return true;
                """
                try:
                    if driver.execute_script(open_modal_js, target_src, target_idx, target_img):
                        opened_modal = True
                except Exception:
                    pass
            if opened_modal:
                time.sleep(0.8)
                try:
                    modal_src = str(driver.execute_script("""
                        const v = Array.from(document.querySelectorAll('video')).find(x => (x.currentSrc || x.src || '').trim().startsWith('http'));
                        return v ? (v.currentSrc || v.src || '').trim() : '';
                    """) or "")
                    if modal_src:
                        resolved_src = modal_src
                        video_item["resolved_src"] = modal_src
                except Exception:
                    pass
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
                try:
                    step1_res = str(driver.execute_script(modal_btn_js) or "")
                except Exception:
                    pass

        time.sleep(0.45)

        if step1_res == "clicked_more":
            menu_lbl, _sub = _click_menu_option(driver, ("tải xuống", "download"), icon_cues=("download", "file_download"))
            if not menu_lbl:
                _click_exact_option(driver, ("tải xuống", "download"))
            time.sleep(0.45)

        # Step 2: Select 1080p / 720p resolution if a resolution menu opened
        picked_res, _ = _click_menu_option(driver, res_labels)
        if not picked_res:
            picked_res = _click_exact_option(driver, res_labels)
        if picked_res:
            log_cb(f"📥 Đã chọn chất lượng tải về trên Flow: {picked_res}")

        # Step 3: Wait for file download + toast upscaling, with fast HTTP fallback if UI failed
        start_dl_wait = time.monotonic()
        deadline = start_dl_wait + timeout
        last_toast_check = 0.0
        tried_http_fallback = False

        while time.monotonic() < deadline:
            if cancel_check():
                raise RuntimeError("Người dùng đã dừng tác vụ khi đang tải video.")

            found = _find_downloaded_video_file(dl_dir, before_files)
            if found is not None:
                size_mb = round(found.stat().st_size / (1024 * 1024), 2)
                _mark_video_card_downloaded(driver, video_item)
                log_cb(f"✔ Đã tải video từ Flow: {found.name} ({size_mb} MB)")
                return found

            elapsed = time.monotonic() - start_dl_wait
            has_active_part = any(
                f.is_file() and f.suffix.lower() in (".crdownload", ".tmp", ".part")
                for f in dl_dir.iterdir()
            )
            has_upscale_toast = False

            now = time.monotonic()
            if now - last_toast_check >= 2.5:
                last_toast_check = now
                toast_check_js = """
                    const toasts = document.querySelectorAll('mat-snack-bar-container, .mdc-snackbar, [data-sonner-toast], [role="status"], [role="alert"], .toast');
                    let upscaling = false;
                    for (const t of toasts) {
                        const txt = (t.innerText || '').toLowerCase();
                        if (txt.includes('1080') || txt.includes('upscal') || txt.includes('nâng cấp') || txt.includes('ready') || txt.includes('sẵn sàng')) {
                            upscaling = true;
                            const btn = Array.from(t.querySelectorAll('button, a')).find(b => {
                                const l = (b.innerText || '').toLowerCase();
                                return l.includes('download') || l.includes('tải');
                            });
                            if (btn) { btn.click(); return 'clicked_toast'; }
                        }
                    }
                    return upscaling ? 'upscaling' : '';
                """
                try:
                    toast_state = str(driver.execute_script(toast_check_js) or "")
                    if toast_state == "clicked_toast":
                        has_upscale_toast = True
                        log_cb("📥 Phát hiện nút tải bản 1080p hoàn tất trên toast, đang tải về...")
                    elif toast_state == "upscaling":
                        has_upscale_toast = True
                except Exception:
                    pass

            should_fast_http = (
                not tried_http_fallback
                and resolved_src.lower().startswith("http")
                and not has_active_part
                and not has_upscale_toast
                and (step1_res in ("no_btn", "no_video") or elapsed >= 25.0)
            )
            if should_fast_http:
                tried_http_fallback = True
                log_cb("⚠ Chuyển sang tải trực tiếp qua stream URL của Google Flow...")
                fallback_path = dl_dir / f"flow_fallback_{int(time.time())}.mp4"
                dl_fb = _download_via_requests(resolved_src, driver, fallback_path)
                if dl_fb is not None:
                    _mark_video_card_downloaded(driver, video_item)
                    return dl_fb

            time.sleep(0.7)

        if not tried_http_fallback and resolved_src.lower().startswith("http"):
            log_cb("⚠ Thử tải trực tiếp qua stream URL dự phòng của Google Flow...")
            fallback_path = dl_dir / f"flow_fallback_{int(time.time())}.mp4"
            dl_fb = _download_via_requests(resolved_src, driver, fallback_path)
            if dl_fb is not None:
                _mark_video_card_downloaded(driver, video_item)
                return dl_fb

        raise TimeoutError("Hết thời gian chờ tải video 1080p từ Google Flow.")
    finally:
        if opened_context_menu or opened_modal:
            _dismiss_flow_overlays(driver)
            if opened_modal:
                try:
                    from selenium.webdriver.common.keys import Keys
                    driver.switch_to.active_element.send_keys(Keys.ESCAPE)
                except Exception:
                    pass
            time.sleep(0.25)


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


def _pick_matching_in_flight_job(
    in_flight: list[dict[str, Any]],
    video_item: dict[str, Any],
) -> dict[str, Any]:
    """Match a completed Flow video/tile to its corresponding in-flight prompt job (or oldest FIFO)."""
    hint = re.sub(r"\s+", " ", str(video_item.get("prompt_hint") or "").strip().lower())
    if hint and len(in_flight) > 1:
        hint_words = {w for w in re.findall(r"\w+", hint) if len(w) >= 3}
        best_job: dict[str, Any] | None = None
        best_score = 0
        for job in in_flight:
            candidates = (
                str(job.get("prompt_text") or "").strip().lower(),
                str(job.get("final_prompt") or "").strip().lower(),
            )
            for cand in candidates:
                if not cand:
                    continue
                if hint in cand or cand[:28] in hint:
                    return job
                cand_words = {w for w in re.findall(r"\w+", cand) if len(w) >= 3}
                overlap = len(hint_words & cand_words)
                if overlap > best_score:
                    best_score = overlap
                    best_job = job
        if best_job is not None and best_score >= 2:
            return best_job
    return in_flight[0]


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

        pipeline_limit = max(1, min(10, int(getattr(self.settings, "pipeline_size", 5) or 5)))
        effective_concurrency = max(1, min(self.concurrency, len(sorted_accounts)))
        self.log_signal.emit(
            f"🚀 Bắt đầu Farm Veo 3 Flow: {len(self.prompt_items)} prompt "
            f"| Model: {self.settings.model} | Tỉ lệ: {self.settings.aspect_ratio} "
            f"| {self.settings.duration} | x{self.settings.outputs_per_prompt} | {self.settings.target_resolution} "
            f"| Hàng đợi: {pipeline_limit} prompt/TK | {len(sorted_accounts)} tài khoản ({effective_concurrency} luồng song song)."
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
                        startup_timeout=90.0,
                        log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                        cancel_check=lambda: self._stopped,
                        clean_locks=True,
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
                    account_settings = replace(self.settings)
                    lower_priority_fallback_attempted = False
                    lower_priority_verified = False
                    logged_zero_credit_notice = False

                    applied_cfg = apply_flow_settings(
                        driver,
                        account_settings,
                        log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                    )
                    need_cfg_retry = not applied_cfg or (
                        is_lower_priority_veo_model(account_settings.model)
                        and not is_lower_priority_veo_model(str((applied_cfg or {}).get("model") or ""))
                    )
                    if need_cfg_retry:
                        self.log_signal.emit(f"⚠ [{tag}]: Chưa xác nhận được bảng cài đặt Flow, thử lại 1 lần...")
                        time.sleep(1.5)
                        applied_cfg = apply_flow_settings(
                            driver,
                            account_settings,
                            log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                        )
                    lower_priority_verified = is_lower_priority_veo_model(
                        str((applied_cfg or {}).get("model") or "")
                    )

                    expected_per_prompt = max(1, min(4, int(self.settings.outputs_per_prompt or 1)))
                    gen_timeout = float(self.settings.generation_timeout or 900.0)
                    known_video_keys: set[str] = set()
                    for base_v in snapshot_flow_videos(driver):
                        known_video_keys.update(_video_item_identifiers(base_v))

                    known_failed_cards, _ = count_flow_failed_cards(driver)
                    consecutive_unusual_f5 = 0
                    max_unusual_f5 = max(1, int(getattr(self.settings, "max_unusual_retries", 5) or 5))

                    in_flight: list[dict[str, Any]] = []

                    def _requeue_job(job_dict: dict[str, Any], max_retries: int = 2) -> None:
                        nonlocal completed_count, failed_count
                        if job_dict.get("saved_paths"):
                            with stats_lock:
                                completed_count += 1
                                rem = max(0, total_items - (completed_count + failed_count))
                                self.stats_signal.emit(total_items, completed_count, failed_count, rem)
                            return
                        if int(job_dict.get("retries") or 0) < max_retries:
                            with queue_lock:
                                work_queue.insert(
                                    0,
                                    (
                                        job_dict["prompt_id"],
                                        job_dict["prompt_text"],
                                        job_dict["image_path"],
                                        int(job_dict.get("retries") or 0) + 1,
                                    ),
                                )
                        else:
                            with stats_lock:
                                failed_count += 1
                                rem = max(0, total_items - (completed_count + failed_count))
                                self.stats_signal.emit(total_items, completed_count, failed_count, rem)

                    def _harvest_unsaved_videos(re_stamp_known: bool = False) -> bool:
                        nonlocal completed_count, failed_count, account_done_videos, consecutive_unusual_f5
                        all_videos = snapshot_flow_videos(driver)
                        if re_stamp_known:
                            for existing_v in all_videos:
                                if known_video_keys & _video_item_identifiers(existing_v):
                                    _mark_video_card_downloaded(driver, existing_v)

                        newly_finished = [
                            v for v in all_videos
                            if _is_video_item_ready(v) and not (known_video_keys & _video_item_identifiers(v))
                        ]
                        if not newly_finished or not in_flight:
                            return False

                        max_expected_remaining = sum(
                            max(1, j["expected_videos"] - len(j["saved_paths"]))
                            for j in in_flight
                        )
                        slot_freed = False
                        for v_item in newly_finished[:max_expected_remaining]:
                            if self._stopped or not in_flight:
                                break
                            known_video_keys.update(_video_item_identifiers(v_item))
                            target_job = _pick_matching_in_flight_job(in_flight, v_item)
                            pid = target_job["prompt_id"]
                            v_idx = len(target_job["saved_paths"]) + 1
                            exp_n = target_job["expected_videos"]
                            self.worker_status_signal.emit(
                                worker_id,
                                f"Chuột phải tải Prompt #{pid:04d} ({v_idx}/{exp_n})...",
                            )
                            try:
                                raw_dl = download_flow_video_1080p(
                                    driver,
                                    v_item,
                                    temp_dl_dir,
                                    target_resolution=self.settings.target_resolution,
                                    timeout=float(self.settings.download_timeout or 240.0),
                                    cancel_check=lambda: self._stopped,
                                    log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                                )
                                if v_item.get("resolved_src"):
                                    res_src = str(v_item["resolved_src"]).strip()
                                    known_video_keys.add(res_src)
                                    known_video_keys.add(_normalize_media_url(res_src))
                                dest_path = build_veo_output_path(
                                    self.output_dir,
                                    pid,
                                    target_job["prompt_text"],
                                    variant_index=v_idx,
                                    total_variants=exp_n,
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
                                target_job["saved_paths"].append(final_path)
                                account_done_videos += 1
                                consecutive_unusual_f5 = 0
                                self.account_completed_signal.emit(acc.account_id, 1)
                                res_tag = f"{out_w}x{out_h}" + (" (FFmpeg 1080p)" if upscaled else "")
                                self.log_signal.emit(
                                    f"🎉 [{tag}] [Prompt #{pid:04d}]: Lưu -> {final_path.name} [{res_tag}]"
                                )
                                try:
                                    raw_dl.unlink(missing_ok=True)
                                except OSError:
                                    pass

                                if len(target_job["saved_paths"]) >= exp_n:
                                    in_flight.remove(target_job)
                                    slot_freed = True
                                    with stats_lock:
                                        completed_count += 1
                                        rem = max(0, total_items - (completed_count + failed_count))
                                        self.stats_signal.emit(total_items, completed_count, failed_count, rem)
                                        pct = int((min(completed_count + failed_count, total_items) / max(1, total_items)) * 100)
                                        self.progress_signal.emit(pct, f"Đã xong {completed_count}/{total_items} prompt")
                            except Exception as dl_err:
                                self.log_signal.emit(f"❌ [{tag}] [Prompt #{pid:04d}] Lỗi tải video: {dl_err}")
                                in_flight.remove(target_job)
                                slot_freed = True
                                with stats_lock:
                                    if target_job["saved_paths"]:
                                        completed_count += 1
                                    else:
                                        failed_count += 1
                                    rem = max(0, total_items - (completed_count + failed_count))
                                    self.stats_signal.emit(total_items, completed_count, failed_count, rem)
                        return slot_freed

                    def _handle_unusual_activity_recovery(
                        reason_msg: str,
                        failed_submit_item: tuple[int, str, Path | None, int] | None = None,
                    ) -> bool:
                        nonlocal consecutive_unusual_f5, known_failed_cards
                        retry_cap = max(2, max_unusual_f5)
                        self.log_signal.emit(
                            f"⚠ [{tag}]: Google Veo báo hoạt động bất thường / không tạo được video ({reason_msg})."
                        )

                        def _requeue_all_unfinished() -> None:
                            if failed_submit_item is not None:
                                pid_s, ptxt_s, img_s, ret_s = failed_submit_item
                                _requeue_job(
                                    {
                                        "prompt_id": pid_s,
                                        "prompt_text": ptxt_s,
                                        "image_path": img_s,
                                        "retries": ret_s,
                                        "saved_paths": [],
                                    },
                                    max_retries=retry_cap,
                                )
                            for rem_job in reversed(in_flight):
                                _requeue_job(rem_job, max_retries=retry_cap)
                            in_flight.clear()

                        if has_interactive_captcha_challenge(driver):
                            _requeue_all_unfinished()
                            self.account_status_signal.emit(acc.account_id, "error", "⚠ Cần xác minh CAPTCHA thủ công")
                            self.log_signal.emit(
                                f"🛑 [{tag}]: Xuất hiện thử thách CAPTCHA thủ công — dừng tài khoản này để chuyển việc sang tài khoản khác."
                            )
                            return False

                        consecutive_unusual_f5 += 1
                        if consecutive_unusual_f5 > max_unusual_f5:
                            _requeue_all_unfinished()
                            self.account_status_signal.emit(
                                acc.account_id,
                                "error",
                                "⚠ Liên tục báo hoạt động bất thường sau nhiều lần F5",
                            )
                            self.log_signal.emit(
                                f"🔄 [{tag}]: Quá {max_unusual_f5} lần F5 liên tiếp không tạo được video — chuyển prompt sang tài khoản khác!"
                            )
                            return False

                        # Save any videos already completed before F5
                        _harvest_unsaved_videos(re_stamp_known=False)

                        if failed_submit_item is not None:
                            pid_s, ptxt_s, img_s, ret_s = failed_submit_item
                            _requeue_job(
                                {
                                    "prompt_id": pid_s,
                                    "prompt_text": ptxt_s,
                                    "image_path": img_s,
                                    "retries": ret_s,
                                    "saved_paths": [],
                                },
                                max_retries=retry_cap,
                            )

                        cooldown = min(15.0, 3.0 * consecutive_unusual_f5)
                        self.worker_status_signal.emit(
                            worker_id,
                            f"F5 khôi phục Flow ({consecutive_unusual_f5}/{max_unusual_f5})...",
                        )
                        cool_end = time.monotonic() + cooldown
                        while time.monotonic() < cool_end:
                            if self._stopped:
                                _requeue_all_unfinished()
                                return False
                            time.sleep(0.5)

                        recovered = recover_flow_workspace_via_f5(
                            driver,
                            account_settings,
                            start_url=start_url,
                            log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                        )
                        if not recovered:
                            for rem_job in reversed(in_flight):
                                _requeue_job(rem_job, max_retries=retry_cap)
                            in_flight.clear()
                            self.account_status_signal.emit(
                                acc.account_id,
                                "error",
                                "⚠ Không khôi phục được Flow sau F5",
                            )
                            return False

                        # Re-stamp previously saved cards and harvest any unsaved finished videos on refreshed grid
                        _harvest_unsaved_videos(re_stamp_known=True)
                        known_failed_cards, _ = count_flow_failed_cards(driver)

                        # Any in-flight jobs no longer generating on Flow must be re-queued for resend
                        active_gen_count = count_flow_generating_cards(driver)
                        while len(in_flight) > active_gen_count:
                            dropped_job = in_flight.pop()
                            _requeue_job(dropped_job, max_retries=retry_cap)

                        self.log_signal.emit(
                            f"✔ [{tag}]: Đã F5 khôi phục Flow thành công — tiếp tục gửi lại prompt và tải video chưa lưu "
                            f"(đang chạy: {len(in_flight)}/{pipeline_limit})."
                        )
                        return True

                    def _try_fallback_to_lower_priority_model(reason_msg: str) -> bool:
                        nonlocal account_settings, lower_priority_verified, lower_priority_fallback_attempted
                        if lower_priority_fallback_attempted:
                            return False
                        lower_priority_fallback_attempted = True
                        _dismiss_flow_dialogs(driver)
                        time.sleep(0.4)
                        fallback_settings = replace(account_settings, model=VEO_LOW_PRIORITY_FALLBACK_MODEL)
                        if is_lower_priority_veo_model(account_settings.model):
                            self.log_signal.emit(
                                f"ℹ [{tag}]: {reason_msg} — đang xác nhận lại model {VEO_LOW_PRIORITY_FALLBACK_MODEL} (0 tín dụng) để chạy tiếp..."
                            )
                        else:
                            self.log_signal.emit(
                                f"🔄 [{tag}]: {reason_msg} — tự động chuyển từ {account_settings.model} sang "
                                f"{VEO_LOW_PRIORITY_FALLBACK_MODEL} (0 tín dụng) để chạy tiếp!"
                            )
                        applied_fb = apply_flow_settings(
                            driver,
                            fallback_settings,
                            log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                        )
                        chosen_fb = str((applied_fb or {}).get("model") or "")
                        if is_lower_priority_veo_model(chosen_fb):
                            account_settings = fallback_settings
                            lower_priority_verified = True
                            self.account_status_signal.emit(
                                acc.account_id,
                                "running",
                                "▶ Đang chạy (Lite Lower Priority)",
                            )
                            return True
                        self.log_signal.emit(
                            f"⚠ [{tag}]: Tài khoản không hỗ trợ hoặc không chọn được {VEO_LOW_PRIORITY_FALLBACK_MODEL} (hiện tại: {chosen_fb or 'N/A'})."
                        )
                        return False

                    while not self._stopped:
                        while self._paused and not self._stopped:
                            self.worker_status_signal.emit(worker_id, "Đang tạm dừng")
                            time.sleep(1.0)
                        if self._stopped:
                            for rem_job in reversed(in_flight):
                                _requeue_job(rem_job)
                            in_flight.clear()
                            break

                        # Phase 1: Continuously top up up to pipeline_limit (default 5 prompts)
                        abort_account = False
                        while len(in_flight) < pipeline_limit and not self._stopped and not self._paused:
                            item = None
                            with queue_lock:
                                if work_queue:
                                    item = work_queue.pop(0)
                            if item is None:
                                break

                            prompt_id, prompt_text, image_path, retries = item
                            final_prompt = compose_veo_prompt(prompt_text, self.settings.style_suffix)
                            self.worker_status_signal.emit(
                                worker_id,
                                f"Gửi Prompt #{prompt_id:04d} ({len(in_flight) + 1}/{pipeline_limit})...",
                            )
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
                                    applied_dash = apply_flow_settings(
                                        driver,
                                        account_settings,
                                        log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                                    )
                                    if isinstance(applied_dash, dict) and applied_dash.get("model"):
                                        lower_priority_verified = is_lower_priority_veo_model(
                                            str(applied_dash.get("model") or "")
                                        )

                                if image_path is not None and account_settings.mode == "frames":
                                    attach_flow_reference_image(
                                        driver,
                                        image_path,
                                        log_cb=lambda m: self.log_signal.emit(f"[{tag}]: {m}"),
                                    )

                                if not fill_flow_prompt(driver, final_prompt):
                                    raise RuntimeError("Không thể điền prompt vào ô nhập Google Flow.")
                                time.sleep(0.35)

                                if not submit_flow_prompt(driver):
                                    raise RuntimeError("Không bấm được nút Tạo/Gửi prompt trên Google Flow.")
                                composer_cleared = bool(_wait_composer_cleared(driver, timeout=2.5))

                                err_kind, err_msg = check_flow_page_errors(driver, known_failed_cards=known_failed_cards)
                                if err_kind == "queue_full":
                                    with queue_lock:
                                        work_queue.insert(0, (prompt_id, prompt_text, image_path, retries))
                                    self.log_signal.emit(
                                        f"ℹ [{tag}]: Flow đang đầy hàng đợi song song ({len(in_flight)} prompt), "
                                        f"chờ 1 video xong rồi gửi tiếp..."
                                    )
                                    break
                                if err_kind in ("credits", "credits_dialog"):
                                    if (
                                        err_kind == "credits"
                                        and is_lower_priority_veo_model(account_settings.model)
                                        and lower_priority_verified
                                        and composer_cleared
                                    ):
                                        if not logged_zero_credit_notice:
                                            logged_zero_credit_notice = True
                                            self.log_signal.emit(
                                                f"ℹ [{tag}]: Tài khoản hết tín dụng nhưng đang chạy {account_settings.model} (0 tín dụng) — tiếp tục farm."
                                            )
                                    elif _try_fallback_to_lower_priority_model(err_msg):
                                        with queue_lock:
                                            work_queue.insert(0, (prompt_id, prompt_text, image_path, retries))
                                        continue
                                    else:
                                        raise VeoQuotaExceededError(err_msg)
                                if err_kind == "quota":
                                    raise VeoQuotaExceededError(err_msg)
                                if err_kind == "session":
                                    raise VeoSessionExpiredError(err_msg)
                                if err_kind == "policy":
                                    raise VeoPromptRejectedError(err_msg)
                                if err_kind == "unusual_activity":
                                    ok_rec = _handle_unusual_activity_recovery(
                                        err_msg,
                                        failed_submit_item=(prompt_id, prompt_text, image_path, retries),
                                    )
                                    if not ok_rec:
                                        account_ended_cleanly = False
                                        abort_account = True
                                        break
                                    continue

                                in_flight.append({
                                    "prompt_id": prompt_id,
                                    "prompt_text": prompt_text,
                                    "final_prompt": final_prompt,
                                    "image_path": image_path,
                                    "retries": retries,
                                    "expected_videos": expected_per_prompt,
                                    "saved_paths": [],
                                    "submitted_at": time.monotonic(),
                                })
                                self.worker_status_signal.emit(
                                    worker_id,
                                    f"Đang chạy {len(in_flight)}/{pipeline_limit} prompt...",
                                )
                                self.log_signal.emit(
                                    f"🚀 [{tag}] [Prompt #{prompt_id:04d}]: Đã gửi ({len(in_flight)}/{pipeline_limit} song song)"
                                )
                                time.sleep(1.2)

                            except (VeoQuotaExceededError, VeoSessionExpiredError) as acc_err:
                                current_job = {
                                    "prompt_id": prompt_id,
                                    "prompt_text": prompt_text,
                                    "final_prompt": final_prompt,
                                    "image_path": image_path,
                                    "retries": retries,
                                    "saved_paths": [],
                                }
                                for job_back in reversed([current_job, *in_flight]):
                                    _requeue_job(job_back)
                                in_flight.clear()
                                if isinstance(acc_err, VeoQuotaExceededError):
                                    self.account_status_signal.emit(acc.account_id, "quota", f"⛔ {acc_err}")
                                else:
                                    self.account_status_signal.emit(acc.account_id, "expired", f"🔴 {acc_err}")
                                self.log_signal.emit(f"🔄 [{tag}]: {acc_err} -> Chuyển sang tài khoản khác!")
                                account_ended_cleanly = False
                                abort_account = True
                                break

                            except Exception as prompt_err:
                                with stats_lock:
                                    failed_count += 1
                                    rem = max(0, total_items - (completed_count + failed_count))
                                    self.stats_signal.emit(total_items, completed_count, failed_count, rem)
                                self.log_signal.emit(f"❌ [{tag}] [Prompt #{prompt_id:04d}] Lỗi: {prompt_err}")
                                time.sleep(1.5)

                        if abort_account:
                            break
                        if not in_flight:
                            continue_check = False
                            with queue_lock:
                                continue_check = bool(work_queue)
                            if continue_check and not self._stopped:
                                continue
                            break

                        # Phase 2: Poll for ANY finished video, right-click download immediately, free slot -> Phase 1
                        last_wait_log = time.monotonic()
                        while in_flight:
                            if self._stopped:
                                for rem_job in reversed(in_flight):
                                    _requeue_job(rem_job)
                                in_flight.clear()
                                break
                            while self._paused and not self._stopped:
                                self.worker_status_signal.emit(worker_id, "Đang tạm dừng")
                                time.sleep(1.0)
                            if self._stopped:
                                continue

                            err_kind, err_msg = check_flow_page_errors(driver, known_failed_cards=known_failed_cards)
                            if err_kind in ("credits", "credits_dialog"):
                                if (
                                    err_kind == "credits"
                                    and is_lower_priority_veo_model(account_settings.model)
                                    and lower_priority_verified
                                ):
                                    if not logged_zero_credit_notice:
                                        logged_zero_credit_notice = True
                                        self.log_signal.emit(
                                            f"ℹ [{tag}]: Tài khoản hết tín dụng nhưng đang chạy {account_settings.model} (0 tín dụng) — tiếp tục farm."
                                        )
                                elif _try_fallback_to_lower_priority_model(err_msg):
                                    _harvest_unsaved_videos(re_stamp_known=False)
                                    active_gen_count = count_flow_generating_cards(driver)
                                    while len(in_flight) > active_gen_count:
                                        dropped_job = in_flight.pop()
                                        with queue_lock:
                                            work_queue.insert(
                                                0,
                                                (
                                                    dropped_job["prompt_id"],
                                                    dropped_job["prompt_text"],
                                                    dropped_job["image_path"],
                                                    int(dropped_job.get("retries") or 0),
                                                ),
                                            )
                                    break
                                else:
                                    err_kind = "quota"
                            if err_kind in ("quota", "session"):
                                for rem_job in reversed(in_flight):
                                    _requeue_job(rem_job)
                                in_flight.clear()
                                if err_kind == "quota":
                                    self.account_status_signal.emit(acc.account_id, "quota", f"⛔ {err_msg}")
                                else:
                                    self.account_status_signal.emit(acc.account_id, "expired", f"🔴 {err_msg}")
                                self.log_signal.emit(f"🔄 [{tag}]: {err_msg} -> Chuyển sang tài khoản khác!")
                                account_ended_cleanly = False
                                abort_account = True
                                break
                            if err_kind == "policy":
                                self.log_signal.emit(f"⚠ [{tag}]: {err_msg}")
                            if err_kind == "unusual_activity":
                                ok_rec = _handle_unusual_activity_recovery(err_msg, failed_submit_item=None)
                                if not ok_rec:
                                    account_ended_cleanly = False
                                    abort_account = True
                                break

                            if _harvest_unsaved_videos(re_stamp_known=False):
                                # Immediately top up the freed pipeline slot with next prompt!
                                break

                            if in_flight and (time.monotonic() - in_flight[0]["submitted_at"] >= gen_timeout):
                                expired_job = in_flight.pop(0)
                                exp_pid = expired_job["prompt_id"]
                                with stats_lock:
                                    if expired_job["saved_paths"]:
                                        completed_count += 1
                                        self.log_signal.emit(
                                            f"⚠ [{tag}] [Prompt #{exp_pid:04d}]: Hết thời gian chờ đủ biến thể, đã lưu {len(expired_job['saved_paths'])} video."
                                        )
                                    else:
                                        failed_count += 1
                                        self.log_signal.emit(
                                            f"❌ [{tag}] [Prompt #{exp_pid:04d}]: Quá thời gian chờ ({int(gen_timeout)}s) không thấy video mới."
                                        )
                                    rem = max(0, total_items - (completed_count + failed_count))
                                    self.stats_signal.emit(total_items, completed_count, failed_count, rem)
                                break

                            now = time.monotonic()
                            if now - last_wait_log >= 15.0 and in_flight:
                                last_wait_log = now
                                ids_str = ", ".join(f"#{j['prompt_id']:04d}" for j in in_flight)
                                self.log_signal.emit(
                                    f"⏳ [{tag}]: Đang chờ {len(in_flight)} prompt song song ({ids_str})..."
                                )
                            time.sleep(2.5)

                        if abort_account:
                            break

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
