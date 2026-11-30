from __future__ import annotations

import base64
import json
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from auth.local_generation import create_neutral_canvas_image
from auth.muse_cookies import (
    MUSE_COOKIE_PROFILES_DIR,
    MUSE_DEFAULT_URL,
    MuseCookieAccount,
    MuseCookieAccountStore,
    inject_cookies_to_driver,
    parse_muse_cookies,
)
from auth.muse_generation import (
    ATTACH_TEXTS,
    _click_by_text,
    _dismiss_muse_popups,
    _download_muse_video_file,
    _find,
    _get_muse_recent_text,
    _query_muse_videos,
    fill_muse_chat_prompt,
    is_muse_disconnected_text,
    is_muse_quota_exhausted,
    submit_muse_chat_prompt,
)
from auth.muse_login import create_muse_chrome_driver
from playlist_ai.providers.base import CookieExpiredError, IProvider, ProviderError
from utils.paths import CACHE_DIR


class MuseProvider(IProvider):
    """
    Provider kết nối Muse AI qua Cookie xác thực:
    - Tự động mở trình duyệt Chrome, nạp Cookie Muse AI và gửi Prompt thật vào chat.
    - Theo dõi tiến trình tạo video trực tiếp trên giao diện Muse AI.
    - Tải video .mp4 thật về máy (kiểm tra dung lượng > 10 KB).
    - Tự động phát hiện khi cookie hết hạn hoặc hết quota để kích hoạt CookieExpiredError,
      giúp UI tự động tạm dừng mà không mất danh sách đang chờ.
    """

    def __init__(
        self,
        cookie_raw: str = "",
        account_id: Optional[str] = None,
        store: Optional[MuseCookieAccountStore] = None,
        headless: bool = True,
    ):
        self._cookie_raw = cookie_raw.strip()
        self._account_id = account_id
        self._store = store or MuseCookieAccountStore()
        self.headless = headless
        self._parsed_cookies: list[dict[str, Any]] = []

        self._driver: Any = None
        self._download_dir: Optional[Path] = None
        self._profile_dir: Optional[Path] = None

        # Bộ nhớ theo dõi video xuyên suốt phiên chạy:
        # Ngăn chặn 100% việc tải lại video cũ có sẵn hoặc video của các bài trước
        self._seen_ids: set[str] = set()
        self._seen_srcs: set[str] = set()
        self._batch_started_at: float = 0.0
        self._prompt_seq: int = 0
        self._current_job_id: str = ""
        self._current_job_prompt: str = ""

        if self._cookie_raw:
            self._parsed_cookies = parse_muse_cookies(self._cookie_raw)
        elif self._account_id:
            acc = self._store.get(self._account_id)
            if acc:
                self._cookie_raw = acc.cookie_raw
                self._parsed_cookies = acc.cookies or parse_muse_cookies(acc.cookie_raw)

    @property
    def key(self) -> str:
        return "muse"

    @property
    def display_name(self) -> str:
        return "Muse AI (Cookie)"

    def close(self) -> None:
        """Đóng phiên trình duyệt Chrome khi hàng đợi kết thúc hoặc người dùng dừng tác vụ."""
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

        self._seen_ids.clear()
        self._seen_srcs.clear()
        self._batch_started_at = 0.0

    def start_batch(self, batch_started_at: float | None = None) -> None:
        """Ghi nhận mốc thời gian người dùng bấm BẮT ĐẦU TẠO VIDEO.
        Đánh dấu toàn bộ video cũ đang có sẵn trên trang Muse để không tải nhầm.
        """
        self._batch_started_at = float(batch_started_at or time.time())
        self._seen_ids.clear()
        self._seen_srcs.clear()
        if self._driver is not None:
            try:
                self._mark_dom_pre_submit(self._driver, seq=0)
            except Exception:
                pass

    def start_job(self, job_id: str, prompt: str = "") -> None:
        """Ghi nhận thông tin bài đang chạy để đối soát prompt và mốc thời gian."""
        self._current_job_id = str(job_id or "")
        self._current_job_prompt = str(prompt or "")

    def _mark_dom_pre_submit(self, driver: Any, seq: int) -> set[str]:
        """Gắn cờ pre-submit lên tất cả video và tin nhắn hiện có trên trang Muse.
        Bảo đảm 100% video xuất hiện từ trước thời điểm này sẽ bị bỏ qua.
        """
        try:
            raw_srcs = driver.execute_script("""
                window.__muse_seen_srcs = window.__muse_seen_srcs || new Set();
                window.__muse_prompt_seq = arguments[0];
                const seqStr = String(arguments[0]);

                // 1. Gắn cờ cho tất cả video, wrapper, source hiện có
                const existingVids = document.querySelectorAll(
                    '[data-hatch-video-src], [data-hatch-video-wrapper], [data-message-item="true"] video, [data-message-role] video, video'
                );
                existingVids.forEach(v => {
                    v.setAttribute('data-pre-submit-seq', seqStr);
                    v.setAttribute('data-pre-submit', 'true');
                    const vidEl = (v.tagName === 'VIDEO') ? v : v.querySelector('video');
                    const srcTag = vidEl ? vidEl.querySelector('source') : null;
                    const s = (
                        v.getAttribute('data-hatch-video-src') ||
                        (vidEl ? (vidEl.currentSrc || vidEl.src || vidEl.getAttribute('src') || '') : '') ||
                        (srcTag ? (srcTag.getAttribute('src') || srcTag.src || '') : '')
                    ).trim();
                    if (s) window.__muse_seen_srcs.add(s);
                });

                // 2. Gắn cờ cho tất cả tin nhắn chat hiện có trên trang
                const existingMsgs = document.querySelectorAll(
                    '[data-message-item="true"],[data-message-role],[data-message-group-id],[class*="message" i]'
                );
                existingMsgs.forEach(m => {
                    m.setAttribute('data-pre-submit-msg-seq', seqStr);
                    m.setAttribute('data-pre-submit-msg', 'true');
                });

                return Array.from(window.__muse_seen_srcs);
            """, seq)
            if isinstance(raw_srcs, list):
                for s in raw_srcs:
                    if s and isinstance(s, str):
                        self._seen_srcs.add(s.strip())
        except Exception:
            pass
        return self._seen_srcs

    def _anchor_submitted_prompt(self, driver: Any, seq: int) -> None:
        """Gắn mốc tin nhắn người dùng vừa gửi để mọi video hợp lệ bắt buộc phải nằm SAU mốc này."""
        try:
            driver.execute_script("""
                const seqStr = String(arguments[0]);
                const users = [...document.querySelectorAll(
                    '[data-message-role="user"],[data-role="user"],[data-author="user"],[data-testid*="user-message" i]'
                )].filter(m => m.getAttribute('data-pre-submit-msg-seq') !== seqStr);

                let target = users.length ? users[users.length - 1] : null;
                if (!target) {
                    const anyNew = [...document.querySelectorAll(
                        '[data-message-item="true"],[data-message-role],[class*="message" i]'
                    )].filter(m => m.getAttribute('data-pre-submit-msg-seq') !== seqStr);
                    if (anyNew.length) target = anyNew[0];
                }
                if (target) {
                    target.setAttribute('data-current-prompt-anchor', seqStr);
                }
            """, seq)
        except Exception:
            pass

    def _query_fresh_muse_videos(
        self,
        driver: Any,
        seq: int,
        submit_epoch_ms: int,
    ) -> list[dict[str, str]]:
        """Quét tìm video mới sinh, loại bỏ 100% video cũ dựa trên:
        1. Thuộc tính data-pre-submit (đánh dấu trước khi gửi prompt).
        2. Vị trí trong DOM: BẮT BUỘC PHẢI NẰM SAU tin nhắn prompt vừa gửi.
        3. URL/src không nằm trong danh sách đã thấy trước đó.
        4. Bỏ qua avatar, mascot, animation UI.
        """
        try:
            res = driver.execute_script("""
                window.__mavSeq = window.__mavSeq || 0;
                const seqStr = String(arguments[0]);
                const submitEpoch = arguments[1] || 0;
                const seenSrcsList = new Set(arguments[2] || []);
                const results = [];
                const seenLocal = new Set();

                // Tìm anchor tin nhắn prompt vừa gửi
                const anchor = document.querySelector(`[data-current-prompt-anchor="${seqStr}"]`) ||
                               document.querySelector('[data-current-prompt-anchor]');
                const following = (a, b) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

                // Quét tất cả các ứng viên video
                const candidates = document.querySelectorAll(
                    '[data-hatch-video-src], [data-hatch-video-wrapper], [data-message-item="true"] video, [data-message-role] video, video'
                );

                candidates.forEach(w => {
                    // Bỏ qua mascot, avatar, loading spinner, header, nav
                    if (w.closest('[data-hatch-status-sidebar-avatar], [data-hatch-avatar-layer], [data-hatch-media-owner="avatar-layer"], aside, nav, header')) {
                        return;
                    }

                    // 1. Kiểm tra cờ pre-submit: nếu phần tử hoặc container cha có cờ cũ -> BỎ QUA
                    if (w.getAttribute('data-pre-submit-seq') === seqStr || 
                        w.getAttribute('data-pre-submit') === 'true' || 
                        w.closest('[data-pre-submit="true"]') || 
                        w.closest('[data-pre-submit-msg="true"]')) {
                        return;
                    }

                    // 2. Kiểm tra vị trí trong DOM: BẮT BUỘC PHẢI NẰM SAU TIN NHẮN PROMPT
                    if (anchor) {
                        const isAfter = following(anchor, w);
                        if (!isAfter) {
                            return; // Video nằm phía trên prompt -> Là video cũ -> BỎ QUA!
                        }
                    }

                    const vidEl = (w.tagName === 'VIDEO') ? w : w.querySelector('video');
                    const srcTag = vidEl ? vidEl.querySelector('source') : null;
                    const sourceSrc = srcTag ? (srcTag.getAttribute('src') || srcTag.src || '') : '';
                    let src = (
                        w.getAttribute('data-hatch-video-src') ||
                        (vidEl ? (vidEl.currentSrc || vidEl.src || vidEl.getAttribute('src') || sourceSrc) : '') ||
                        ''
                    ).trim();

                    if (!src) {
                        const aLink = w.querySelector('a[href*=".mp4"], a[download]') ||
                                      w.parentElement?.querySelector('a[href*=".mp4"], a[download]');
                        if (aLink) src = (aLink.getAttribute('href') || aLink.href || '').trim();
                    }

                    if (!src) return;

                    // 3. Kiểm tra danh sách đã thấy
                    if (seenSrcsList.has(src) || (window.__muse_seen_srcs && window.__muse_seen_srcs.has(src))) {
                        return;
                    }

                    // 4. Bỏ qua ảnh hoặc thumbnail giả lập video
                    if (/^data:image[/]/i.test(src) || /^https?:.*\\.(png|jpe?g|webp|gif)(?:[?#]|$)/i.test(src)) {
                        return;
                    }

                    // 5. Kích thước tối thiểu
                    const r = w.getBoundingClientRect ? w.getBoundingClientRect() : null;
                    if (r && r.width > 0 && r.height > 0 && (r.width < 120 || r.height < 120)) {
                        return;
                    }

                    let mavId = w.dataset.mavId || (vidEl ? vidEl.dataset.mavId : '');
                    if (!mavId) {
                        mavId = String(++window.__mavSeq);
                        w.dataset.mavId = mavId;
                        if (vidEl) vidEl.dataset.mavId = mavId;
                    }

                    if (seenLocal.has(src) || seenLocal.has(mavId)) return;
                    seenLocal.add(src);
                    seenLocal.add(mavId);

                    const label = (w.getAttribute('aria-label') || (vidEl ? vidEl.getAttribute('aria-label') : '') || '').trim();
                    const m = label.match(/[^\\s/\\\\]+\\.(mp4|webm|mov)/i);
                    const poster = (
                        w.getAttribute('data-hatch-video-poster') ||
                        (vidEl ? (vidEl.getAttribute('poster') || '') : '') ||
                        ''
                    ).split('?')[0];

                    const msg = w.closest('[data-message-item="true"],[data-message-role],[data-message-group-id],[class*="message" i]') || w.parentElement;
                    const userMsg = msg ? (msg.previousElementSibling?.innerText || '') : '';
                    const txt = (userMsg + ' ' + (msg ? (msg.innerText || '') : '')).slice(0, 2500);

                    results.push({
                        id: mavId,
                        src: src,
                        name: m ? m[0] : '',
                        label: label,
                        text: txt,
                        poster: poster,
                        after_anchor: anchor ? 'true' : 'no_anchor'
                    });
                });

                return results;
            """, seq, submit_epoch_ms, list(self._seen_srcs))
            if isinstance(res, list):
                return res
        except Exception:
            pass

        # Fallback nếu execute_script lỗi hoặc chạy trong mock test
        all_vids = _query_muse_videos(driver)
        if isinstance(all_vids, list):
            return [
                v for v in all_vids
                if isinstance(v, dict)
                and v.get("src")
                and v.get("id") not in self._seen_ids
                and v.get("src") not in self._seen_srcs
            ]
        return []

    def update_cookie(self, new_cookie_raw: str) -> None:
        """Cập nhật cookie mới khi cookie cũ hết hạn."""
        self._cookie_raw = new_cookie_raw.strip()
        self._parsed_cookies = parse_muse_cookies(self._cookie_raw)
        if self._account_id:
            acc = self._store.get(self._account_id)
            if acc:
                acc.cookie_raw = self._cookie_raw
                acc.cookies = self._parsed_cookies
                acc.status = "active"
                acc.status_message = "Đã cập nhật cookie mới"
                self._store.save(acc)

        # Nếu đang có session browser mở, nạp ngay cookie mới vào
        if self._driver is not None and self._parsed_cookies:
            try:
                inject_cookies_to_driver(self._driver, self._parsed_cookies, target_url=MUSE_DEFAULT_URL)
            except Exception:
                self.close()

    def check_health(self) -> tuple[bool, str]:
        """Kiểm tra xem cookie có hợp lệ hay không."""
        if not self._cookie_raw and not self._parsed_cookies:
            return False, "Chưa nhập Cookie Muse AI. Hãy dán cookie để tiếp tục."

        if not self._parsed_cookies:
            return False, "Định dạng cookie không hợp lệ. Hãy copy lại từ Cookie-Editor (JSON hoặc Header)."

        cookie_names = {str(c.get("name") or "").lower() for c in self._parsed_cookies}
        session_indicators = {"session", "token", "auth", "jwt", "sid", "connect.sid", "remember", "__session"}
        has_session = any(any(ind in name for ind in session_indicators) for name in cookie_names)

        if not has_session and len(self._parsed_cookies) < 2:
            return False, "Cookie thiếu thông tin phiên đăng nhập (session/token). Hãy xuất lại cookie đầy đủ."

        return True, f"Cookie hợp lệ ({len(self._parsed_cookies)} cookie keys)"

    def _ensure_driver(
        self,
        progress: Optional[Callable[[int, str], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> Any:
        """Đảm bảo có phiên Chrome WebDriver đang chạy với Cookie Muse đã nạp."""
        if self._driver is not None:
            try:
                _ = self._driver.current_window_handle
                return self._driver
            except Exception:
                self.close()

        if cancelled and cancelled():
            raise ProviderError("Tác vụ đã bị dừng bởi người dùng.")

        if progress:
            progress(5, "Đang khởi động trình duyệt Chrome cho Muse AI...")

        profile_dir = MUSE_COOKIE_PROFILES_DIR / "playlist_muse"
        profile_dir.mkdir(parents=True, exist_ok=True)
        self._profile_dir = profile_dir

        download_dir = CACHE_DIR / "MuseDownloads" / f"playlist_{int(time.time())}"
        download_dir.mkdir(parents=True, exist_ok=True)
        self._download_dir = download_dir

        try:
            driver = create_muse_chrome_driver(profile_dir, download_dir=download_dir, headless=self.headless)
            driver.set_page_load_timeout(35)
        except Exception as exc:
            raise ProviderError(f"Không thể mở Chrome cho Muse AI: {exc}") from exc

        try:
            if progress:
                progress(10, "Đang nạp Cookie Muse AI vào trình duyệt...")
            inject_cookies_to_driver(driver, self._parsed_cookies, target_url=MUSE_DEFAULT_URL)
            time.sleep(2.5)
            _dismiss_muse_popups(driver)

            # Kiểm tra trạng thái đăng nhập
            init_text = _get_muse_recent_text(driver)
            if is_muse_disconnected_text(init_text):
                driver.refresh()
                time.sleep(3.0)
                _dismiss_muse_popups(driver)
                init_text = _get_muse_recent_text(driver)
                if is_muse_disconnected_text(init_text):
                    raise CookieExpiredError("Muse báo 'Đã ngắt kết nối'. Vui lòng dán cookie mới để kết nối lại.")

            if any(b in init_text.lower() for b in ("account suspended", "bị tạm khóa", "tài khoản bị khóa", "account blocked")):
                raise CookieExpiredError("Tài khoản Muse đã bị khóa hoặc chặn.")

            self._driver = driver
            return self._driver
        except CookieExpiredError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise ProviderError(f"Lỗi khởi tạo phiên Muse AI: {exc}") from exc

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
        """Bước 1: Chuẩn bị ảnh nguồn tĩnh nếu cần."""
        ok, msg = self.check_health()
        if not ok:
            raise CookieExpiredError(msg)

        if progress:
            progress(20, "Đang chuẩn bị phiên làm việc Muse AI...")

        if cache_path is None:
            cache_dir = CACHE_DIR / "playlist_t2i"
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_path = cache_dir / f"muse_init_{int(time.time() * 1000)}.png"
        else:
            cache_path = Path(cache_path).resolve()
            cache_path.parent.mkdir(parents=True, exist_ok=True)

        if not cache_path.is_file():
            create_neutral_canvas_image(width, height, cache_path)

        if progress:
            progress(100, "Đã sẵn sàng tạo video với Muse.")

        return cache_path

    def _upload_image(self, driver: Any, source: Path) -> bool:
        """Tải ảnh tham chiếu / thumbnail lên Muse AI."""
        resolved = Path(source).resolve()
        if not resolved.is_file() or resolved.stat().st_size <= 0:
            return False

        inputs = _find(driver, "css selector", "input[type='file']")
        if not inputs:
            _click_by_text(driver, ATTACH_TEXTS)
            time.sleep(1.0)
            inputs = _find(driver, "css selector", "input[type='file']")

        for field in reversed(inputs):
            try:
                accept = str(field.get_attribute("accept") or "").casefold()
                if accept and "image" not in accept and not any(ext in accept for ext in (".png", ".jpg", ".jpeg", ".webp")):
                    continue
                field.send_keys(str(resolved))
                time.sleep(2.0)
                return True
            except Exception:
                continue
        return False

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
        """
        Bước 2: Gửi prompt lên Muse AI qua trình duyệt Chrome có Cookie,
        theo dõi tạo video và tải file .mp4 thật về máy.
        Đảm bảo chỉ chấp nhận video xuất hiện SAU mốc thời gian bấm gửi prompt,
        loại bỏ hoàn toàn video cũ để không làm lệch video so với thumbnail.
        """
        ok, msg = self.check_health()
        if not ok:
            raise CookieExpiredError(msg)

        final_dest = Path(output_path).resolve() if output_path else Path(tempfile.mktemp(prefix="muse_out_", suffix=".mp4", dir=CACHE_DIR))
        final_dest.parent.mkdir(parents=True, exist_ok=True)

        driver = self._ensure_driver(progress=progress, cancelled=cancelled)

        if cancelled and cancelled():
            raise ProviderError("Tác vụ đã bị dừng bởi người dùng.")

        _dismiss_muse_popups(driver)

        # 1. Ghi nhận sequence và đánh dấu toàn bộ video/tin nhắn hiện có là 'cũ' (pre-submit)
        self._prompt_seq += 1
        seq = self._prompt_seq
        self._mark_dom_pre_submit(driver, seq)

        # Đưa các video đã có sẵn trên trang vào danh sách đã thấy
        try:
            baseline_vids = _query_muse_videos(driver)
            if isinstance(baseline_vids, list):
                for v in baseline_vids:
                    if isinstance(v, dict):
                        if v.get("id"):
                            self._seen_ids.add(str(v["id"]))
                        if v.get("src"):
                            self._seen_srcs.add(str(v["src"]))
        except Exception:
            pass

        # 2. Nếu có ảnh tham chiếu (thumbnail), tải lên Muse trước
        if image_path and Path(image_path).is_file() and Path(image_path).stat().st_size > 0:
            if progress:
                progress(15, f"Đang tải ảnh '{Path(image_path).name}' lên Muse AI...")
            self._upload_image(driver, Path(image_path))
            time.sleep(2.0)

        # 3. Điền prompt vào ô chat Muse
        if progress:
            progress(20, f"Đang gửi prompt lên Muse AI...")

        filled = fill_muse_chat_prompt(driver, prompt)
        if not filled:
            # Thử refresh nếu trang bị mất kết nối
            if is_muse_disconnected_text(_get_muse_recent_text(driver)):
                driver.refresh()
                time.sleep(3.0)
                _dismiss_muse_popups(driver)
                self._mark_dom_pre_submit(driver, seq)
                filled = fill_muse_chat_prompt(driver, prompt)
            if not filled:
                raise ProviderError("Không thể điền prompt vào ô chat Muse AI.")

        time.sleep(1.5)

        # 4. Ghi nhận mốc thời gian ngay trước lúc bấm Gửi prompt
        submit_start_mono = time.monotonic()
        submit_start_epoch_ms = int(time.time() * 1000)

        if progress:
            progress(25, "Đang gửi yêu cầu tạo video tới Muse AI...")

        submitted = submit_muse_chat_prompt(driver)
        time.sleep(2.0)

        # Gắn mốc (anchor) tin nhắn người dùng vừa gửi để chỉ nhận video nằm SAU tin nhắn này
        self._anchor_submitted_prompt(driver, seq)

        # Kiểm tra xem có thông báo lỗi hạn mức hoặc tài khoản không
        post_text = _get_muse_recent_text(driver)
        if is_muse_quota_exhausted(post_text):
            raise CookieExpiredError("Tài khoản Muse đã hết lượt tạo video (quota/credit). Hãy dán cookie tài khoản khác.")

        if is_muse_disconnected_text(post_text):
            raise CookieExpiredError("Muse đã ngắt kết nối phiên làm việc. Hãy dán cookie mới để tiếp tục.")

        if any(b in post_text.lower() for b in ("account suspended", "bị tạm khóa", "tài khoản bị khóa", "account blocked")):
            raise CookieExpiredError("Tài khoản Muse đã bị khóa hoặc chặn.")

        # 5. Theo dõi và chờ video hoàn thành (tối đa 360 giây / 6 phút)
        start_wait = time.monotonic()
        timeout_seconds = 360.0
        target_vid: Optional[dict[str, str]] = None

        while time.monotonic() - start_wait < timeout_seconds:
            if cancelled and cancelled():
                raise ProviderError("Tác vụ đã bị dừng bởi người dùng.")

            elapsed = time.monotonic() - start_wait
            pct = min(88, int(25 + (elapsed / 120.0) * 63))
            if progress:
                progress(pct, f"Muse AI đang tạo video ({int(elapsed)}s)...")

            _dismiss_muse_popups(driver)

            # Cuộn nhẹ để DOM cập nhật video mới
            try:
                driver.execute_script("""
                    window.scrollTo(0, document.body.scrollHeight);
                    const w = [...document.querySelectorAll('[data-hatch-video-wrapper],[data-hatch-video-src],video')].pop();
                    if (w) w.scrollIntoView({block: 'center'});
                """)
            except Exception:
                pass

            poll_text = _get_muse_recent_text(driver)
            if is_muse_disconnected_text(poll_text):
                raise CookieExpiredError("Muse báo 'Đã ngắt kết nối'. Vui lòng dán cookie mới.")
            if any(b in poll_text.lower() for b in ("account suspended", "bị tạm khóa", "tài khoản bị khóa", "account blocked")):
                raise CookieExpiredError("Tài khoản Muse đã bị khóa hoặc chặn.")

            # Quét tìm video mới sinh (loại bỏ hoàn toàn video cũ)
            fresh_vids = self._query_fresh_muse_videos(driver, seq, submit_start_epoch_ms)

            # Lọc lại để chắc chắn không trùng với video đã thấy/đã tải từ trước
            valid_fresh = [
                v for v in fresh_vids
                if v.get("src")
                and v.get("id") not in self._seen_ids
                and v.get("src") not in self._seen_srcs
            ]

            if valid_fresh:
                target_vid = valid_fresh[-1]
                break

            time.sleep(2.0)

        if not target_vid:
            raise ProviderError(f"Hết thời gian chờ Muse AI tạo video (quá {int(timeout_seconds)}s).")

        # 6. Tải file video hoàn thiện về máy
        if progress:
            progress(90, "Muse AI đã hoàn thành video. Đang tải về máy...")

        download_ok = _download_muse_video_file(driver, target_vid, final_dest, self._download_dir)

        # Fallback kiểm tra download folder nếu browser tải về bằng Native Chrome download
        if not download_ok or not final_dest.exists() or final_dest.stat().st_size <= 10240:
            if self._download_dir and self._download_dir.exists():
                st = time.monotonic()
                while time.monotonic() - st < 20.0:
                    candidates = [
                        f for f in self._download_dir.iterdir()
                        if f.is_file() and not f.name.endswith((".crdownload", ".tmp")) and f.stat().st_size > 10240
                    ]
                    if candidates:
                        candidates.sort(key=lambda x: x.stat().st_mtime, reverse=True)
                        shutil.move(str(candidates[0]), str(final_dest))
                        download_ok = True
                        break
                    time.sleep(1.0)

        if not (final_dest.exists() and final_dest.stat().st_size > 10240):
            raise ProviderError("Không thể tải file video từ Muse AI về máy.")

        # Đánh dấu đã thấy video này để không bao giờ nhầm với bài tiếp theo
        if target_vid.get("id"):
            self._seen_ids.add(target_vid["id"])
        if target_vid.get("src"):
            self._seen_srcs.add(target_vid["src"])
        try:
            driver.execute_script("if(window.__muse_seen_srcs) window.__muse_seen_srcs.add(arguments[0]);", target_vid.get("src", ""))
        except Exception:
            pass

        if progress:
            progress(100, f"Hoàn tất tải video Muse ({final_dest.stat().st_size // 1024} KB).")

        return final_dest
