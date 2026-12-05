"""Unit, FFmpeg, mocked Selenium, and offscreen PySide6 tests for Veo 3 Flow Studio."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from auth.veo_flow_auth import (
    VEO_FLOW_MODELS,
    VeoFlowAccount,
    VeoFlowAccountStore,
    account_uses_saved_profile,
    check_veo_flow_login_status,
    create_veo_flow_chrome_driver,
    detect_veo_browser,
    inject_veo_flow_cookies,
    is_veo_flow_host,
    parse_browser_major_from_driver_error,
    parse_veo_flow_cookies,
    resolve_matching_chromedriver,
)
from auth.veo_flow_generation import (
    VEO_LOW_PRIORITY_FALLBACK_MODEL,
    VeoFlowBatchRunnerThread,
    VeoFlowSettings,
    VeoQuotaExceededError,
    _is_video_item_ready,
    _normalize_media_url,
    _pick_matching_in_flight_job,
    _select_flow_model,
    _video_item_identifiers,
    apply_flow_settings,
    build_veo_output_path,
    check_flow_page_errors,
    compose_veo_prompt,
    download_flow_video_1080p,
    ensure_flow_project_workspace,
    ensure_video_1080p,
    is_lower_priority_veo_model,
    is_veo_credit_exhausted,
    is_veo_hard_quota_limit,
    is_veo_policy_error,
    is_veo_queue_full_error,
    is_veo_quota_exhausted,
    is_veo_session_expired,
    is_veo_unusual_activity_error,
    match_model_option_score,
    parse_prompt_lines,
    recover_flow_workspace_via_f5,
    scan_completed_prompt_ids,
    wait_for_flow_videos_ready,
)
from models.settings_model import AppSettings
from render.ffprobe import probe_media
from ui.veo_flow_studio import VeoFlowStudioPage


def _resolve_media_tools() -> tuple[str, str]:
    vendor_ffmpeg = APP_DIR / "vendor" / "bin" / "ffmpeg.exe"
    vendor_ffprobe = APP_DIR / "vendor" / "bin" / "ffprobe.exe"
    ffmpeg_cmd = str(vendor_ffmpeg) if vendor_ffmpeg.is_file() else (shutil.which("ffmpeg") or "ffmpeg")
    ffprobe_cmd = str(vendor_ffprobe) if vendor_ffprobe.is_file() else (shutil.which("ffprobe") or "ffprobe")
    return ffmpeg_cmd, ffprobe_cmd


class TestVeoFlowCookiesAndStore(unittest.TestCase):
    def test_parse_json_cookies_preserves_google_domains_and_filters_expired(self) -> None:
        future_exp = int(time.time()) + 86400
        past_exp = int(time.time()) - 3600
        raw = (
            "["
            f'{{"name": "__Secure-1PSID", "value": "abc", "domain": ".google.com", "path": "/", "secure": true, "httpOnly": true, "sameSite": "no_restriction", "expirationDate": {future_exp}}},'
            f'{{"name": "labs_sess", "value": "xyz", "domain": "labs.google", "path": "/fx", "expirationDate": {future_exp}}},'
            f'{{"name": "old_tok", "value": "stale", "domain": ".google.com", "expirationDate": {past_exp}}},'
            '{"name": "custom_ck", "value": "v1", "domain": ".example.com"}'
            "]"
        )
        parsed = parse_veo_flow_cookies(raw)
        names = [c["name"] for c in parsed]
        self.assertEqual(names, ["__Secure-1PSID", "labs_sess", "custom_ck"])
        self.assertEqual(parsed[0]["domain"], ".google.com")
        self.assertEqual(parsed[0]["sameSite"], "None")
        self.assertTrue(parsed[0]["httpOnly"])
        self.assertEqual(parsed[1]["domain"], "labs.google")
        self.assertEqual(parsed[2]["domain"], ".labs.google")

    def test_parse_netscape_and_header_cookies(self) -> None:
        future_exp = int(time.time()) + 7200
        netscape = (
            "# Netscape HTTP Cookie File\n"
            f".google.com\tTRUE\t/\tTRUE\t{future_exp}\tSID\tsid_val\n"
            "labs.google\tFALSE\t/\tTRUE\t0\tFLOW_SESSION\tsess_val\n"
        )
        parsed_net = parse_veo_flow_cookies(netscape)
        self.assertEqual(len(parsed_net), 2)
        self.assertEqual(parsed_net[0]["domain"], ".google.com")
        self.assertEqual(parsed_net[0]["expiry"], future_exp)
        self.assertEqual(parsed_net[1]["domain"], "labs.google")
        self.assertNotIn("expiry", parsed_net[1])

        header = "SID=aaa; HSID=bbb"
        parsed_hdr = parse_veo_flow_cookies(header)
        self.assertEqual([c["name"] for c in parsed_hdr], ["SID", "HSID"])

    def test_account_store_crud_and_imports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = VeoFlowAccountStore(root / "veo_accounts.json", profiles_dir=root / "profiles")

            a1 = store.create_account("", "User1@gmail.com")
            self.assertEqual(a1.name, "Veo 1")
            self.assertEqual(a1.email, "user1@gmail.com")
            self.assertTrue(Path(a1.profile_dir).is_dir())
            self.assertEqual(store.next_name(), "Veo 2")

            a2 = store.import_from_json(
                '[{"name": "SID", "value": "val1", "domain": ".google.com"}]',
                default_email="user2@gmail.com",
            )
            self.assertEqual(a2.name, "Veo 2")
            self.assertEqual(a2.email, "user2@gmail.com")
            self.assertEqual(len(a2.cookies), 1)

            folder = root / "cookie_drop"
            folder.mkdir()
            (folder / "user3@gmail.com.txt").write_text("SID=val3; HSID=val4", encoding="utf-8")
            imported = store.import_from_folder(folder)
            self.assertEqual(len(imported), 1)
            self.assertEqual(imported[0].email, "user3@gmail.com")

            store.set_enabled(a1.account_id, False)
            self.assertFalse(store.get(a1.account_id).enabled)
            store.update_email(a1.account_id, "updated@gmail.com")
            self.assertEqual(store.get(a1.account_id).email, "updated@gmail.com")
            store.update_status(a1.account_id, "active", "OK", last_checked="04/12 15:00")
            self.assertIn("Đang hoạt động", store.get(a1.account_id).status_display)

            self.assertTrue(store.delete(a1.account_id))
            self.assertIsNone(store.get(a1.account_id))
            store.clear_all()
            self.assertEqual(store.all(), [])

    def test_flow_google_com_host_and_host_only_cookie_injection(self) -> None:
        self.assertTrue(is_veo_flow_host("https://flow.google.com/"))
        self.assertTrue(is_veo_flow_host("https://labs.google/fx/vi/tools/flow"))
        self.assertTrue(is_veo_flow_host("https://flow.google/"))
        self.assertFalse(is_veo_flow_host("https://accounts.google.com/v3/signin"))

        raw = (
            '[{"name": "OSID", "value": "v_osid", "domain": "flow.google.com", "httpOnly": true, "secure": true},'
            '{"name": "__Secure-OSID", "value": "v_sosid", "domain": "flow.google.com", "httpOnly": true, "secure": true},'
            '{"name": "SID", "value": "v_sid", "domain": ".google.com", "httpOnly": false, "secure": true}]'
        )
        parsed = parse_veo_flow_cookies(raw)
        self.assertTrue(parsed[0]["hostOnly"])
        self.assertTrue(parsed[1]["hostOnly"])
        self.assertFalse(parsed[2]["hostOnly"])

        mock_driver = MagicMock()
        cdp_calls: list[tuple[str, dict]] = []
        mock_driver.execute_cdp_cmd.side_effect = lambda cmd, params: cdp_calls.append((cmd, params))
        inject_veo_flow_cookies(mock_driver, parsed, target_url="https://labs.google/fx/vi/tools/flow")

        set_cookie_payloads = [params for cmd, params in cdp_calls if cmd == "Network.setCookie"]
        self.assertEqual(len(set_cookie_payloads), 3)
        self.assertEqual(set_cookie_payloads[0]["url"], "https://flow.google.com/")
        self.assertNotIn("domain", set_cookie_payloads[0])
        self.assertNotIn("domain", set_cookie_payloads[1])
        self.assertEqual(set_cookie_payloads[2]["domain"], ".google.com")

    def test_legacy_cookie_without_host_only_flag_on_flow_google_com(self) -> None:
        legacy_cookies = [
            {"name": "OSID", "value": "legacy_v", "domain": "flow.google.com", "path": "/", "secure": True, "httpOnly": True},
            {"name": "SID", "value": "legacy_sid", "domain": ".google.com", "path": "/", "secure": True, "httpOnly": False},
        ]
        mock_driver = MagicMock()
        cdp_calls: list[tuple[str, dict]] = []
        mock_driver.execute_cdp_cmd.side_effect = lambda cmd, params: cdp_calls.append((cmd, params))
        inject_veo_flow_cookies(mock_driver, legacy_cookies, target_url="https://flow.google.com/")

        set_cookie_payloads = [params for cmd, params in cdp_calls if cmd == "Network.setCookie"]
        self.assertEqual(len(set_cookie_payloads), 2)
        self.assertEqual(set_cookie_payloads[0]["url"], "https://flow.google.com/")
        self.assertNotIn("domain", set_cookie_payloads[0])
        self.assertEqual(set_cookie_payloads[1]["domain"], ".google.com")

    def test_check_veo_flow_login_status_sign_in_gate_vs_authenticated(self) -> None:
        mock_driver = MagicMock()
        mock_driver.current_url = "https://flow.google.com/"
        mock_driver.page_source = ""
        mock_driver.execute_script.side_effect = [
            "",  # extract_email_from_flow_page
            {"hasStrongWorkspace": False, "hasSignInGate": True, "hasAvatar": False, "hasComposer": False, "snippet": "Sign in"},
            "user@gmail.com",  # extract_email_from_flow_page
            {"hasStrongWorkspace": True, "hasSignInGate": False, "hasAvatar": True, "hasComposer": True, "snippet": "Dự án mới"},
        ]

        ok_out, _email_out, _msg_out = check_veo_flow_login_status(mock_driver)
        self.assertFalse(ok_out)

        ok_in, email_in, _msg_in = check_veo_flow_login_status(mock_driver)
        self.assertTrue(ok_in)
        self.assertEqual(email_in, "user@gmail.com")

    def test_saved_chrome_profile_takes_priority_and_mark_profile_clears_stale_cookies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = VeoFlowAccountStore(root / "veo_accounts.json", profiles_dir=root / "profiles")
            acc = store.import_from_json(
                '[{"name": "SID", "value": "old", "domain": ".google.com"}]',
                default_name="Veo 1",
            )
            self.assertFalse(account_uses_saved_profile(acc))
            self.assertEqual(acc.auth_mode_label, "Cookie (1)")

            # Simulate user logging in with real Chrome Profile on that account
            prof = Path(acc.profile_dir)
            (prof / "Local State").write_text("{}", encoding="utf-8")
            net_dir = prof / "Default" / "Network"
            net_dir.mkdir(parents=True, exist_ok=True)
            (net_dir / "Cookies").write_bytes(b"sqlite")

            self.assertTrue(account_uses_saved_profile(acc))
            self.assertEqual(acc.auth_mode_label, "Chrome Profile")

            store.mark_profile_logged_in(acc.account_id)
            updated = store.get(acc.account_id)
            self.assertEqual(updated.auth_mode, "profile")
            self.assertEqual(updated.cookies, [])
            self.assertEqual(updated.status, "active")
            self.assertEqual(updated.auth_mode_label, "Chrome Profile")

    def test_detect_veo_browser_prefers_all_chrome_paths_before_edge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pf = root / "ProgramFiles"
            pfx86 = root / "ProgramFilesX86"
            local_app = root / "LocalAppData"
            edge_bin = pf / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            chrome_bin = local_app / "Google" / "Chrome" / "Application" / "chrome.exe"
            edge_bin.parent.mkdir(parents=True, exist_ok=True)
            edge_bin.write_bytes(b"edge")

            env_map = {
                "PROGRAMFILES": str(pf),
                "PROGRAMFILES(X86)": str(pfx86),
                "LOCALAPPDATA": str(local_app),
            }
            with patch.dict(os.environ, env_map, clear=False), patch("auth.veo_flow_auth.shutil.which", return_value=None):
                # Only Edge exists -> falls back to Edge
                self.assertEqual(detect_veo_browser(), ("edge", edge_bin))

                # Chrome in LOCALAPPDATA exists -> Chrome wins over Edge in PROGRAMFILES!
                chrome_bin.parent.mkdir(parents=True, exist_ok=True)
                chrome_bin.write_bytes(b"chrome")
                self.assertEqual(detect_veo_browser(), ("chrome", chrome_bin))

    def test_create_driver_sets_binary_location_omits_remote_debugging_port_and_times_out_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "profile"
            fake_chrome = Path(tmp) / "chrome.exe"
            captured: dict[str, object] = {}

            def fake_factory(*, options=None, service=None):
                captured["options"] = options
                captured["service"] = service
                return MagicMock()

            with (
                patch("auth.veo_flow_auth.detect_veo_browser", return_value=("chrome", fake_chrome)),
                patch("auth.veo_flow_auth.resolve_matching_chromedriver", return_value=None),
                patch("auth.veo_flow_auth.clean_chrome_profile_locks"),
                patch("selenium.webdriver.Chrome", side_effect=fake_factory),
            ):
                drv = create_veo_flow_chrome_driver(prof, headless=True, startup_timeout=5.0)
                self.assertIsNotNone(drv)
                opts = captured["options"]
                self.assertEqual(opts.binary_location, str(fake_chrome))
                self.assertNotIn("--remote-debugging-port=0", opts.arguments)

            def slow_factory(*, options=None, service=None):
                time.sleep(1.5)
                return MagicMock()

            with (
                patch("auth.veo_flow_auth.detect_veo_browser", return_value=("chrome", fake_chrome)),
                patch("auth.veo_flow_auth.resolve_matching_chromedriver", return_value=None),
                patch("auth.veo_flow_auth.clean_chrome_profile_locks"),
                patch("auth.veo_flow_auth.kill_chrome_on_profile") as mock_kill,
                patch("selenium.webdriver.Chrome", side_effect=slow_factory),
            ):
                with self.assertRaises(TimeoutError):
                    create_veo_flow_chrome_driver(prof, headless=True, startup_timeout=0.3)
                mock_kill.assert_called_once()

    def test_parse_browser_major_and_resolve_matching_chromedriver_downloads_and_caches(self) -> None:
        err_msg = (
            "Message: session not created: This version of ChromeDriver only supports Chrome version 151\n"
            "Current browser version is 158.0.8127.37 with binary path C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"
        )
        self.assertEqual(parse_browser_major_from_driver_error(err_msg), 158)
        self.assertIsNone(parse_browser_major_from_driver_error("unrelated error"))

        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            zf.writestr("chromedriver-win64/chromedriver.exe", b"MZ" + (b"0" * 1_200_000))
        zip_bytes = zip_buf.getvalue()

        class _FakeResp:
            def __init__(self, json_data=None, raw_bytes: bytes = b""):
                self._json = json_data
                self._raw = raw_bytes

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def raise_for_status(self):
                return None

            def json(self):
                return self._json

            def iter_content(self, chunk_size=65536):
                for i in range(0, len(self._raw), chunk_size):
                    yield self._raw[i:i + chunk_size]

        milestone_payload = {
            "milestones": {
                "158": {
                    "version": "158.0.8127.107",
                    "downloads": {
                        "chromedriver": [
                            {"platform": "win64", "url": "https://cdn.example/chromedriver-win64.zip"}
                        ]
                    },
                }
            }
        }

        with tempfile.TemporaryDirectory() as tmp:
            cache_root = Path(tmp) / "drv_cache"

            def fake_get(url, **_kwargs):
                if "milestone" in url:
                    return _FakeResp(json_data=milestone_payload)
                return _FakeResp(raw_bytes=zip_bytes)

            with patch("auth.veo_flow_auth.requests.get", side_effect=fake_get) as mock_get:
                resolved = resolve_matching_chromedriver(
                    None,
                    override_major=158,
                    cache_dir=cache_root,
                )
                self.assertIsNotNone(resolved)
                self.assertEqual(resolved, cache_root / "v158" / "chromedriver.exe")
                self.assertTrue(resolved.is_file())
                self.assertEqual(mock_get.call_count, 2)

                # Second lookup hits disk cache with zero network requests
                cached = resolve_matching_chromedriver(
                    None,
                    override_major=158,
                    cache_dir=cache_root,
                )
                self.assertEqual(cached, resolved)
                self.assertEqual(mock_get.call_count, 2)

    def test_create_driver_uses_matched_chromedriver_and_auto_recovers_on_version_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "profile"
            fake_chrome = Path(tmp) / "chrome.exe"
            drv_151 = Path(tmp) / "v151" / "chromedriver.exe"
            drv_158 = Path(tmp) / "v158" / "chromedriver.exe"
            used_paths: list[str] = []

            def mismatch_then_ok(*, options=None, service=None):
                used_paths.append(str(getattr(service, "path", "")))
                if len(used_paths) == 1:
                    raise RuntimeError(
                        "session not created: This version of ChromeDriver only supports Chrome version 151\n"
                        "Current browser version is 158.0.8127.37"
                    )
                return MagicMock()

            with (
                patch("auth.veo_flow_auth.detect_veo_browser", return_value=("chrome", fake_chrome)),
                patch("auth.veo_flow_auth.clean_chrome_profile_locks"),
                patch("auth.veo_flow_auth.resolve_matching_chromedriver", side_effect=[drv_151, drv_158]) as mock_res,
                patch("selenium.webdriver.Chrome", side_effect=mismatch_then_ok),
            ):
                drv = create_veo_flow_chrome_driver(prof, headless=True, startup_timeout=5.0)
                self.assertIsNotNone(drv)
                self.assertEqual(used_paths, [str(drv_151), str(drv_158)])
                self.assertEqual(mock_res.call_count, 2)
                self.assertEqual(mock_res.call_args_list[1].kwargs["override_major"], 158)
                self.assertTrue(mock_res.call_args_list[1].kwargs["force_refresh"])


class TestVeoFlowHelpersAndMedia(unittest.TestCase):
    def test_prompt_parsing_output_paths_and_resume_scan(self) -> None:
        lines = parse_prompt_lines("  scene one \n\n scene two\n")
        self.assertEqual(lines, ["scene one", "scene two"])
        self.assertEqual(compose_veo_prompt("scene one", "4K cinematic"), "scene one, 4K cinematic")
        self.assertEqual(compose_veo_prompt("scene one, 4K cinematic", "4K cinematic"), "scene one, 4K cinematic")

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            p_single = build_veo_output_path(out_dir, 1, "Golden sunrise forest", variant_index=1, total_variants=1)
            self.assertTrue(p_single.name.startswith("Prompt0001_"))
            self.assertTrue(p_single.name.endswith(".mp4"))

            v1 = build_veo_output_path(out_dir, 2, "Ocean sunset", variant_index=1, total_variants=4)
            v2 = build_veo_output_path(out_dir, 2, "Ocean sunset", variant_index=2, total_variants=4)
            self.assertIn("Prompt0002_v1_", v1.name)
            self.assertIn("Prompt0002_v2_", v2.name)

            p_single.write_bytes(b"x" * 12000)
            v1.write_bytes(b"x" * 12000)
            # Only 1 of 2 needed for prompt 2, while prompt 1 has 1 file:
            self.assertEqual(scan_completed_prompt_ids(out_dir, outputs_per_prompt=1), {1, 2})
            self.assertEqual(scan_completed_prompt_ids(out_dir, outputs_per_prompt=2), set())

    def test_error_detection_and_model_matching(self) -> None:
        # Must NOT false-positive on Flow's free generation cost info
        self.assertFalse(is_veo_quota_exhausted("Quá trình tạo sẽ tốn 0 tín dụng"))
        self.assertFalse(is_veo_quota_exhausted("This generation will cost 0 credits"))
        self.assertTrue(is_veo_quota_exhausted("Bạn không đủ tín dụng để tạo video"))
        self.assertTrue(is_veo_quota_exhausted("You've reached your daily limit"))
        self.assertTrue(is_veo_quota_exhausted("Số dư còn 0 tín dụng"))

        self.assertTrue(is_veo_policy_error("Prompt violates safety policy"))
        self.assertFalse(is_veo_policy_error("Video is ready to download"))

        self.assertTrue(is_veo_queue_full_error("Too many concurrent generations, please wait until one finishes"))
        self.assertTrue(is_veo_queue_full_error("Hàng đợi đầy, tối đa 5 video"))
        self.assertFalse(is_veo_quota_exhausted("Too many concurrent generations, please wait until one finishes"))

        self.assertTrue(is_veo_unusual_activity_error("Chúng tôi phát hiện hoạt động bất thường từ tài khoản của bạn"))
        self.assertTrue(is_veo_unusual_activity_error("Không tạo được video lúc này, vui lòng thử lại"))
        self.assertTrue(is_veo_unusual_activity_error("Unusual activity detected. Failed to generate video."))
        self.assertFalse(is_veo_unusual_activity_error("Video is ready to download"))
        self.assertFalse(is_veo_unusual_activity_error("Quá trình tạo sẽ tốn 0 tín dụng"))

        url_v1 = "https://storage.googleapis.com/flow-vid/clip.mp4?id=abc123&Expires=111&Signature=sigA"
        url_v2 = "https://storage.googleapis.com/flow-vid/clip.mp4?id=abc123&Expires=999&Signature=sigB"
        url_other = "https://storage.googleapis.com/flow-vid/clip.mp4?id=other999&Expires=111&Signature=sigA"
        self.assertEqual(_normalize_media_url(url_v1), _normalize_media_url(url_v2))
        self.assertNotEqual(_normalize_media_url(url_v1), _normalize_media_url(url_other))
        ids_v1 = _video_item_identifiers({"key": url_v1, "src": url_v1})
        ids_v2 = _video_item_identifiers({"key": url_v2, "src": url_v2})
        self.assertTrue(bool(ids_v1 & ids_v2))

        tile_item = {
            "index": 0,
            "kind": "tile",
            "key": "tile_1",
            "src": "",
            "img_src": "https://lh3.googleusercontent.com/thumb1",
            "card_id": "media_1",
        }
        self.assertTrue(_is_video_item_ready(tile_item))
        self.assertEqual(
            _video_item_identifiers(tile_item),
            {"tile_1", "https://lh3.googleusercontent.com/thumb1", "media_1"},
        )

        jobs = [
            {"prompt_id": 1, "prompt_text": "Misty pine forest at sunrise", "final_prompt": "Misty pine forest at sunrise"},
            {"prompt_id": 2, "prompt_text": "Ocean waves crashing on cliff", "final_prompt": "Ocean waves crashing on cliff"},
        ]
        matched = _pick_matching_in_flight_job(jobs, {"prompt_hint": "Ocean waves crashing on cliff"})
        self.assertEqual(matched["prompt_id"], 2)
        fifo_fallback = _pick_matching_in_flight_job(jobs, {"prompt_hint": ""})
        self.assertEqual(fifo_fallback["prompt_id"], 1)

        self.assertTrue(is_veo_session_expired("https://accounts.google.com/v3/signin", ""))
        self.assertTrue(is_veo_session_expired("https://labs.google/fx/vi/tools/flow", "Sign in with Google"))
        self.assertFalse(is_veo_session_expired("https://labs.google/fx/vi/tools/flow", "Veo 3.1 - Lite"))

        desired = "Veo 3.1 - Lite [Lower Priority]"
        s_exact = match_model_option_score("Veo 3.1 - Lite [Lower Priority]", desired)
        s_lite = match_model_option_score("Veo 3.1 - Lite", desired)
        s_fast = match_model_option_score("Veo 3.1 - Fast", desired)
        self.assertGreater(s_exact, s_lite)
        self.assertGreater(s_lite, s_fast)

        self.assertTrue(is_lower_priority_veo_model(VEO_LOW_PRIORITY_FALLBACK_MODEL))
        self.assertTrue(is_lower_priority_veo_model("Veo 3.1 - Fast [Lower Priority]"))
        self.assertTrue(is_lower_priority_veo_model("Veo 3.1 - Lite (Low)"))
        self.assertFalse(is_lower_priority_veo_model("Veo 3.1 - Fast"))
        self.assertFalse(is_lower_priority_veo_model("Veo Flow 3.1 - Lite"))

        self.assertTrue(is_veo_credit_exhausted("Bạn không đủ tín dụng để tạo video"))
        self.assertFalse(is_veo_hard_quota_limit("Bạn không đủ tín dụng để tạo video"))
        self.assertTrue(is_veo_hard_quota_limit("You've reached your daily limit"))
        self.assertFalse(is_veo_credit_exhausted("You've reached your daily limit"))
        self.assertFalse(is_veo_credit_exhausted("Quá trình tạo sẽ tốn 0 tín dụng"))
        self.assertFalse(is_veo_hard_quota_limit("Quá trình tạo sẽ tốn 0 tín dụng"))

    def test_ensure_video_1080p_with_real_ffmpeg(self) -> None:
        ffmpeg_cmd, ffprobe_cmd = _resolve_media_tools()
        if not Path(ffmpeg_cmd).is_file() and not shutil.which("ffmpeg"):
            self.skipTest("FFmpeg is not installed on PATH or vendor/bin")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            low_res = root / "sample_320x180.mp4"
            cmd_low = [
                ffmpeg_cmd, "-hide_banner", "-y",
                "-f", "lavfi", "-i", "testsrc=size=320x180:rate=24",
                "-t", "1.0",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                str(low_res),
            ]
            r1 = subprocess.run(cmd_low, capture_output=True, check=False)
            self.assertEqual(r1.returncode, 0, msg=r1.stderr.decode("utf-8", errors="replace"))

            out_up = root / "upscaled_1080p.mp4"
            saved_p, w, h, upscaled = ensure_video_1080p(
                low_res,
                out_up,
                aspect_ratio="16:9",
                ensure_1080p_ffmpeg=True,
                ffmpeg_path=ffmpeg_cmd,
                ffprobe_path=ffprobe_cmd,
            )
            self.assertTrue(upscaled)
            self.assertEqual((w, h), (1920, 1080))
            info_up = probe_media(str(saved_p), ffprobe_cmd)
            self.assertEqual((info_up.width, info_up.height), (1920, 1080))

            # Passthrough check when already 1920x1080
            out_pass = root / "passthrough_1080p.mp4"
            saved_pass, pw, ph, upscaled_pass = ensure_video_1080p(
                saved_p,
                out_pass,
                aspect_ratio="16:9",
                ensure_1080p_ffmpeg=True,
                ffmpeg_path=ffmpeg_cmd,
                ffprobe_path=ffprobe_cmd,
            )
            self.assertFalse(upscaled_pass)
            self.assertEqual((pw, ph), (1920, 1080))
            self.assertTrue(saved_pass.is_file())


class TestVeoFlowMockedSelenium(unittest.TestCase):
    def test_wait_ignores_baseline_videos_and_returns_new_only(self) -> None:
        mock_driver = MagicMock()
        mock_driver.current_url = "https://labs.google/fx/vi/tools/flow/project/123"
        snap_baseline_and_new = [
            {"index": 0, "key": "old_vid_1", "src": "https://cdn/old.mp4", "ready_state": 4, "width": 1280, "height": 720},
            {"index": 1, "key": "new_vid_2", "src": "https://cdn/new.mp4", "ready_state": 4, "width": 1920, "height": 1080},
        ]
        # Sequence per poll: check_flow_page_errors -> snapshot_flow_videos -> is_flow_generating
        responses = [
            {"alerts": [], "body": "Veo 3.1 - Lite"},
            [{"index": 0, "key": "old_vid_1", "src": "https://cdn/old.mp4", "ready_state": 4}],
            [True, "generating"],
            {"alerts": [], "body": "Veo 3.1 - Lite"},
            snap_baseline_and_new,
            [False, ""],
        ]
        mock_driver.execute_script.side_effect = lambda *_args: responses.pop(0) if responses else []

        videos = wait_for_flow_videos_ready(
            mock_driver,
            baseline_keys={"old_vid_1"},
            expected_count=1,
            timeout=10.0,
            poll_interval=0.05,
        )
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]["key"], "new_vid_2")

    def test_wait_raises_quota_error_on_credit_exhaustion(self) -> None:
        mock_driver = MagicMock()
        mock_driver.current_url = "https://labs.google/fx/vi/tools/flow"
        mock_driver.execute_script.return_value = {
            "alerts": ["Bạn không đủ tín dụng để tạo thêm video."],
            "body": "Bạn không đủ tín dụng",
        }
        with self.assertRaises(VeoQuotaExceededError):
            wait_for_flow_videos_ready(mock_driver, baseline_keys=set(), expected_count=1, timeout=5.0)

    def test_download_detects_new_mp4_after_1080p_menu_click(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dl_dir = Path(tmp)
            mock_driver = MagicMock()

            def fake_exec(script, *args):
                if "clicked_download" in script:
                    return "clicked_download"
                if "opts" in str(args) or "1080p" in str(args):
                    target = dl_dir / "veo_flow_output_1080p.mp4"
                    target.write_bytes(b"0" * 20480)
                    return "1080p"
                return False

            mock_driver.execute_script.side_effect = fake_exec
            downloaded = download_flow_video_1080p(
                mock_driver,
                {"index": 0, "key": "k1", "src": "https://cdn/vid.mp4"},
                dl_dir,
                target_resolution="1080p",
                timeout=10.0,
            )
            self.assertEqual(downloaded.name, "veo_flow_output_1080p.mp4")
            self.assertGreater(downloaded.stat().st_size, 10240)

    def test_ensure_workspace_clicks_new_project_button_when_create_new_project(self) -> None:
        mock_driver = MagicMock()
        mock_driver.current_url = "https://flow.google.com/"
        state = {"clicked_new": False}

        def fake_exec(script, *args):
            if "button.new-project-button" in script and "doClick" in script:
                state["clicked_new"] = True
                return "Dự án mới"
            if "button.new-project-button" in script:
                return not state["clicked_new"]
            if "placeholder" in script and "search" in script:
                return True  # composer present even on dashboard to test anti-short-circuit!
            return False

        mock_driver.execute_script.side_effect = fake_exec
        ok = ensure_flow_project_workspace(
            mock_driver,
            start_url="https://flow.google.com/",
            create_new_project=True,
        )
        self.assertTrue(ok)
        self.assertTrue(state["clicked_new"])

    def test_apply_flow_settings_targets_angular_flow_toggles_without_escape(self) -> None:
        mock_driver = MagicMock()
        mock_driver.current_url = "https://flow.google.com/project/abc"
        mock_driver.switch_to = MagicMock()
        popover_state = {"open": False}
        toggle_calls: list[tuple[list[str], list[str]]] = []

        def fake_exec(script, *args):
            if ".settings-content" in script and "panel.querySelector" in script:
                return popover_state["open"]
            if "isSummaryText" in script and "bottomBtns" in script:
                popover_state["open"] = True
                return True
            if "flow-toggles" in script and len(args) == 2:
                group_targets, opt_targets = args
                toggle_calls.append((list(group_targets), list(opt_targets)))
                return opt_targets[0]
            if "Chọn nhóm mô hình" in script and "open_combo_js" not in script and ".cdk-overlay-container" not in script:
                return "Veo 3.1 - Lite [Lower Priority]"
            if ".cdk-overlay-backdrop" in script:
                popover_state["open"] = False
                return True
            return False

        mock_driver.execute_script.side_effect = fake_exec
        settings = VeoFlowSettings(
            model="Veo 3.1 - Lite [Lower Priority]",
            mode="ingredients",
            aspect_ratio="16:9",
            duration="8 giây",
            outputs_per_prompt=1,
        )
        applied = apply_flow_settings(mock_driver, settings)
        self.assertEqual(applied["type"], "video")
        self.assertEqual(applied["mode"], "thành phần")
        self.assertEqual(applied["aspect_ratio"], "16:9")
        self.assertEqual(applied["model"], "Veo 3.1 - Lite [Lower Priority]")
        self.assertEqual(applied["duration"], "8 giây")
        self.assertEqual(applied["outputs_per_prompt"], "x1")
        self.assertEqual(len(toggle_calls), 5)
        mock_driver.switch_to.active_element.send_keys.assert_not_called()

    def test_select_flow_model_picks_best_option_from_cdk_overlay(self) -> None:
        mock_driver = MagicMock()
        clicked_idx: list[int] = []

        def fake_exec(script, *args):
            if ".cdk-overlay-container" in script and "targetIdx" in script:
                clicked_idx.append(args[0])
                return True
            if ".cdk-overlay-container" in script:
                return [
                    {"idx": 0, "text": "Veo 3.1 - Lite [Lower Priority]"},
                    {"idx": 1, "text": "Veo 3.1 - Fast"},
                    {"idx": 2, "text": "Veo 3.1 - Quality"},
                ]
            if "modelBtn.click()" in script:
                return True
            if "Chọn nhóm mô hình" in script:
                return "Veo 3.1 - Lite [Lower Priority]"
            return ""

        mock_driver.execute_script.side_effect = fake_exec
        chosen = _select_flow_model(mock_driver, "Veo 3.1 - Fast")
        self.assertEqual(chosen, "Veo 3.1 - Fast")
        self.assertEqual(clicked_idx, [1])

    def test_download_right_click_context_menu_on_tile_and_stamps_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dl_dir = Path(tmp)
            mock_driver = MagicMock()
            state = {"ctx_sent": False, "stamped": False}

            def fake_exec(script, *args):
                if "combined[targetIdx]" in script and "hasAttribute" not in script and "contextmenu" not in script and "clicked_download" not in script:
                    return None
                if "contextmenu" in script:
                    state["ctx_sent"] = True
                    return True
                if ".cdk-overlay-container" in script and "mat-mdc-menu-item" in script and "arguments" not in script:
                    return state["ctx_sent"]
                if "cleanLabel" in script and len(args) >= 2 and "download" in str(args):
                    return ["Tải xuống", True]
                if "cleanLabel" in script and len(args) >= 2 and "1080p" in str(args):
                    target = dl_dir / "veo_right_click_1080p.mp4"
                    target.write_bytes(b"1" * 20480)
                    return ["Đã nâng cấp (1080p)", False]
                if "vlsVeoDownloaded" in script:
                    state["stamped"] = True
                    return True
                return False

            mock_driver.execute_script.side_effect = fake_exec
            downloaded = download_flow_video_1080p(
                mock_driver,
                {"index": 0, "kind": "tile", "key": "tile_1", "src": "", "img_src": "https://lh3.googleusercontent.com/t1", "card_id": "tile_1"},
                dl_dir,
                target_resolution="1080p",
                timeout=10.0,
            )
            self.assertEqual(downloaded.name, "veo_right_click_1080p.mp4")
            self.assertTrue(state["ctx_sent"])
            self.assertTrue(state["stamped"])

    def test_check_flow_page_errors_unusual_activity_and_known_failed_card_guard(self) -> None:
        mock_driver = MagicMock()
        mock_driver.current_url = "https://flow.google.com/project/xyz"
        mock_driver.execute_script.side_effect = [
            {"alerts": ["Phát hiện hoạt động bất thường, vui lòng thử lại"], "body": "", "failedCardCount": 0, "failedCardSnippet": ""},
            {"alerts": [], "body": "", "failedCardCount": 2, "failedCardSnippet": "Không tạo được video"},
            {"alerts": [], "body": "", "failedCardCount": 1, "failedCardSnippet": "Không tạo được video"},
        ]

        kind1, msg1 = check_flow_page_errors(mock_driver, known_failed_cards=1)
        self.assertEqual(kind1, "unusual_activity")
        self.assertIn("hoạt động bất thường", msg1.lower())

        kind2, msg2 = check_flow_page_errors(mock_driver, known_failed_cards=1)
        self.assertEqual(kind2, "unusual_activity")
        self.assertIn("Không tạo được video", msg2)

        # Existing known failed card after F5 must NOT re-trigger F5 loop
        kind3, msg3 = check_flow_page_errors(mock_driver, known_failed_cards=1)
        self.assertEqual((kind3, msg3), ("", ""))

    def test_recover_flow_workspace_via_f5_refreshes_and_reapplies_settings(self) -> None:
        mock_driver = MagicMock()
        mock_driver.current_url = "https://flow.google.com/project/xyz"
        mock_settings = VeoFlowSettings(model="Veo 3.1 - Lite [Lower Priority]")

        with (
            patch("auth.veo_flow_generation.time.sleep", return_value=None),
            patch("auth.veo_flow_generation.wait_for_veo_flow_login", return_value=(True, "u@gmail.com", "OK")),
            patch("auth.veo_flow_generation.has_interactive_captcha_challenge", return_value=False),
            patch("auth.veo_flow_generation.ensure_flow_project_workspace", return_value=True) as mock_ws,
            patch("auth.veo_flow_generation.apply_flow_settings", return_value={"model": "Veo 3.1 - Lite [Lower Priority]"}) as mock_cfg,
        ):
            ok = recover_flow_workspace_via_f5(mock_driver, mock_settings, start_url="https://flow.google.com/")

        self.assertTrue(ok)
        mock_driver.refresh.assert_called_once()
        mock_ws.assert_called_once()
        mock_cfg.assert_called_once()

    def test_batch_runner_5_prompt_pipeline_harvests_and_refills_without_unbound_local(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prof = root / "profile"
            (prof / "Default" / "Network").mkdir(parents=True, exist_ok=True)
            (prof / "Local State").write_text("{}", encoding="utf-8")
            (prof / "Default" / "Network" / "Cookies").write_bytes(b"sqlite")
            out_dir = root / "output"

            acc = VeoFlowAccount(
                account_id="veo_1",
                name="Veo 1",
                email="u@gmail.com",
                profile_dir=str(prof),
                auth_mode="profile",
                enabled=True,
            )
            prompts = [(i, f"Scenic travel prompt {i}", None) for i in range(1, 7)]
            settings = VeoFlowSettings(pipeline_size=5, generation_timeout=30.0, download_timeout=10.0)
            runner = VeoFlowBatchRunnerThread(acc_list := [acc], prompts, out_dir, settings, concurrency=1, headless=True)
            del acc_list

            events: list[tuple[str, int]] = []
            logs: list[str] = []
            finished: list[tuple[bool, str]] = []
            runner.log_signal.connect(logs.append, Qt.DirectConnection)
            runner.batch_finished_signal.connect(lambda ok, msg: finished.append((ok, msg)), Qt.DirectConnection)

            submitted_ids: list[int] = []
            snap_phase = {"after_batch_one": False}
            mock_driver = MagicMock()

            def fake_fill(_drv, txt):
                pid = int(txt.rsplit(" ", 1)[-1])
                submitted_ids.append(pid)
                events.append(("submit", pid))
                return True

            def fake_snapshot(_drv):
                if not submitted_ids:
                    return []
                if not snap_phase["after_batch_one"]:
                    snap_phase["after_batch_one"] = True
                    ready_pids = [submitted_ids[0]]
                else:
                    ready_pids = list(submitted_ids)
                return [
                    {
                        "index": idx,
                        "kind": "tile",
                        "key": f"tile_{pid}",
                        "src": "",
                        "img_src": f"https://cdn.example/tile_{pid}.jpg",
                        "card_id": f"card_{pid}",
                        "prompt_hint": f"Scenic travel prompt {pid}",
                    }
                    for idx, pid in enumerate(ready_pids)
                ]

            def fake_download(_drv, v_item, dl_dir, **_kwargs):
                pid = int(str(v_item["key"]).split("_")[1])
                raw = Path(dl_dir) / f"raw_{pid}.mp4"
                raw.write_bytes(b"0" * 20480)
                return raw

            def fake_ensure_1080p(raw_dl, dest_path, **_kwargs):
                shutil.copy2(raw_dl, dest_path)
                pid = int(Path(dest_path).name[6:10])
                events.append(("save", pid))
                return Path(dest_path), 1920, 1080, False

            with (
                patch("auth.veo_flow_generation.create_veo_flow_chrome_driver", return_value=mock_driver),
                patch("auth.veo_flow_generation.wait_for_veo_flow_login", return_value=(True, "u@gmail.com", "OK")),
                patch("auth.veo_flow_generation._has_new_project_button", return_value=False),
                patch("auth.veo_flow_generation.ensure_flow_project_workspace", return_value=True),
                patch("auth.veo_flow_generation.apply_flow_settings", return_value={"outputs_per_prompt": "x1"}),
                patch("auth.veo_flow_generation.fill_flow_prompt", side_effect=fake_fill),
                patch("auth.veo_flow_generation.submit_flow_prompt", return_value=True),
                patch("auth.veo_flow_generation._wait_composer_cleared"),
                patch("auth.veo_flow_generation.check_flow_page_errors", return_value=("", "")),
                patch("auth.veo_flow_generation.count_flow_failed_cards", return_value=(0, "")),
                patch("auth.veo_flow_generation.snapshot_flow_videos", side_effect=fake_snapshot),
                patch("auth.veo_flow_generation.download_flow_video_1080p", side_effect=fake_download),
                patch("auth.veo_flow_generation.ensure_video_1080p", side_effect=fake_ensure_1080p),
                patch("auth.veo_flow_generation.time.sleep", return_value=None),
            ):
                runner.run()

            self.assertEqual(finished, [(True, "Hoàn tất Farm Veo 3: 6/6 prompt thành công, 0 lỗi.")])
            self.assertEqual(events[:7], [
                ("submit", 1),
                ("submit", 2),
                ("submit", 3),
                ("submit", 4),
                ("submit", 5),
                ("save", 1),
                ("submit", 6),
            ])
            self.assertEqual(sorted(pid for kind, pid in events if kind == "save"), [1, 2, 3, 4, 5, 6])
            self.assertFalse(any("cannot access local variable" in line for line in logs))

    def test_check_flow_page_errors_ignores_static_zero_credit_body_and_separates_limits(self) -> None:
        mock_driver = MagicMock()
        mock_driver.current_url = "https://flow.google.com/project/xyz"
        mock_driver.execute_script.side_effect = [
            {
                "alerts": [],
                "dialogs": [],
                "body": "Skip to main content\nVeo 3.1 - Lite [Lower Priority]\nCòn 0 tín dụng\nHết tín dụng\nNâng cấp gói",
                "failedCardCount": 0,
                "failedCardSnippet": "",
            },
            {
                "alerts": [],
                "dialogs": [],
                "body": "Skip to main content\nVeo 3.1 - Lite [Lower Priority]\nYou've reached your daily limit for today",
                "failedCardCount": 0,
                "failedCardSnippet": "",
            },
            {
                "alerts": ["Bạn không đủ tín dụng để tạo video"],
                "dialogs": [],
                "body": "Skip to main content",
                "failedCardCount": 0,
                "failedCardSnippet": "",
            },
            {
                "alerts": [],
                "dialogs": ["Not enough credits. Upgrade to continue"],
                "body": "Skip to main content",
                "failedCardCount": 0,
                "failedCardSnippet": "",
            },
        ]

        # Static 0-credit text in body without active alert/dialog must NOT abort
        self.assertEqual(check_flow_page_errors(mock_driver), ("", ""))

        # Hard daily limit in body returns "quota" with the matching limit line (not "Skip to main content")
        kind_q, msg_q = check_flow_page_errors(mock_driver)
        self.assertEqual(kind_q, "quota")
        self.assertIn("You've reached your daily limit", msg_q)
        self.assertNotIn("Skip to main content", msg_q)

        # Active toast vs modal dialog credit warnings
        kind_c, msg_c = check_flow_page_errors(mock_driver)
        self.assertEqual(kind_c, "credits")
        self.assertIn("không đủ tín dụng", msg_c.lower())

        kind_d, msg_d = check_flow_page_errors(mock_driver)
        self.assertEqual(kind_d, "credits_dialog")
        self.assertIn("Not enough credits", msg_d)

    def test_batch_runner_continues_on_zero_credit_account_with_lite_lower_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prof = root / "profile"
            (prof / "Default" / "Network").mkdir(parents=True, exist_ok=True)
            (prof / "Local State").write_text("{}", encoding="utf-8")
            (prof / "Default" / "Network" / "Cookies").write_bytes(b"sqlite")
            out_dir = root / "output"

            acc = VeoFlowAccount(
                account_id="veo_1",
                name="Veo 1",
                email="duchieuu204@gmail.com",
                profile_dir=str(prof),
                auth_mode="profile",
                enabled=True,
            )
            prompts = [(1, "Antelope Canyon sunlit walls", None), (2, "Grand Canyon sunset cliffs", None)]
            settings = VeoFlowSettings(model=VEO_LOW_PRIORITY_FALLBACK_MODEL, pipeline_size=2)
            runner = VeoFlowBatchRunnerThread([acc], prompts, out_dir, settings, concurrency=1, headless=True)

            logs: list[str] = []
            finished: list[tuple[bool, str]] = []
            submitted_pids: list[int] = []
            runner.log_signal.connect(logs.append, Qt.DirectConnection)
            runner.batch_finished_signal.connect(lambda ok, msg: finished.append((ok, msg)), Qt.DirectConnection)

            def fake_fill(_drv, txt):
                submitted_pids.append(1 if "Antelope" in txt else 2)
                return True

            def fake_snapshot(_drv):
                return [
                    {
                        "index": idx,
                        "kind": "tile",
                        "key": f"tile_{pid}",
                        "src": "",
                        "img_src": f"https://cdn.example/tile_{pid}.jpg",
                        "card_id": f"card_{pid}",
                        "prompt_hint": "Antelope Canyon sunlit walls" if pid == 1 else "Grand Canyon sunset cliffs",
                    }
                    for idx, pid in enumerate(submitted_pids)
                ]

            def fake_download(_drv, v_item, dl_dir, **_kwargs):
                pid = int(str(v_item["key"]).split("_")[1])
                raw = Path(dl_dir) / f"raw_{pid}.mp4"
                raw.write_bytes(b"0" * 20480)
                return raw

            def fake_ensure_1080p(raw_dl, dest_path, **_kwargs):
                shutil.copy2(raw_dl, dest_path)
                return Path(dest_path), 1920, 1080, False

            with (
                patch("auth.veo_flow_generation.create_veo_flow_chrome_driver", return_value=MagicMock()),
                patch("auth.veo_flow_generation.wait_for_veo_flow_login", return_value=(True, "duchieuu204@gmail.com", "OK")),
                patch("auth.veo_flow_generation._has_new_project_button", return_value=False),
                patch("auth.veo_flow_generation.ensure_flow_project_workspace", return_value=True),
                patch("auth.veo_flow_generation.apply_flow_settings", return_value={"model": VEO_LOW_PRIORITY_FALLBACK_MODEL, "outputs_per_prompt": "x1"}),
                patch("auth.veo_flow_generation.fill_flow_prompt", side_effect=fake_fill),
                patch("auth.veo_flow_generation.submit_flow_prompt", return_value=True),
                patch("auth.veo_flow_generation._wait_composer_cleared", return_value=True),
                patch("auth.veo_flow_generation.check_flow_page_errors", return_value=("credits", "Tài khoản hết tín dụng Veo: Hết tín dụng / Còn 0 tín dụng")),
                patch("auth.veo_flow_generation.count_flow_failed_cards", return_value=(0, "")),
                patch("auth.veo_flow_generation.snapshot_flow_videos", side_effect=fake_snapshot),
                patch("auth.veo_flow_generation.download_flow_video_1080p", side_effect=fake_download),
                patch("auth.veo_flow_generation.ensure_video_1080p", side_effect=fake_ensure_1080p),
                patch("auth.veo_flow_generation.time.sleep", return_value=None),
            ):
                runner.run()

            self.assertEqual(finished, [(True, "Hoàn tất Farm Veo 3: 2/2 prompt thành công, 0 lỗi.")])
            self.assertEqual(submitted_pids, [1, 2])
            self.assertTrue(any("0 tín dụng" in line and "tiếp tục farm" in line for line in logs))

    def test_batch_runner_switches_paid_model_to_lite_lower_priority_on_credit_exhaustion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prof = root / "profile"
            (prof / "Default" / "Network").mkdir(parents=True, exist_ok=True)
            (prof / "Local State").write_text("{}", encoding="utf-8")
            (prof / "Default" / "Network" / "Cookies").write_bytes(b"sqlite")
            out_dir = root / "output"

            acc = VeoFlowAccount(
                account_id="veo_1",
                name="Veo 1",
                email="u@gmail.com",
                profile_dir=str(prof),
                auth_mode="profile",
                enabled=True,
            )
            prompts = [(1, "Prompt Alpha", None), (2, "Prompt Beta", None)]
            settings = VeoFlowSettings(model="Veo 3.1 - Fast", pipeline_size=2)
            runner = VeoFlowBatchRunnerThread([acc], prompts, out_dir, settings, concurrency=1, headless=True)

            finished: list[tuple[bool, str]] = []
            applied_models: list[str] = []
            submitted: list[int] = []
            state = {"switched": False}
            runner.batch_finished_signal.connect(lambda ok, msg: finished.append((ok, msg)), Qt.DirectConnection)

            def fake_apply(_drv, cfg, **_kwargs):
                applied_models.append(cfg.model)
                if is_lower_priority_veo_model(cfg.model):
                    state["switched"] = True
                return {"model": cfg.model, "outputs_per_prompt": "x1"}

            def fake_fill(_drv, txt):
                pid = 1 if "Alpha" in txt else 2
                if state["switched"]:
                    submitted.append(pid)
                return True

            def fake_check(_drv, **_kwargs):
                if not state["switched"]:
                    return ("credits_dialog", "Tài khoản hết tín dụng Veo: Not enough credits")
                return ("", "")

            def fake_snapshot(_drv):
                return [
                    {
                        "index": idx,
                        "kind": "tile",
                        "key": f"tile_{pid}",
                        "src": "",
                        "img_src": f"https://cdn.example/tile_{pid}.jpg",
                        "card_id": f"card_{pid}",
                        "prompt_hint": "Prompt Alpha" if pid == 1 else "Prompt Beta",
                    }
                    for idx, pid in enumerate(submitted)
                ]

            def fake_download(_drv, v_item, dl_dir, **_kwargs):
                pid = int(str(v_item["key"]).split("_")[1])
                raw = Path(dl_dir) / f"raw_{pid}.mp4"
                raw.write_bytes(b"0" * 20480)
                return raw

            def fake_ensure_1080p(raw_dl, dest_path, **_kwargs):
                shutil.copy2(raw_dl, dest_path)
                return Path(dest_path), 1920, 1080, False

            with (
                patch("auth.veo_flow_generation.create_veo_flow_chrome_driver", return_value=MagicMock()),
                patch("auth.veo_flow_generation.wait_for_veo_flow_login", return_value=(True, "u@gmail.com", "OK")),
                patch("auth.veo_flow_generation._has_new_project_button", return_value=False),
                patch("auth.veo_flow_generation.ensure_flow_project_workspace", return_value=True),
                patch("auth.veo_flow_generation.apply_flow_settings", side_effect=fake_apply),
                patch("auth.veo_flow_generation._dismiss_flow_dialogs"),
                patch("auth.veo_flow_generation.fill_flow_prompt", side_effect=fake_fill),
                patch("auth.veo_flow_generation.submit_flow_prompt", return_value=True),
                patch("auth.veo_flow_generation._wait_composer_cleared", return_value=True),
                patch("auth.veo_flow_generation.check_flow_page_errors", side_effect=fake_check),
                patch("auth.veo_flow_generation.count_flow_failed_cards", return_value=(0, "")),
                patch("auth.veo_flow_generation.snapshot_flow_videos", side_effect=fake_snapshot),
                patch("auth.veo_flow_generation.download_flow_video_1080p", side_effect=fake_download),
                patch("auth.veo_flow_generation.ensure_video_1080p", side_effect=fake_ensure_1080p),
                patch("auth.veo_flow_generation.time.sleep", return_value=None),
            ):
                runner.run()

            self.assertEqual(applied_models, ["Veo 3.1 - Fast", VEO_LOW_PRIORITY_FALLBACK_MODEL])
            self.assertEqual(submitted, [1, 2])
            self.assertEqual(finished, [(True, "Hoàn tất Farm Veo 3: 2/2 prompt thành công, 0 lỗi.")])

    def test_batch_runner_aborts_cleanly_when_lower_priority_fallback_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prof = root / "profile"
            (prof / "Default" / "Network").mkdir(parents=True, exist_ok=True)
            (prof / "Local State").write_text("{}", encoding="utf-8")
            (prof / "Default" / "Network" / "Cookies").write_bytes(b"sqlite")
            out_dir = root / "output"

            acc = VeoFlowAccount(
                account_id="veo_1",
                name="Veo 1",
                email="u@gmail.com",
                profile_dir=str(prof),
                auth_mode="profile",
                enabled=True,
            )
            prompts = [(1, "Prompt Alpha", None)]
            settings = VeoFlowSettings(model="Veo 3.1 - Fast", pipeline_size=1)
            runner = VeoFlowBatchRunnerThread([acc], prompts, out_dir, settings, concurrency=1, headless=True)

            acc_statuses: list[tuple[str, str]] = []
            finished: list[tuple[bool, str]] = []
            runner.account_status_signal.connect(lambda _aid, st, _msg: acc_statuses.append((_aid, st)), Qt.DirectConnection)
            runner.batch_finished_signal.connect(lambda ok, msg: finished.append((ok, msg)), Qt.DirectConnection)

            with (
                patch("auth.veo_flow_generation.create_veo_flow_chrome_driver", return_value=MagicMock()),
                patch("auth.veo_flow_generation.wait_for_veo_flow_login", return_value=(True, "u@gmail.com", "OK")),
                patch("auth.veo_flow_generation._has_new_project_button", return_value=False),
                patch("auth.veo_flow_generation.ensure_flow_project_workspace", return_value=True),
                patch("auth.veo_flow_generation.apply_flow_settings", return_value={"model": "Veo 3.1 - Lite", "outputs_per_prompt": "x1"}),
                patch("auth.veo_flow_generation._dismiss_flow_dialogs"),
                patch("auth.veo_flow_generation.fill_flow_prompt", return_value=True),
                patch("auth.veo_flow_generation.submit_flow_prompt", return_value=True),
                patch("auth.veo_flow_generation._wait_composer_cleared", return_value=False),
                patch("auth.veo_flow_generation.check_flow_page_errors", return_value=("credits_dialog", "Tài khoản hết tín dụng Veo: Upgrade to continue")),
                patch("auth.veo_flow_generation.count_flow_failed_cards", return_value=(0, "")),
                patch("auth.veo_flow_generation.snapshot_flow_videos", return_value=[]),
                patch("auth.veo_flow_generation.time.sleep", return_value=None),
            ):
                runner.run()

            self.assertIn(("veo_1", "quota"), acc_statuses)
            self.assertEqual(finished, [(True, "Hoàn tất Farm Veo 3: 0/1 prompt thành công, 0 lỗi.")])


class TestVeoFlowStudioUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        cls.app = QApplication.instance() or QApplication([])

    def test_ui_prompt_badges_settings_and_table_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = VeoFlowAccountStore(root / "accounts.json", profiles_dir=root / "profiles")
            acc = store.import_from_json(
                '[{"name": "SID", "value": "tok123", "domain": ".google.com"}]',
                default_name="Veo 1",
                default_email="farm1@gmail.com",
            )
            settings = AppSettings()
            page = VeoFlowStudioPage(settings, account_store=store)

            self.assertEqual(page.badge_total.text(), "📋 Tổng 0")
            page.prompt.setPlainText("Cinematic sunrise\nMisty mountains")
            self.assertEqual(page.badge_total.text(), "📋 Tổng 2")
            self.assertEqual(page.badge_remaining.text(), "⏳ Còn 2")
            self.assertEqual(page.overall_progress.format(), "0 / 2 video (0.0%)")

            # Verify settings persistence
            self.assertEqual(page.pipeline_spin.value(), 5)
            self.assertEqual(settings.veo_flow_pipeline_size, 5)
            page.pipeline_spin.setValue(4)
            page.model_combo.setCurrentText("Veo 3.1 - Fast")
            page.resolution_combo.setCurrentText("1080p")
            page.outputs_combo.setCurrentIndex(page.outputs_combo.findData(4))
            page.aspect_ratio_combo.setCurrentText("9:16")
            self.assertEqual(settings.veo_flow_pipeline_size, 4)
            self.assertEqual(page._collect_flow_settings().pipeline_size, 4)
            self.assertEqual(settings.veo_flow_model, "Veo 3.1 - Fast")
            self.assertEqual(settings.veo_flow_resolution, "1080p")
            self.assertEqual(settings.veo_flow_outputs_per_prompt, 4)
            self.assertEqual(settings.veo_flow_aspect_ratio, "9:16")

            # Verify realtime status styling
            page._update_account_realtime_row(acc.account_id, "running", "▶ Đang chạy tạo video")
            st_item = page.accounts_table.item(0, 4)
            self.assertEqual(st_item.background().color().name(), "#ecfdf5")

            page._update_account_realtime_row(acc.account_id, "quota", "⛔ Hết tín dụng")
            self.assertEqual(st_item.background().color().name(), "#fee2e2")
            self.assertIn("Hết tín dụng", page.viewing_status_label.text())

            fake_login_thread = MagicMock()
            fake_login_thread.isRunning.return_value = True
            page._login_threads[acc.account_id] = fake_login_thread
            self.assertEqual(page._running_login_account_names([acc]), ["Veo 1"])
            page._login_threads.pop(acc.account_id, None)

            # Clear UI
            page._clear_ui()
            self.assertEqual(page.prompt.toPlainText(), "")
            self.assertEqual(page.badge_total.text(), "📋 Tổng 0")
            page.shutdown()

    def test_main_window_registers_veo_flow_studio(self) -> None:
        from main import MainWindow

        win = MainWindow()
        try:
            nav_items = [win.navigation.item(i).text() for i in range(win.navigation.count())]
            self.assertIn("Veo 3 Flow Studio (Farm Video)", nav_items)
            self.assertEqual(nav_items[-1], "Veo 3 Flow Studio (Farm Video)")
            self.assertEqual(win.pages.count(), len(nav_items))
            idx = nav_items.index("Veo 3 Flow Studio (Farm Video)")
            self.assertIsInstance(win.pages.widget(idx), VeoFlowStudioPage)
        finally:
            win.veo_flow_studio.shutdown()
            win.close()


if __name__ == "__main__":
    unittest.main()
