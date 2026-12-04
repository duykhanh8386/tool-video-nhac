"""Authentication, cookie management, and Chrome profile helpers for Google Flow (Veo 3)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from utils.config import read_json, write_json
from utils.paths import CACHE_DIR, VEO_FLOW_ACCOUNTS_FILE, VEO_FLOW_PROFILES_DIR
from utils.process import hidden_process_kwargs


VEO_FLOW_START_URL = "https://flow.google.com/"

VEO_FLOW_HOSTS: tuple[str, ...] = ("labs.google", "flow.google", "flow.google.com")

VEO_FLOW_MODELS: tuple[str, ...] = (
    "Veo 3.1 - Lite [Lower Priority]",
    "Veo 3.1 - Lite",
    "Veo 3.1 - Fast [Lower Priority]",
    "Veo 3.1 - Fast",
    "Veo 3.1 - Quality",
    "Veo 3 - Fast",
    "Veo 3 - Quality",
    "Veo 2 - Fast",
    "Veo 2 - Quality",
)

VEO_FLOW_COOKIE_DOMAIN_SUFFIXES: tuple[str, ...] = (
    "labs.google",
    "flow.google",
    "google.com",
    "googleusercontent.com",
)

EMAIL_REGEX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

_VEO_DRIVER_START_LOCK = threading.Lock()


def _utc_now_formatted() -> str:
    return datetime.now().strftime("%d/%m %H:%M")


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_within_directory(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _is_valid_email(email: str) -> bool:
    if not email or "@" not in email:
        return False
    em = email.strip().lower()
    invalid_exts = (
        ".webp", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".bmp",
        ".css", ".js", ".html", ".woff", ".woff2", ".ttf", ".mp4", ".mp3",
    )
    if any(em.endswith(ext) for ext in invalid_exts):
        return False
    if "@2x." in em or "@3x." in em or em.startswith("icon-") or em.startswith("image-"):
        return False
    if any(skip in em for skip in ("support@", "help@", "info@", "contact@", "noreply@", "no-reply@", "w3.org", "schema.org")):
        return False
    parts = em.split("@")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return False
    domain_parts = parts[1].split(".")
    if len(domain_parts) < 2 or not domain_parts[-1] or len(domain_parts[-1]) < 2:
        return False
    return True


def _try_decode_jwt_payload(token: str) -> dict[str, Any] | None:
    parts = token.strip().split(".")
    if len(parts) == 3:
        try:
            payload_b64 = parts[1]
            rem = len(payload_b64) % 4
            if rem > 0:
                payload_b64 += "=" * (4 - rem)
            decoded = base64.urlsafe_b64decode(payload_b64.encode("utf-8")).decode("utf-8", errors="ignore")
            data = json.loads(decoded)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return None


@dataclass
class VeoFlowAccount:
    """Represents a Google Flow (Veo 3) account backed by cookies and/or a Chrome profile."""

    account_id: str
    name: str
    email: str = ""
    profile_dir: str = ""
    cookies: list[dict[str, Any]] = field(default_factory=list)
    cookie_raw: str = ""
    auth_mode: str = ""  # "", "profile", "cookie"
    status: str = "unchecked"  # "active", "need_login", "running", "quota", "expired", "error", "done", "unchecked"
    status_message: str = "Chưa kiểm tra"
    last_checked: str = ""
    enabled: bool = True
    tasks_completed: int = 0
    created_at: str = ""

    @property
    def auth_mode_label(self) -> str:
        if self.auth_mode == "profile" or profile_has_saved_session(self.profile_dir):
            return "Chrome Profile"
        if self.cookies:
            return f"Cookie ({len(self.cookies)})"
        return "Chrome Profile"

    @property
    def combo_label(self) -> str:
        if self.email:
            return f"{self.name} - {self.email}"
        return self.name

    @property
    def status_display(self) -> str:
        time_part = f" • {self.last_checked}" if self.last_checked else ""
        if self.status == "active":
            return f"🟢 Đang hoạt động{time_part}"
        if self.status == "need_login":
            return f"🟡 Chưa đăng nhập{time_part}"
        if self.status == "running":
            return "▶ Đang chạy tạo video"
        if self.status == "quota":
            if self.status_message and any(k in self.status_message.lower() for k in ("tín dụng", "credit", "quota", "hạn mức")):
                return f"{self.status_message}"
            return f"⛔ Hết tín dụng / Quota{time_part}"
        if self.status == "expired":
            return f"🔴 Hết hạn{time_part}"
        if self.status == "done":
            return f"✔ Đã hoàn tất{time_part}"
        if self.status == "error":
            msg = self.status_message or "Lỗi"
            return f"🔴 {msg}{time_part}" if not msg.startswith("🔴") else f"{msg}{time_part}"
        return f"⚪ Chưa kiểm tra{time_part}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "VeoFlowAccount":
        return cls(
            account_id=str(data.get("account_id") or ""),
            name=str(data.get("name") or "Veo"),
            email=str(data.get("email") or ""),
            profile_dir=str(data.get("profile_dir") or ""),
            cookies=list(data.get("cookies") or []),
            cookie_raw=str(data.get("cookie_raw") or ""),
            auth_mode=str(data.get("auth_mode") or ""),
            status=str(data.get("status") or "unchecked"),
            status_message=str(data.get("status_message") or "Chưa kiểm tra"),
            last_checked=str(data.get("last_checked") or ""),
            enabled=bool(data.get("enabled", True)),
            tasks_completed=int(data.get("tasks_completed") or 0),
            created_at=str(data.get("created_at") or ""),
        )


def is_veo_flow_host(url_or_host: str) -> bool:
    """Return True if the URL or hostname belongs to Google Flow (labs.google or flow.google[.com])."""
    raw = str(url_or_host or "").strip().lower()
    if not raw:
        return False
    if "://" in raw:
        host = (urlparse(raw).hostname or "").lower()
    else:
        host = raw.split("/")[0].split(":")[0].lstrip(".").lower()
    if not host:
        return False
    return any(host == dom or host.endswith("." + dom) for dom in VEO_FLOW_HOSTS)


def _normalize_cookie_domain(raw_domain: str) -> str:
    dom = str(raw_domain or "").strip().lower()
    if not dom:
        return ".labs.google"
    stripped = dom.lstrip(".")
    for suffix in VEO_FLOW_COOKIE_DOMAIN_SUFFIXES:
        if stripped == suffix or stripped.endswith("." + suffix):
            return dom
    return ".labs.google"


def _normalize_same_site(raw_same_site: Any) -> str | None:
    if raw_same_site is None:
        return None
    val = str(raw_same_site).strip().lower()
    if val in {"strict"}:
        return "Strict"
    if val in {"lax"}:
        return "Lax"
    if val in {"none", "no_restriction"}:
        return "None"
    return None


def parse_veo_flow_cookies(raw: str) -> list[dict[str, Any]]:
    """Parse Google Flow / Google Account cookies from JSON, Netscape, or Header strings."""
    text = str(raw or "").strip()
    if not text:
        return []

    parsed_raw: list[dict[str, Any]] = []

    try:
        data = json.loads(text)
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and "name" in item and "value" in item:
                    parsed_raw.append(item)
        elif isinstance(data, dict):
            if "cookies" in data and isinstance(data["cookies"], list):
                for item in data["cookies"]:
                    if isinstance(item, dict) and "name" in item and "value" in item:
                        parsed_raw.append(item)
            else:
                for k, v in data.items():
                    if isinstance(v, (str, int, float, bool)):
                        parsed_raw.append({"name": str(k), "value": str(v)})
    except Exception:
        pass

    if not parsed_raw:
        lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
        for line in lines:
            parts = line.split("\t")
            if len(parts) >= 7:
                parsed_raw.append({
                    "domain": parts[0],
                    "path": parts[2],
                    "secure": parts[3].upper() == "TRUE",
                    "expirationDate": parts[4],
                    "name": parts[5],
                    "value": parts[6],
                })
            elif ";" in line or "=" in line:
                for pair in line.split(";"):
                    if "=" in pair:
                        k, v = pair.split("=", 1)
                        if k.strip():
                            parsed_raw.append({"name": k.strip(), "value": v.strip()})

    normalized: list[dict[str, Any]] = []
    now_ts = datetime.now(timezone.utc).timestamp()

    for item in parsed_raw:
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "").strip()
        if not name:
            continue

        exp_raw = item.get("expiry")
        if exp_raw is None:
            exp_raw = item.get("expirationDate")

        exp_int: int | None = None
        if exp_raw is not None and str(exp_raw).strip() != "":
            try:
                exp_float = float(exp_raw)
                if exp_float > 0:
                    if exp_float <= now_ts:
                        continue
                    exp_int = int(exp_float)
            except Exception:
                pass

        raw_dom = str(item.get("domain") or "").strip().lower()
        norm_domain = _normalize_cookie_domain(raw_dom)
        if "hostOnly" in item:
            host_only = bool(item["hostOnly"])
        else:
            host_only = name.startswith("__Host-") or (
                bool(raw_dom)
                and not raw_dom.startswith(".")
                and any(raw_dom == h for h in VEO_FLOW_HOSTS)
            )

        path_val = "/" if name.startswith("__Host-") else str(item.get("path") or "/")
        same_site = _normalize_same_site(item.get("sameSite"))
        secure_val = bool(item.get("secure", True)) or name.startswith(("__Secure-", "__Host-")) or same_site == "None"

        cookie_dict: dict[str, Any] = {
            "name": name,
            "value": value,
            "domain": norm_domain,
            "path": path_val,
            "secure": secure_val,
            "hostOnly": host_only,
        }

        if "httpOnly" in item:
            cookie_dict["httpOnly"] = bool(item["httpOnly"])

        if same_site:
            cookie_dict["sameSite"] = same_site

        if exp_int is not None:
            cookie_dict["expiry"] = exp_int

        normalized.append(cookie_dict)

    return normalized


def extract_email_from_text_or_cookies(
    raw_text: str,
    cookies: list[dict[str, Any]],
    filename: str = "",
) -> str:
    """Best-effort extraction of account email from filename, cookies, or raw text."""
    if filename:
        clean_stem = Path(filename).stem.strip()
        match = EMAIL_REGEX.search(clean_stem)
        if match and _is_valid_email(match.group(0)):
            return match.group(0).lower()
        if _is_valid_email(clean_stem):
            return clean_stem.lower()

    for item in cookies:
        val = str(item.get("value") or "")
        if "." in val and len(val) > 40:
            payload = _try_decode_jwt_payload(val)
            if payload:
                for email_key in ("email", "user_email", "mail", "sub"):
                    candidate = str(payload.get(email_key) or "")
                    if candidate and _is_valid_email(candidate):
                        return candidate.lower()

    for item in cookies:
        val = str(item.get("value") or "")
        unquoted = unquote(val)
        match = EMAIL_REGEX.search(unquoted)
        if match and _is_valid_email(match.group(0)):
            return match.group(0).lower()
        if unquoted.startswith("{") and unquoted.endswith("}"):
            try:
                data = json.loads(unquoted)
                if isinstance(data, dict):
                    for v in data.values():
                        if isinstance(v, str):
                            m = EMAIL_REGEX.search(v)
                            if m and _is_valid_email(m.group(0)):
                                return m.group(0).lower()
            except Exception:
                pass

    match = EMAIL_REGEX.search(raw_text)
    if match and _is_valid_email(match.group(0)):
        return match.group(0).lower()

    match = EMAIL_REGEX.search(unquote(raw_text))
    if match and _is_valid_email(match.group(0)):
        return match.group(0).lower()

    if filename:
        clean_stem = Path(filename).stem.strip()
        if clean_stem:
            return clean_stem

    return ""


def extract_email_from_flow_page(driver: Any) -> str:
    """Extract signed-in Google email from the live Google Flow page."""
    if driver is None:
        return ""

    js_code = """
    try {
        const attrNodes = document.querySelectorAll(
            'a[aria-label*="@"], button[aria-label*="@"], [data-email], [title*="@"], img[alt*="@"]'
        );
        for (const el of attrNodes) {
            const raw = [
                el.getAttribute('data-email') || '',
                el.getAttribute('aria-label') || '',
                el.getAttribute('title') || '',
                el.getAttribute('alt') || '',
                el.innerText || ''
            ].join(' ');
            const m = raw.match(/[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\\.[a-zA-Z0-9-.]+/);
            if (m) return m[0];
        }
        for (let i = 0; i < localStorage.length; i++) {
            const k = localStorage.key(i) || '';
            const v = localStorage.getItem(k) || '';
            const m = (k + ' ' + v).match(/[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\\.[a-zA-Z0-9-.]+/);
            if (m) return m[0];
        }
        const bodyTxt = (document.body && document.body.innerText) ? document.body.innerText.slice(0, 8000) : '';
        const bm = bodyTxt.match(/[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\\.[a-zA-Z0-9-.]+/);
        if (bm) return bm[0];
    } catch (e) {}
    return '';
    """
    try:
        res = driver.execute_script(js_code)
        if isinstance(res, str) and "@" in res:
            match = EMAIL_REGEX.search(res)
            if match and _is_valid_email(match.group(0)):
                return match.group(0).lower()
    except Exception:
        pass

    try:
        source = str(getattr(driver, "page_source", "") or "")
        for match in EMAIL_REGEX.finditer(source[:120000]):
            em = match.group(0).lower()
            if _is_valid_email(em):
                return em
    except Exception:
        pass

    return ""


class VeoFlowAccountStore:
    """Thread-safe persistent store for Veo 3 / Google Flow accounts."""

    def __init__(
        self,
        path: Path | str = VEO_FLOW_ACCOUNTS_FILE,
        profiles_dir: Path | str = VEO_FLOW_PROFILES_DIR,
    ) -> None:
        self.path = Path(path)
        self.profiles_dir = Path(profiles_dir)
        self._lock = threading.RLock()

    def all(self) -> list[VeoFlowAccount]:
        with self._lock:
            data = read_json(self.path, {"version": 1, "accounts": []}) or {}
            raw_list = data.get("accounts", []) if isinstance(data, dict) else []
            return [VeoFlowAccount.from_dict(item) for item in raw_list if isinstance(item, dict)]

    def get(self, account_id: str) -> VeoFlowAccount | None:
        with self._lock:
            for acc in self.all():
                if acc.account_id == account_id:
                    return acc
            return None

    def save(self, account: VeoFlowAccount) -> None:
        with self._lock:
            accounts = [a for a in self.all() if a.account_id != account.account_id]
            accounts.append(account)
            write_json(self.path, {"version": 1, "accounts": [a.to_dict() for a in accounts]})

    def save_all(self, accounts: list[VeoFlowAccount]) -> None:
        with self._lock:
            write_json(self.path, {"version": 1, "accounts": [a.to_dict() for a in accounts]})

    def next_name(self) -> str:
        with self._lock:
            existing_names = {a.name.strip().casefold() for a in self.all()}
            idx = 1
            while f"veo {idx}" in existing_names:
                idx += 1
            return f"Veo {idx}"

    def create_account(self, name: str = "", email: str = "") -> VeoFlowAccount:
        with self._lock:
            clean_name = str(name or "").strip() or self.next_name()
            clean_email = str(email or "").strip().lower()
            acc_id = "veo_" + hashlib.sha256(f"{clean_name}_{clean_email}_{time.time()}".encode("utf-8")).hexdigest()[:14]
            profile_path = self.profiles_dir / acc_id
            profile_path.mkdir(parents=True, exist_ok=True)
            account = VeoFlowAccount(
                account_id=acc_id,
                name=clean_name,
                email=clean_email,
                profile_dir=str(profile_path.resolve()),
                auth_mode="profile",
                status="need_login",
                status_message="Cần mở Chrome đăng nhập Google",
                last_checked="",
                enabled=True,
                tasks_completed=0,
                created_at=_iso_now(),
            )
            self.save(account)
            return account

    def delete(self, account_id: str) -> bool:
        with self._lock:
            acc = self.get(account_id)
            if not acc:
                return False
            filtered = [a for a in self.all() if a.account_id != account_id]
            write_json(self.path, {"version": 1, "accounts": [a.to_dict() for a in filtered]})
            if acc.profile_dir:
                p = Path(acc.profile_dir)
                if _is_within_directory(p, self.profiles_dir):
                    shutil.rmtree(p, ignore_errors=True)
            return True

    def clear_all(self) -> None:
        with self._lock:
            for acc in self.all():
                if acc.profile_dir:
                    p = Path(acc.profile_dir)
                    if _is_within_directory(p, self.profiles_dir):
                        shutil.rmtree(p, ignore_errors=True)
            write_json(self.path, {"version": 1, "accounts": []})

    def update_email(self, account_id: str, email: str) -> bool:
        with self._lock:
            account = self.get(account_id)
            if not account:
                return False
            account.email = email.strip()
            self.save(account)
            return True

    def update_status(self, account_id: str, status: str, message: str, last_checked: str = "") -> bool:
        with self._lock:
            account = self.get(account_id)
            if not account:
                return False
            account.status = status
            account.status_message = message
            account.last_checked = last_checked or _utc_now_formatted()
            self.save(account)
            return True

    def set_enabled(self, account_id: str, enabled: bool) -> bool:
        with self._lock:
            account = self.get(account_id)
            if not account:
                return False
            account.enabled = bool(enabled)
            self.save(account)
            return True

    def mark_profile_logged_in(
        self,
        account_id: str,
        message: str = "Đã đăng nhập Chrome Profile",
    ) -> bool:
        """Switch an account cleanly to its saved Chrome Profile session and clear stale cookies."""
        with self._lock:
            account = self.get(account_id)
            if not account:
                return False
            account.auth_mode = "profile"
            account.cookies = []
            account.cookie_raw = ""
            account.status = "active"
            account.status_message = message
            account.last_checked = _utc_now_formatted()
            self.save(account)
            return True

    def import_from_json(self, raw_text: str, default_name: str = "", default_email: str = "") -> VeoFlowAccount:
        with self._lock:
            cookies = parse_veo_flow_cookies(raw_text)
            if not cookies:
                raise ValueError("Không tìm thấy dữ liệu cookie hợp lệ trong chuỗi JSON/text.")

            detected_email = default_email.strip() or extract_email_from_text_or_cookies(raw_text, cookies)
            name = default_name.strip() or self.next_name()
            acc_id = "veo_" + hashlib.sha256(f"{name}-{detected_email}-{_iso_now()}-{time.time()}".encode("utf-8")).hexdigest()[:14]
            profile_path = self.profiles_dir / acc_id
            profile_path.mkdir(parents=True, exist_ok=True)

            account = VeoFlowAccount(
                account_id=acc_id,
                name=name,
                email=detected_email,
                profile_dir=str(profile_path.resolve()),
                cookies=cookies,
                cookie_raw=raw_text,
                auth_mode="cookie",
                status="unchecked",
                status_message="Chưa kiểm tra",
                last_checked="",
                enabled=True,
                tasks_completed=0,
                created_at=_iso_now(),
            )
            self.save(account)
            return account

    def import_from_files(self, file_paths: list[Path | str]) -> list[VeoFlowAccount]:
        added: list[VeoFlowAccount] = []
        with self._lock:
            for file_p in file_paths:
                f = Path(file_p).resolve()
                if not f.is_file():
                    continue
                try:
                    content = f.read_text(encoding="utf-8", errors="ignore")
                    cookies = parse_veo_flow_cookies(content)
                    if not cookies:
                        continue
                    detected_email = extract_email_from_text_or_cookies(content, cookies, filename=f.name)
                    if not detected_email:
                        detected_email = f.stem.strip()
                    name = self.next_name()
                    acc_id = "veo_" + hashlib.sha256(f"{name}-{detected_email}-{f.name}-{time.time()}".encode("utf-8")).hexdigest()[:14]
                    profile_path = self.profiles_dir / acc_id
                    profile_path.mkdir(parents=True, exist_ok=True)
                    account = VeoFlowAccount(
                        account_id=acc_id,
                        name=name,
                        email=detected_email,
                        profile_dir=str(profile_path.resolve()),
                        cookies=cookies,
                        cookie_raw=content,
                        auth_mode="cookie",
                        status="unchecked",
                        status_message="Chưa kiểm tra",
                        last_checked="",
                        enabled=True,
                        tasks_completed=0,
                        created_at=_iso_now(),
                    )
                    self.save(account)
                    added.append(account)
                except Exception:
                    continue
        return added

    def import_from_folder(self, folder_path: Path | str) -> list[VeoFlowAccount]:
        folder = Path(folder_path).resolve()
        if not folder.is_dir():
            raise ValueError(f"Thư mục không tồn tại: {folder}")
        files = sorted(
            [f for f in folder.iterdir() if f.is_file() and f.suffix.lower() in {".json", ".txt"}],
            key=lambda x: x.name.lower(),
        )
        return self.import_from_files(files)


def kill_chrome_on_profile(profile_dir: Path | str) -> None:
    """Terminate leftover Chrome processes holding locks on the specified profile directory."""
    p_str = str(Path(profile_dir).resolve())
    if not p_str or len(p_str) < 5:
        return
    try:
        escaped = p_str.replace("'", "''")
        ps_cmd = (
            "Get-CimInstance Win32_Process -Filter \"name = 'chrome.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{escaped}*' }} | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            timeout=5,
            **hidden_process_kwargs(),
        )
        time.sleep(0.25)
    except Exception:
        pass


def clean_chrome_profile_locks(profile: Path | str) -> None:
    """Remove Chrome profile lock files so workers can restart cleanly."""
    p = Path(profile).resolve()
    if not p.is_dir():
        return
    kill_chrome_on_profile(p)
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "DevToolsActivePort", "lockfile"):
        try:
            target = p / name
            if target.is_file() or target.is_symlink():
                target.unlink(missing_ok=True)
        except Exception:
            pass


def find_system_chrome_executable() -> Path | None:
    """Locate Google Chrome or Microsoft Edge for interactive login without automation flags."""
    candidates: list[Path] = []
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        root = os.environ.get(env_key)
        if root:
            candidates.append(Path(root) / "Google/Chrome/Application/chrome.exe")
            candidates.append(Path(root) / "Microsoft/Edge/Application/msedge.exe")
    for cmd in ("chrome", "google-chrome", "msedge"):
        which_path = shutil.which(cmd)
        if which_path:
            candidates.append(Path(which_path))
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def launch_manual_login_browser(profile_dir: Path | str, start_url: str = VEO_FLOW_START_URL) -> subprocess.Popen:
    """Launch standard Chrome/Edge against the dedicated profile so Google sign-in succeeds."""
    executable = find_system_chrome_executable()
    if executable is None:
        raise RuntimeError(
            "Không tìm thấy Google Chrome hoặc Microsoft Edge trên máy. Hãy cài Chrome trước khi đăng nhập."
        )
    profile = Path(profile_dir).resolve()
    profile.mkdir(parents=True, exist_ok=True)
    clean_chrome_profile_locks(profile)
    command = [
        str(executable),
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--start-maximized",
        start_url or VEO_FLOW_START_URL,
    ]
    return subprocess.Popen(command)


def profile_has_saved_session(profile_dir: Path | str) -> bool:
    """Return True if the Chrome profile directory contains saved Google session artifacts."""
    if not str(profile_dir or "").strip():
        return False
    root = Path(profile_dir)
    cookie_files = (
        root / "Default" / "Network" / "Cookies",
        root / "Default" / "Cookies",
    )
    return (root / "Local State").is_file() and any(path.is_file() for path in cookie_files)


def account_uses_saved_profile(account: VeoFlowAccount) -> bool:
    """Prefer saved Chrome Profile whenever manually logged in, even if old cookies existed."""
    if account.auth_mode == "profile":
        return True
    if profile_has_saved_session(account.profile_dir):
        return True
    return False


def create_veo_flow_chrome_driver(
    profile: Path,
    download_dir: Path | None = None,
    headless: bool = False,
):
    """Create a Selenium ChromeDriver configured for Google Flow / Veo 3."""
    try:
        from selenium import webdriver
    except ModuleNotFoundError as exc:
        raise RuntimeError("Thiếu Selenium. Hãy cài đặt: pip install selenium") from exc

    profile = Path(profile).resolve()
    profile.mkdir(parents=True, exist_ok=True)
    clean_chrome_profile_locks(profile)

    options = webdriver.ChromeOptions()
    options.add_argument(f"--user-data-dir={profile}")
    options.add_argument("--remote-debugging-port=0")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-session-crashed-bubble")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--lang=vi-VN,vi,en-US,en")
    options.add_argument(
        "--disable-features=SignInProfileCreation,ChromeSignInBubble,ProfilePicker,IdentityConsistency"
    )
    options.add_argument("--disable-signin-promo")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)

    if headless:
        options.add_argument("--headless=new")
        options.add_argument("--disable-gpu")
        options.add_argument("--window-size=1920,1080")
    else:
        options.add_argument("--start-maximized")

    prefs: dict[str, Any] = {
        "signin.allowed": True,
        "credentials_enable_service": False,
        "profile.password_manager_enabled": False,
        "profile.default_content_setting_values.automatic_downloads": 1,
    }
    if download_dir is not None:
        dl = Path(download_dir).resolve()
        dl.mkdir(parents=True, exist_ok=True)
        prefs.update({
            "download.default_directory": str(dl),
            "download.prompt_for_download": False,
            "download.directory_upgrade": True,
            "safebrowsing.enabled": True,
        })
    options.add_experimental_option("prefs", prefs)
    options.page_load_strategy = "eager"

    with _VEO_DRIVER_START_LOCK:
        driver = webdriver.Chrome(options=options)

    try:
        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
            },
        )
    except Exception:
        pass

    if download_dir is not None:
        dl_str = str(Path(download_dir).resolve())
        for cdp_cmd in ("Page.setDownloadBehavior", "Browser.setDownloadBehavior"):
            try:
                driver.execute_cdp_cmd(
                    cdp_cmd,
                    {"behavior": "allow", "downloadPath": dl_str},
                )
            except Exception:
                pass

    return driver


def inject_veo_flow_cookies(
    driver: Any,
    cookies: list[dict[str, Any]],
    target_url: str = VEO_FLOW_START_URL,
) -> None:
    """Inject multi-domain Google/Labs cookies using CDP first, then Selenium add_cookie fallback."""
    if not cookies:
        return

    cdp_injected = False
    if hasattr(driver, "execute_cdp_cmd"):
        try:
            driver.execute_cdp_cmd("Network.enable", {})
            for cookie in cookies:
                name = str(cookie.get("name") or "").strip()
                if not name:
                    continue
                domain = str(cookie.get("domain") or ".labs.google").strip()
                host_clean = domain.lstrip(".") or "labs.google"
                raw_host_only = cookie.get("hostOnly")
                if raw_host_only is not None:
                    is_host_only = bool(raw_host_only) or name.startswith("__Host-")
                else:
                    is_host_only = name.startswith("__Host-") or (
                        bool(domain)
                        and not domain.startswith(".")
                        and any(domain.lower() == h for h in VEO_FLOW_HOSTS)
                    )
                payload: dict[str, Any] = {
                    "name": name,
                    "value": str(cookie.get("value") or ""),
                    "url": f"https://{host_clean}/",
                    "path": "/" if name.startswith("__Host-") else str(cookie.get("path") or "/"),
                    "secure": bool(cookie.get("secure", True)) or name.startswith(("__Secure-", "__Host-")),
                    "httpOnly": bool(cookie.get("httpOnly", False)),
                }
                if not is_host_only:
                    payload["domain"] = domain
                if cookie.get("sameSite") in ("Strict", "Lax", "None"):
                    payload["sameSite"] = cookie["sameSite"]
                if cookie.get("expiry"):
                    try:
                        payload["expires"] = float(cookie["expiry"])
                    except Exception:
                        pass
                try:
                    driver.execute_cdp_cmd("Network.setCookie", payload)
                    cdp_injected = True
                except Exception:
                    continue
            if cdp_injected:
                driver.get(target_url)
                return
        except Exception:
            pass

    try:
        driver.get(target_url)
    except Exception:
        pass
    try:
        driver.delete_all_cookies()
    except Exception:
        pass

    allowed_keys = {"name", "value", "path", "domain", "secure", "httpOnly", "expiry"}
    for cookie in cookies:
        clean = {k: v for k, v in cookie.items() if k in allowed_keys}
        try:
            driver.add_cookie(clean)
        except Exception:
            if "domain" in clean:
                no_dom = dict(clean)
                del no_dom["domain"]
                try:
                    driver.add_cookie(no_dom)
                except Exception:
                    pass

    try:
        driver.refresh()
    except Exception:
        try:
            driver.get(target_url)
        except Exception:
            pass


def check_veo_flow_login_status(driver: Any) -> tuple[bool, str, str]:
    """Inspect current Google Flow page to check whether Google login is active.

    Returns `(is_active, detected_email, status_message)`.
    """
    try:
        current_url = str(getattr(driver, "current_url", "") or "").lower()
    except Exception:
        current_url = ""

    if "accounts.google.com" in current_url:
        return False, "", "Chưa đăng nhập Google (trang Sign-in)"

    script = """
        const bodyText = (document.body && document.body.innerText) ? document.body.innerText : '';
        const lower = bodyText.toLowerCase();

        const hasComposer = Boolean(
            document.querySelector('textarea, [contenteditable="true"][role="textbox"], [contenteditable="true"]')
        );
        const btns = Array.from(document.querySelectorAll('button, a, [role="button"]')).filter(el => {
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        });

        const hasSignInGate = btns.some(b => {
            const inner = (b.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            const aria = (b.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            const href = (b.getAttribute('href') || '').toLowerCase();
            return (
                inner === 'sign in' ||
                aria === 'sign in' ||
                inner === 'đăng nhập' ||
                aria === 'đăng nhập' ||
                inner.includes('sign in with google') ||
                aria.includes('sign in with google') ||
                inner.includes('đăng nhập bằng google') ||
                aria.includes('đăng nhập bằng google') ||
                inner.includes('continue with google') ||
                aria.includes('continue with google') ||
                href.includes('accounts.google.com/servicelogin') ||
                href.includes('accounts.google.com/v3/signin')
            );
        });

        const hasStrongWorkspace = (
            hasComposer ||
            lower.includes('dự án mới') ||
            lower.includes('new project') ||
            lower.includes('dự án của bạn') ||
            lower.includes('your projects') ||
            lower.includes('thư viện') ||
            lower.includes('tất cả nội dung') ||
            lower.includes('thùng rác') ||
            lower.includes('bạn muốn tạo những gì') ||
            lower.includes('what do you want to create') ||
            lower.includes('all media')
        );

        const hasAvatar = Boolean(
            document.querySelector(
                'img[src*="googleusercontent"], a[href*="accounts.google.com/SignOutOptions"], a[aria-label*="@"], button[aria-label*="@"], a[aria-label*="Google Account"], button[aria-label*="Google Account"], a[aria-label*="Tài khoản Google"], button[aria-label*="Tài khoản Google"]'
            )
        );

        return {
            hasStrongWorkspace: hasStrongWorkspace,
            hasSignInGate: hasSignInGate,
            hasAvatar: hasAvatar,
            hasComposer: hasComposer,
            snippet: bodyText.slice(0, 600)
        };
    """
    detected_email = extract_email_from_flow_page(driver)
    try:
        res = driver.execute_script(script)
    except Exception:
        res = None

    is_flow_host = is_veo_flow_host(current_url)

    if isinstance(res, dict):
        has_strong = bool(res.get("hasStrongWorkspace"))
        has_gate = bool(res.get("hasSignInGate"))
        has_avatar = bool(res.get("hasAvatar"))
        has_composer = bool(res.get("hasComposer"))
        if is_flow_host and (has_avatar or has_composer or (has_strong and not has_gate)):
            return True, detected_email, "Đang hoạt động"
        if has_gate and not has_avatar and not has_composer:
            return False, detected_email, "Chưa đăng nhập hoặc cookie hết hạn"

    return False, detected_email, "Chưa vào được workspace Google Flow"


def wait_for_veo_flow_login(
    driver: Any,
    *,
    timeout: float = 18.0,
    poll_interval: float = 1.0,
    cancel_check: Any = None,
) -> tuple[bool, str, str]:
    """Poll until the Google Flow SPA finishes hydrating and reports signed-in status."""
    cancel_check = cancel_check or (lambda: False)
    deadline = time.monotonic() + max(1.0, float(timeout))
    last_email = ""
    last_msg = "Hết hạn hoặc chưa đăng nhập"
    signin_first_seen: float | None = None

    while time.monotonic() < deadline:
        if cancel_check():
            return False, last_email, "Đã hủy kiểm tra đăng nhập"
        is_ok, found_email, msg = check_veo_flow_login_status(driver)
        if found_email:
            last_email = found_email
        last_msg = msg
        if is_ok:
            return True, last_email, msg

        cur_url = str(getattr(driver, "current_url", "") or "").lower()
        if "accounts.google.com" in cur_url:
            if signin_first_seen is None:
                signin_first_seen = time.monotonic()
            elif time.monotonic() - signin_first_seen >= 3.0:
                return False, last_email, msg
        else:
            signin_first_seen = None

        time.sleep(poll_interval)
    return False, last_email, last_msg


def _cookies_target_flow_google_com_only(cookies: list[dict[str, Any]]) -> bool:
    doms = [str(c.get("domain") or "").lower() for c in cookies]
    has_flow_com = any("flow.google.com" in d for d in doms)
    has_labs = any("labs.google" in d for d in doms)
    return has_flow_com and not has_labs


def check_single_veo_flow_account(
    account: VeoFlowAccount,
    *,
    headless: bool = True,
    start_url: str = VEO_FLOW_START_URL,
    driver_factory: Any = None,
) -> tuple[bool, str, str]:
    """Verify whether a saved Chrome Profile or Cookie account is logged into Google Flow."""
    use_saved_profile = account_uses_saved_profile(account)
    if use_saved_profile:
        if not profile_has_saved_session(account.profile_dir):
            return False, account.email, "Chưa có cookie hoặc phiên Chrome (bấm Mở Chrome đăng nhập)"
        profile_dir = Path(account.profile_dir).resolve()
        profile_dir.mkdir(parents=True, exist_ok=True)
        temp_dir: Path | None = None
    elif account.cookies:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix="veo_chk_", dir=CACHE_DIR))
        profile_dir = temp_dir
    else:
        return False, account.email, "Chưa có cookie hoặc phiên Chrome (bấm Mở Chrome đăng nhập)"

    driver = None
    try:
        if driver_factory is not None:
            driver = driver_factory(profile_dir)
        else:
            driver = create_veo_flow_chrome_driver(profile_dir, headless=headless)
            driver.set_page_load_timeout(40)

        target = start_url or VEO_FLOW_START_URL
        if use_saved_profile:
            driver.get(target)
        else:
            inject_veo_flow_cookies(driver, account.cookies, target_url=target)

        is_ok, found_email, msg = wait_for_veo_flow_login(driver, timeout=14.0)
        last_email = found_email or account.email
        if is_ok:
            return True, last_email, msg

        if (
            not use_saved_profile
            and account.cookies
            and _cookies_target_flow_google_com_only(account.cookies)
            and "labs.google" in target.lower()
        ):
            driver.get("https://flow.google.com/")
            is_ok2, found_email2, msg2 = wait_for_veo_flow_login(driver, timeout=12.0)
            if found_email2:
                last_email = found_email2
            if is_ok2:
                return True, last_email, msg2
            return False, last_email, msg2

        return False, last_email, msg
    except Exception as exc:
        return False, account.email, f"Lỗi kiểm tra: {exc}"
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
