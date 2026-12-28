from __future__ import annotations

import json
import math
import re
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from PySide6.QtGui import QImage

from playlist_ai.core.file_namer import sanitize_title_for_filename
from utils.net_ssl import robust_urlopen


DEFAULT_MASTER_VISUALIZER_PROMPT = (
    "Animate the provided music playlist thumbnail into a beautiful, professional cinematic music visualizer video. "
    "Use the original image as the exact visual reference, preserving the singer's identity, facial features, pose, "
    "clothing, background composition, colors, playlist title, artist name, and all existing text exactly as shown. "
    "Keep every text element sharp, readable, correctly spelled, and in its original position throughout the entire video.\n\n"
    "CAMERA: 100% locked static camera, absolutely no zoom in or zoom out, no camera movement, no composition changes.\n\n"
    "AUDIO SPECTRUM / MUSIC EQUALIZER: Animate the existing audio spectrum or equalizer with gentle, smooth rhythmic movements. "
    "If no equalizer exists, add a small, elegant music equalizer along the bottom edge, matching the thumbnail's color palette. "
    "The bars softly rise and fall in a smooth, closed repeating cycle, without covering the singer, title, or playlist text.\n\n"
    "LIGHTING: Subtle cinematic glow and brightness pulses, gently increasing and decreasing in a smooth, closed repeating cycle. "
    "Preserve the original colors and lighting style.\n\n"
    "PERFECT SEAMLESS LOOP: The first frame and final frame must be visually identical. All light pulses and equalizer movements "
    "must return precisely to their original starting states at the final frame, creating a smooth, seamless infinite loop.\n\n"
    "High-quality cinematic music visualizer, clean professional details, original 16:9 composition, no duration badge, no watermark."
)

YOUTUBE_SEARCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
}


_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
_VIDEO_RENDERER_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,16}")
_SOURCE_ID_SUFFIX = re.compile(
    r"\[([A-Za-z0-9_-]{11})\]\s*(?:\.(?:mp3|wav|m4a|flac|ogg|aac|opus|mp4|m4v|mkv|mov|webm))?\s*$",
    re.I,
)
_MEDIA_EXT_SUFFIX = re.compile(r"\.(?:mp3|wav|m4a|flac|ogg|aac|opus|mp4|m4v|mkv|mov|webm)\s*$", re.I)
_KEYCAP_EMOJI_RE = re.compile(r"[0-9#*]\ufe0f?\u20e3")
_TAG_SEQUENCE_RE = re.compile(r"[\U0001f3f3\U0001f3f4]\ufe0f?[\U000e0020-\U000e007f]+")
_ZERO_WIDTH_CHARS = frozenset((0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF))
_DURATION_TEXT_RE = re.compile(r"^\d+(?::[0-5]\d){1,2}$")
_SKIP_SEARCH_KEYS = frozenset({
    "adSlotRenderer",
    "adPlacements",
    "inFeedAdLayoutRenderer",
    "promotedSparklesWebRenderer",
    "reelShelfRenderer",
    "shortsLockupViewModel",
})
_UNAVAILABLE_REASON_MARKERS = (
    "private",
    "riêng tư",
    "unavailable",
    "không có sẵn",
    "removed",
    "đã bị xóa",
    "terminated",
    "copyright",
    "bản quyền",
    "members-only",
    "hội viên",
    "age",
    "độ tuổi",
)


def strip_search_icons(text: str) -> str:
    """Strip emojis/icons/pictographs while preserving all letters, marks, digits, and word punctuation."""
    raw = str(text or "")
    if not raw:
        return ""
    raw = _KEYCAP_EMOJI_RE.sub(" ", raw)
    raw = _TAG_SEQUENCE_RE.sub(" ", raw)
    out: List[str] = []
    for ch in raw:
        cp = ord(ch)
        if (
            cp in _ZERO_WIDTH_CHARS
            or 0xFE00 <= cp <= 0xFE0F
            or 0xE0100 <= cp <= 0xE01EF
            or 0xE0020 <= cp <= 0xE007F
            or 0x1F3FB <= cp <= 0x1F3FF
        ):
            continue
        cat = unicodedata.category(ch)
        if (
            cat in {"So", "Me", "Cc", "Cs"}
            or 0x2190 <= cp <= 0x21FF
            or 0x2300 <= cp <= 0x23FF
            or 0x2460 <= cp <= 0x24FF
            or 0x25A0 <= cp <= 0x27BF
            or 0x27F0 <= cp <= 0x27FF
            or 0x2900 <= cp <= 0x297F
            or 0x2B00 <= cp <= 0x2BFF
            or 0xE000 <= cp <= 0xF8FF
            or 0xF0000 <= cp <= 0x10FFFF
        ):
            out.append(" ")
            continue
        out.append(ch)
    return re.sub(r"\s+", " ", "".join(out)).strip()


def extract_reference_video_id(title: str) -> str:
    """Extract an 11-char YouTube ID from a trailing `[video_id]` filename/title suffix."""
    raw = str(title or "").strip()
    match = _SOURCE_ID_SUFFIX.search(raw)
    if not match:
        match = _SOURCE_ID_SUFFIX.search(strip_search_icons(raw))
    return match.group(1) if match else ""


def clean_youtube_search_query(query: str) -> str:
    """Strip trailing `[YouTube ID]` markers, media extensions, and emojis/icons before searching YouTube."""
    raw = str(query or "").strip()
    text = _SOURCE_ID_SUFFIX.sub("", raw).strip()
    text = strip_search_icons(text)
    text = _SOURCE_ID_SUFFIX.sub("", text).strip()
    text = _MEDIA_EXT_SUFFIX.sub("", text).strip()
    return strip_search_icons(text)


def positive_seconds(value: Any) -> Optional[float]:
    """Return finite strictly-positive seconds as a float, or None."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        seconds = float(value)
        return seconds if math.isfinite(seconds) and seconds > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_duration_text(text: str) -> Optional[float]:
    cleaned = str(text or "").strip()
    if not _DURATION_TEXT_RE.fullmatch(cleaned):
        return None
    total = 0
    for part in cleaned.split(":"):
        total = total * 60 + int(part)
    return positive_seconds(total)


def _lockup_duration_text(value: Any) -> str:
    if isinstance(value, dict):
        badge = value.get("thumbnailBadgeViewModel")
        if isinstance(badge, dict):
            text = str(badge.get("text") or "").strip()
            if _DURATION_TEXT_RE.fullmatch(text):
                return text
        for child in value.values():
            if isinstance(child, (dict, list)):
                found = _lockup_duration_text(child)
                if found:
                    return found
    elif isinstance(value, list):
        for child in value:
            found = _lockup_duration_text(child)
            if found:
                return found
    return ""


def parse_search_result_duration(renderer: Dict[str, Any]) -> Optional[float]:
    """Extract duration in seconds from a YouTube search `videoRenderer` dict."""
    if not isinstance(renderer, dict):
        return None
    seconds = positive_seconds(renderer.get("lengthSeconds"))
    if seconds is not None:
        return seconds
    text = renderer.get("lengthText") or {}
    if isinstance(text, dict):
        text = text.get("simpleText") or "".join(
            str(item.get("text") or "") for item in (text.get("runs") or []) if isinstance(item, dict)
        )
    return _parse_duration_text(str(text))


def iter_youtube_search_candidates(data: Any) -> Iterator[Dict[str, Any]]:
    """Yield ordinary YouTube video search candidates in display order, skipping ads/Shorts/playlists."""
    if isinstance(data, dict):
        if "videoRenderer" in data:
            renderer = data["videoRenderer"]
            if isinstance(renderer, dict):
                vid_id = str(renderer.get("videoId") or "").strip()
                if _VIDEO_RENDERER_ID_RE.fullmatch(vid_id):
                    title_obj = renderer.get("title") or {}
                    runs = title_obj.get("runs") if isinstance(title_obj, dict) else []
                    title_txt = (
                        "".join(str(r.get("text") or "") for r in (runs or []) if isinstance(r, dict))
                        or str((title_obj.get("simpleText") if isinstance(title_obj, dict) else "") or "")
                    ).strip()
                    thumbs = [
                        str(t.get("url")).strip()
                        for t in ((renderer.get("thumbnail") or {}).get("thumbnails") or [])
                        if isinstance(t, dict) and t.get("url")
                    ]
                    yield {
                        "video_id": vid_id,
                        "title": title_txt,
                        "thumbnails": thumbs,
                        "duration_seconds": parse_search_result_duration(renderer),
                    }
            return

        if "lockupViewModel" in data:
            lockup = data["lockupViewModel"]
            if isinstance(lockup, dict):
                content_type = str(lockup.get("contentType") or "").upper()
                if content_type and content_type != "LOCKUP_CONTENT_TYPE_VIDEO":
                    return
                content_image = lockup.get("contentImage")
                if isinstance(content_image, dict) and "collectionThumbnailViewModel" in content_image:
                    return
                watch = (
                    (((lockup.get("rendererContext") or {}).get("commandContext") or {}).get("onTap") or {})
                    .get("innertubeCommand", {})
                    .get("watchEndpoint")
                    or {}
                )
                if not content_type and isinstance(watch, dict) and watch.get("playlistId"):
                    return
                vid_id = str(lockup.get("contentId") or (watch.get("videoId") if isinstance(watch, dict) else "") or "").strip()
                if _VIDEO_ID_RE.fullmatch(vid_id):
                    dur_text = _lockup_duration_text(content_image)
                    dur_sec = _parse_duration_text(dur_text) if dur_text else None
                    title_txt = str(
                        (((lockup.get("metadata") or {}).get("lockupMetadataViewModel") or {}).get("title") or {}).get("content")
                        or ""
                    ).strip()
                    sources = (
                        ((content_image or {}).get("thumbnailViewModel") or {}).get("image") or {}
                    ).get("sources") or [] if isinstance(content_image, dict) else []
                    thumbs = [
                        str(s.get("url")).strip()
                        for s in sources
                        if isinstance(s, dict) and s.get("url")
                    ]
                    yield {
                        "video_id": vid_id,
                        "title": title_txt,
                        "thumbnails": thumbs,
                        "duration_seconds": dur_sec,
                    }
            return

        for key, child in data.items():
            if key not in _SKIP_SEARCH_KEYS:
                yield from iter_youtube_search_candidates(child)
    elif isinstance(data, list):
        for child in data:
            yield from iter_youtube_search_candidates(child)


def _extract_assigned_json(html: str, var_name: str) -> Optional[Dict[str, Any]]:
    """Decode a JSON object assigned to `var_name` inside an inline YouTube `<script>` block."""
    if not html:
        return None
    pattern = re.compile(rf"(?:\b{re.escape(var_name)}|\[['\"]{re.escape(var_name)}['\"]\])\s*=\s*(?=\{{)")
    decoder = json.JSONDecoder()
    for match in pattern.finditer(html):
        try:
            obj, _ = decoder.raw_decode(html, match.end())
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return None


def _fetch_html(url: str, timeout: int = 12) -> Optional[str]:
    req = urllib.request.Request(url, headers=YOUTUBE_SEARCH_HEADERS)
    try:
        with robust_urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="ignore")
    except Exception:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="ignore")
        except Exception:
            return None


def _fetch_youtube_video_details_status(
    video_id: str,
    timeout: int = 12,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Fetch `/watch?v=<video_id>` player metadata and classify status (`ok`, `unavailable`, `fetch_error`)."""
    vid = str(video_id or "").strip()
    if not _VIDEO_ID_RE.fullmatch(vid):
        return "unavailable", None

    html = _fetch_html(f"https://www.youtube.com/watch?v={urllib.parse.quote(vid)}", timeout=timeout)
    if html is None:
        return "fetch_error", None

    player = _extract_assigned_json(html, "ytInitialPlayerResponse")
    if not isinstance(player, dict):
        return "fetch_error", None

    playability = player.get("playabilityStatus") or {}
    status = str(playability.get("status") or "").upper()
    if status in {"ERROR", "UNPLAYABLE"}:
        return "unavailable", None
    if status == "LOGIN_REQUIRED":
        reason = str(playability.get("reason") or "").strip()
        if not reason and isinstance(playability.get("messages"), list):
            reason = " ".join(str(m).strip() for m in playability["messages"] if str(m).strip())
        reason_low = reason.casefold()
        if any(marker in reason_low for marker in _UNAVAILABLE_REASON_MARKERS):
            return "unavailable", None
        return "fetch_error", None

    details = player.get("videoDetails") or {}
    if str(details.get("videoId") or "") != vid:
        return "unavailable", None

    raw_thumbs = [
        t
        for t in ((details.get("thumbnail") or {}).get("thumbnails") or [])
        if isinstance(t, dict) and t.get("url")
    ]
    raw_thumbs.sort(key=lambda t: int(t.get("width") or 0), reverse=True)
    thumbs = [str(t["url"]).strip() for t in raw_thumbs]

    return "ok", {
        "video_id": vid,
        "title": str(details.get("title") or "").strip(),
        "thumbnails": thumbs,
        "duration_seconds": positive_seconds(details.get("lengthSeconds")),
    }


def fetch_youtube_video_details(video_id: str, timeout: int = 12) -> Optional[Dict[str, Any]]:
    """Verify and read YouTube watch-page metadata (`title`, `thumbnails`, `duration_seconds`) by ID."""
    status, info = _fetch_youtube_video_details_status(video_id, timeout=timeout)
    return info if status == "ok" else None


def search_youtube_first_video(
    query: str,
    timeout: int = 12,
    *,
    source_title: str = "",
    duration_seconds: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """
    Tìm kiếm video YouTube tham chiếu theo thứ tự ưu tiên giống TV Auto SEO:
    1. Tìm trực tiếp theo `[YouTube ID]` trong tên file / tên bài hát trước.
    2. Nếu không có ID (hoặc ID không khả dụng), tìm theo tên bài hát và chọn video khớp thời lượng bài nhạc (< 2 giây).
    3. Nếu không khớp theo 2 tiêu chí trên, lấy video hợp lệ đầu tiên trong kết quả tìm kiếm.
    """
    preferred_id = extract_reference_video_id(source_title) or extract_reference_video_id(query)
    fallback_stem_clean = clean_youtube_search_query(re.sub(r"^\s*\d+[\s._\-–—]+\s*", "", str(source_title or "")))
    clean_query = clean_youtube_search_query(query) or fallback_stem_clean
    target = positive_seconds(duration_seconds)

    watch_cache: Dict[str, Tuple[str, Optional[Dict[str, Any]]]] = {}

    def read_watch(vid_id: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        if vid_id not in watch_cache:
            watch_cache[vid_id] = _fetch_youtube_video_details_status(vid_id, timeout=timeout)
        return watch_cache[vid_id]

    def build_result(
        cand: Dict[str, Any],
        *,
        method: str,
        label: str,
        resolved_sec: Optional[float] = None,
    ) -> Dict[str, Any]:
        sec = resolved_sec if resolved_sec is not None else cand.get("duration_seconds")
        delta = abs(sec - target) if (sec is not None and target is not None) else None
        return {
            "video_id": cand["video_id"],
            "title": str(cand.get("title") or clean_query or cand["video_id"]),
            "thumbnails": list(cand.get("thumbnails") or []),
            "duration_seconds": sec,
            "duration_delta_seconds": delta,
            "selection": method,
            "selection_label": label,
        }

    # Priority 1: Direct YouTube ID embedded in source filename / query
    if preferred_id:
        st, found_by_id = read_watch(preferred_id)
        if st == "ok" and found_by_id:
            return build_result(
                found_by_id,
                method="id",
                label=f"ID cuối tên: {preferred_id}",
                resolved_sec=found_by_id.get("duration_seconds"),
            )

    if not clean_query:
        return None

    search_url = f"https://www.youtube.com/results?search_query={urllib.parse.quote(clean_query)}"
    html = _fetch_html(search_url, timeout=timeout)
    if not html:
        return None

    candidates: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    data = _extract_assigned_json(html, "ytInitialData")
    if data is not None:
        for cand in iter_youtube_search_candidates(data):
            vid_id = cand["video_id"]
            if vid_id not in seen_ids:
                seen_ids.add(vid_id)
                candidates.append(cand)

    if candidates:
        # Priority 2: Match track duration within strictly < 2 seconds
        if target is not None:
            badge_matches = [
                c
                for c in candidates
                if c.get("duration_seconds") is not None and abs(c["duration_seconds"] - target) < 2.0
            ]
            badge_matches.sort(key=lambda c: abs(c["duration_seconds"] - target))
            missing_badge = [c for c in candidates if c.get("duration_seconds") is None][:5]

            for cand in badge_matches:
                st, watched = read_watch(cand["video_id"])
                if st == "unavailable":
                    continue
                if st == "ok" and watched:
                    exact_sec = watched.get("duration_seconds")
                    if exact_sec is not None:
                        if abs(exact_sec - target) >= 2.0:
                            continue
                        merged = {
                            **cand,
                            "title": watched.get("title") or cand.get("title"),
                            "thumbnails": watched.get("thumbnails") or cand.get("thumbnails") or [],
                        }
                        delta = abs(exact_sec - target)
                        return build_result(
                            merged,
                            method="duration",
                            label=f"Khớp thời lượng (lệch {delta:.2f}s)",
                            resolved_sec=exact_sec,
                        )
                # Search badge matched <2s and watch page had no concrete player response
                badge_sec = float(cand["duration_seconds"])
                delta = abs(badge_sec - target)
                return build_result(
                    cand,
                    method="duration",
                    label=f"Khớp thời lượng (lệch {delta:.2f}s)",
                    resolved_sec=badge_sec,
                )

            for cand in missing_badge:
                st, watched = read_watch(cand["video_id"])
                if st != "ok" or not watched:
                    continue
                exact_sec = watched.get("duration_seconds")
                if exact_sec is not None and abs(exact_sec - target) < 2.0:
                    merged = {
                        **cand,
                        "title": watched.get("title") or cand.get("title"),
                        "thumbnails": watched.get("thumbnails") or cand.get("thumbnails") or [],
                    }
                    delta = abs(exact_sec - target)
                    return build_result(
                        merged,
                        method="duration",
                        label=f"Khớp thời lượng (lệch {delta:.2f}s)",
                        resolved_sec=exact_sec,
                    )

        # Priority 3: First available ordinary video in search results (check up to 5)
        max_fallback_reads = 5
        fallback_checks = 0
        for rank, cand in enumerate(candidates):
            vid_id = cand["video_id"]
            if vid_id not in watch_cache:
                if fallback_checks >= max_fallback_reads:
                    break
                fallback_checks += 1
            st, watched = read_watch(vid_id)
            if st == "unavailable":
                continue
            label = (
                "Kết quả tìm kiếm đầu tiên"
                if rank == 0
                else f"Kết quả tìm kiếm khả dụng đầu tiên (#{rank + 1})"
            )
            if st == "ok" and watched:
                merged = {
                    **cand,
                    "title": watched.get("title") or cand.get("title"),
                    "thumbnails": watched.get("thumbnails") or cand.get("thumbnails") or [],
                }
                return build_result(
                    merged,
                    method="first",
                    label=label,
                    resolved_sec=watched.get("duration_seconds") or cand.get("duration_seconds"),
                )
            return build_result(
                cand,
                method="first",
                label=label,
                resolved_sec=cand.get("duration_seconds"),
            )
        if len(candidates) > max_fallback_reads:
            next_cand = candidates[max_fallback_reads]
            return build_result(
                next_cand,
                method="first",
                label=f"Kết quả tìm kiếm khả dụng đầu tiên (#{max_fallback_reads + 1})",
                resolved_sec=next_cand.get("duration_seconds"),
            )
        return None

    # Regex fallback when ytInitialData JSON was unavailable
    vids = re.findall(r"/watch\?v=([a-zA-Z0-9_-]{11})", html)
    for vid in vids:
        if len(vid) == 11 and vid != "00000000000":
            return {
                "video_id": vid,
                "title": clean_query,
                "thumbnails": [],
                "duration_seconds": None,
                "duration_delta_seconds": None,
                "selection": "first",
                "selection_label": "Kết quả tìm kiếm đầu tiên",
            }

    id_matches = re.findall(r'"videoId":"([a-zA-Z0-9_-]{11})"', html)
    if id_matches:
        return {
            "video_id": id_matches[0],
            "title": clean_query,
            "thumbnails": [],
            "duration_seconds": None,
            "duration_delta_seconds": None,
            "selection": "first",
            "selection_label": "Kết quả tìm kiếm đầu tiên",
        }

    return None


def download_youtube_thumbnail(
    video_id: str,
    output_path: Path | str,
    extra_urls: Optional[List[str]] = None,
    timeout: int = 15,
) -> Optional[Path]:
    """
    Tải thumbnail YouTube với độ phân giải cao nhất có thể (ưu tiên maxresdefault 1280x720 / 1920x1080),
    lưu file dưới định dạng .png hoặc .jpg tương ứng với output_path.
    """
    vid = video_id.strip()
    if not vid:
        return None

    dest = Path(output_path).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)

    candidates: List[str] = [
        f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg",
    ]
    if extra_urls:
        for u in extra_urls:
            if u and u not in candidates:
                candidates.append(u)
    candidates.extend([
        f"https://i.ytimg.com/vi/{vid}/sddefault.jpg",
        f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
    ])

    for url in candidates:
        try:
            req = urllib.request.Request(url, headers=YOUTUBE_SEARCH_HEADERS)
            try:
                resp = robust_urlopen(req, timeout=timeout)
            except Exception:
                resp = urllib.request.urlopen(req, timeout=timeout)

            with resp:
                data = resp.read()

            # YouTube trả về ảnh rỗng/1097 bytes khi maxres không tồn tại
            if len(data) <= 2048:
                continue

            # Sử dụng QImage để đảm bảo chuyển đổi thành file PNG/JPG chuẩn xác
            img = QImage()
            if img.loadFromData(data):
                if dest.suffix.lower() == ".png":
                    ok = img.save(str(dest), "PNG")
                else:
                    ok = img.save(str(dest), "JPG", 95)
                if ok and dest.is_file() and dest.stat().st_size > 0:
                    return dest

            # Fallback lưu dữ liệu nhị phân trực tiếp
            dest.write_bytes(data)
            if dest.is_file() and dest.stat().st_size > 2048:
                return dest
        except Exception:
            continue

    return None


def fetch_and_save_youtube_thumbnail(
    track_title: str,
    output_path: Path | str,
    timeout: int = 15,
    *,
    source_title: str = "",
    duration_seconds: Optional[float] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Optional[Path]:
    """
    Tìm kiếm video trên YouTube (ưu tiên [ID] -> khớp thời lượng <2s -> kết quả đầu),
    tải thumbnail về và lưu vào output_path.
    """
    info = search_youtube_first_video(
        track_title,
        timeout=timeout,
        source_title=source_title,
        duration_seconds=duration_seconds,
    )
    if not info or not info.get("video_id"):
        return None

    video_id = info["video_id"]
    if log_cb is not None:
        label = info.get("selection_label") or info.get("selection") or "first"
        log_cb(f"🎯 Khớp YouTube [{video_id}] ({label})")
    thumbs = info.get("thumbnails") or []
    return download_youtube_thumbnail(video_id, output_path, extra_urls=thumbs, timeout=timeout)

