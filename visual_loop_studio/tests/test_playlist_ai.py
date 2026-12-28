from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from playlist_ai.core.file_namer import resolve_output_file_path, sanitize_title_for_filename
from playlist_ai.core.job_queue import JobQueueManager, JobState, PlaylistBatchRunner
from playlist_ai.core.prompt_parser import parse_and_map_prompts
from playlist_ai.core.prompt_parser import MappedItem, parse_and_map_prompts
from playlist_ai.core.track_scanner import TrackInfo, natural_sort_key, scan_mp3_folder
from playlist_ai.providers.base import CookieExpiredError, IProvider, ProviderError
from playlist_ai.providers.muse_provider import MuseProvider
from playlist_ai.providers.wan_provider import WanProvider


class TestPlaylistAI(unittest.TestCase):
    def test_natural_sort_key(self):
        p1 = Path("1. Bài hát A.mp3")
        p2 = Path("2. Bài hát B.mp3")
        p10 = Path("10. Bài hát C.mp3")

        items = [p10, p1, p2]
        sorted_items = sorted(items, key=natural_sort_key)
        self.assertEqual(sorted_items, [p1, p2, p10])

    def test_sanitize_title_for_filename(self):
        # Giữ nguyên tiếng Việt có dấu, loại bỏ ký tự cấm: \ / : * ? " < > |
        raw = 'Lời Xin Lỗi Vụng Về: "Phần 1" / 2026? * <Hot> |'
        sanitized = sanitize_title_for_filename(raw)
        self.assertEqual(sanitized, "Lời Xin Lỗi Vụng Về Phần 1 2026 Hot")

        # Cắt ngắn nếu quá dài
        very_long = "A" * 200
        self.assertLessEqual(len(sanitize_title_for_filename(very_long, max_length=50)), 50)

        # Fallback nếu rỗng
        self.assertEqual(sanitize_title_for_filename("???"), "Untitled")

    def test_resolve_output_file_path(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            out_dir = Path(tmp_dir)
            title = "Bài Hát Hay"

            # 1. Chưa có file nào
            p1, is_skip = resolve_output_file_path(out_dir, title, conflict_mode="suffix")
            self.assertFalse(is_skip)
            self.assertEqual(p1.name, "Bài Hát Hay.mp4")

            # Tạo file giả lập
            p1.touch()

            # 2. Xung đột với mode "suffix"
            p2, is_skip2 = resolve_output_file_path(out_dir, title, conflict_mode="suffix")
            self.assertFalse(is_skip2)
            self.assertEqual(p2.name, "Bài Hát Hay_2.mp4")
            p2.touch()

            p3, _ = resolve_output_file_path(out_dir, title, conflict_mode="suffix")
            self.assertEqual(p3.name, "Bài Hát Hay_3.mp4")

            # 3. Xung đột với mode "overwrite"
            p_ov, is_skip_ov = resolve_output_file_path(out_dir, title, conflict_mode="overwrite")
            self.assertFalse(is_skip_ov)
            self.assertEqual(p_ov.name, "Bài Hát Hay.mp4")

            # 4. Xung đột với mode "skip"
            p_sk, is_skip_sk = resolve_output_file_path(out_dir, title, conflict_mode="skip")
            self.assertTrue(is_skip_sk)
            self.assertEqual(p_sk.name, "Bài Hát Hay.mp4")

    def test_prompt_parser_equal(self):
        tracks = [
            TrackInfo(file_path=Path("track1.mp3"), title="Tình Đơn Phương"),
            TrackInfo(file_path=Path("track2.mp3"), title="Mưa Bão"),
        ]
        prompts = "lofi anime room, rainy window\nsunset coastline, warm breeze"

        mapped, p_count, t_count, warn = parse_and_map_prompts(
            prompt_text=prompts,
            tracks=tracks,
            template='{prompt}, mood theo bài hát "{title}"',
            use_template=True,
        )

        self.assertEqual(p_count, 2)
        self.assertEqual(t_count, 2)
        self.assertIsNone(warn)
        self.assertEqual(len(mapped), 2)
        self.assertEqual(mapped[0].final_prompt, 'lofi anime room, rainy window, mood theo bài hát "Tình Đơn Phương"')
        self.assertEqual(mapped[1].final_prompt, 'sunset coastline, warm breeze, mood theo bài hát "Mưa Bão"')

    def test_prompt_parser_mismatch_loop(self):
        # 1 prompt cho 3 bài -> Lặp vòng
        tracks = [
            TrackInfo(file_path=Path("1.mp3"), title="Bài 1"),
            TrackInfo(file_path=Path("2.mp3"), title="Bài 2"),
            TrackInfo(file_path=Path("3.mp3"), title="Bài 3"),
        ]
        prompts = "prompt duy nhat"

        mapped, p_count, t_count, warn = parse_and_map_prompts(
            prompt_text=prompts,
            tracks=tracks,
            use_template=False,
            mismatch_mode="loop",
        )
        self.assertEqual(p_count, 1)
        self.assertEqual(t_count, 3)
        self.assertEqual(len(mapped), 3)
        self.assertEqual(mapped[0].final_prompt, "prompt duy nhat")
        self.assertEqual(mapped[1].final_prompt, "prompt duy nhat")
        self.assertEqual(mapped[2].final_prompt, "prompt duy nhat")

    def test_prompt_parser_mismatch_last(self):
        # 2 prompt cho 3 bài -> Bài 3 dùng prompt cuối (prompt 2)
        tracks = [
            TrackInfo(file_path=Path("1.mp3"), title="Bài 1"),
            TrackInfo(file_path=Path("2.mp3"), title="Bài 2"),
            TrackInfo(file_path=Path("3.mp3"), title="Bài 3"),
        ]
        prompts = "prompt A\nprompt B"

        mapped, p_count, t_count, _ = parse_and_map_prompts(
            prompt_text=prompts,
            tracks=tracks,
            use_template=False,
            mismatch_mode="last",
        )
        self.assertEqual(mapped[0].final_prompt, "prompt A")
        self.assertEqual(mapped[1].final_prompt, "prompt B")
        self.assertEqual(mapped[2].final_prompt, "prompt B")

    def test_prompt_parser_excess_prompts(self):
        # 3 prompt cho 2 bài -> Bỏ prompt 3 và cảnh báo
        tracks = [
            TrackInfo(file_path=Path("1.mp3"), title="Bài 1"),
            TrackInfo(file_path=Path("2.mp3"), title="Bài 2"),
        ]
        prompts = "prompt 1\nprompt 2\nprompt 3"

        mapped, p_count, t_count, warn = parse_and_map_prompts(
            prompt_text=prompts,
            tracks=tracks,
            use_template=False,
        )
        self.assertEqual(p_count, 3)
        self.assertEqual(t_count, 2)
        self.assertEqual(len(mapped), 2)
        self.assertIn("1 prompt thừa", warn or "")

    def test_job_queue_persistence(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            state_file = Path(tmp_dir) / "test_jobs.json"
            qm = JobQueueManager(state_file=state_file)

            tracks = [TrackInfo(file_path=Path("t1.mp3"), title="Song 1")]
            mapped, _, _, _ = parse_and_map_prompts("prompt 1", tracks, use_template=False)

            qm.set_jobs_from_mapped_items(mapped, provider_key="wan")
            self.assertEqual(len(qm.jobs), 1)
            self.assertEqual(qm.jobs[0].track_title, "Song 1")
            self.assertEqual(qm.jobs[0].provider_key, "wan")

            # Test đổi provider cho các bài pending
            qm.update_pending_provider("muse")
            self.assertEqual(qm.jobs[0].provider_key, "muse")

            # Test load lại từ file (resume)
            qm2 = JobQueueManager(state_file=state_file)
            self.assertEqual(len(qm2.jobs), 1)
            self.assertEqual(qm2.jobs[0].provider_key, "muse")

    def test_wan_provider_interface(self):
        wan = WanProvider(comfyui_url="http://127.0.0.1:8188")
        self.assertEqual(wan.key, "wan")
        self.assertIn("Wan 2.2 Local", wan.display_name)

    def test_muse_provider_interface(self):
        cookie = '[{"name": "session", "value": "12345", "domain": ".muse.ai"}]'
        muse = MuseProvider(cookie_raw=cookie)
        self.assertEqual(muse.key, "muse")
        self.assertEqual(muse.display_name, "Muse AI (Cookie)")

        muse.update_cookie("new_cookie_val")
        self.assertEqual(muse._cookie_raw, "new_cookie_val")

    def test_wan_dimension_snap(self):
        from playlist_ai.providers.wan_provider import snap_dim_to_32

        # 1080 -> 1088 (1088 % 32 == 0)
        self.assertEqual(snap_dim_to_32(1080), 1088)
        self.assertEqual(snap_dim_to_32(1088) % 32, 0)

        # 1920 -> 1920 (1920 % 32 == 0)
        self.assertEqual(snap_dim_to_32(1920), 1920)
        self.assertEqual(snap_dim_to_32(1920) % 32, 0)

        # 720 -> 704 (704 % 32 == 0)
        self.assertEqual(snap_dim_to_32(720), 704)
        self.assertEqual(snap_dim_to_32(720) % 32, 0)

        # Dưới 256 px -> tự động nâng lên tối thiểu 256 px
        self.assertEqual(snap_dim_to_32(100), 256)

    def test_extract_video_thumbnail_mock(self):
        from playlist_ai.core.job_queue import extract_video_thumbnail

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            vid = tmp / "test.mp4"
            vid.write_bytes(b"x" * 20000)
            thumb = tmp / "test.png"

            with patch("subprocess.run") as mock_run:
                def fake_run(cmd, **kwargs):
                    thumb.write_bytes(b"png_data")
                    m = MagicMock()
                    m.returncode = 0
                    return m

                mock_run.side_effect = fake_run
                ok = extract_video_thumbnail(vid, thumb, timestamp_sec=1.0)
                self.assertTrue(ok)
                self.assertTrue(thumb.is_file())

    def test_search_youtube_first_video_parses_json(self):
        from playlist_ai.core.youtube_thumb import search_youtube_first_video

        fake_html = (
            '<html><script>var ytInitialData = {"contents":{"twoColumnSearchResultsRenderer":'
            '{"primaryContents":{"sectionListRenderer":{"contents":[{"itemSectionRenderer":{"contents":['
            '{"videoRenderer":{"videoId":"testVid1234","title":{"runs":[{"text":"Bài Hát Test"}]},'
            '"thumbnail":{"thumbnails":[{"url":"https://i.ytimg.com/vi/testVid1234/hqdefault.jpg"}]}}}]}}]}}}}};'
            '</script></html>'
        )

        with patch("playlist_ai.core.youtube_thumb.robust_urlopen") as mock_url:
            mock_resp = MagicMock()
            mock_resp.read.return_value = fake_html.encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_url.return_value = mock_resp

            res = search_youtube_first_video("Bài Hát Test")
            self.assertIsNotNone(res)
            self.assertEqual(res["video_id"], "testVid1234")
            self.assertEqual(res["title"], "Bài Hát Test")
            self.assertEqual(len(res["thumbnails"]), 1)

    def test_search_youtube_first_video_regex_fallback(self):
        from playlist_ai.core.youtube_thumb import search_youtube_first_video

        fake_html = '<html><a href="/watch?v=regexVid999">Watch here</a></html>'
        with patch("playlist_ai.core.youtube_thumb.robust_urlopen") as mock_url:
            mock_resp = MagicMock()
            mock_resp.read.return_value = fake_html.encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_url.return_value = mock_resp

            res = search_youtube_first_video("Fallback Search")
            self.assertIsNotNone(res)
            self.assertEqual(res["video_id"], "regexVid999")

    def test_download_youtube_thumbnail_mock(self):
        from PySide6.QtCore import QByteArray, QBuffer, QIODevice
        from PySide6.QtGui import QColor, QImage
        from playlist_ai.core.youtube_thumb import download_youtube_thumbnail

        test_img = QImage(1280, 720, QImage.Format.Format_RGB32)
        test_img.fill(QColor(100, 150, 200))
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        test_img.save(buf, "PNG")
        raw_img_bytes = bytes(ba.data())

        with tempfile.TemporaryDirectory() as tmp_dir:
            out_file = Path(tmp_dir) / "thumb.png"
            with patch("playlist_ai.core.youtube_thumb.robust_urlopen") as mock_url:
                mock_resp = MagicMock()
                mock_resp.read.return_value = raw_img_bytes
                mock_resp.__enter__.return_value = mock_resp
                mock_url.return_value = mock_resp

                res = download_youtube_thumbnail("testVid12345", out_file)
                self.assertIsNotNone(res)
                self.assertTrue(out_file.is_file())
                self.assertGreater(out_file.stat().st_size, 2048)

    def test_job_state_source_type(self):
        job = JobState(
            id="job_001",
            index=1,
            track_file="song.mp3",
            track_title="Song A",
            raw_prompt="prompt",
            final_prompt="final",
            provider_key="muse",
            source_type="youtube",
            thumbnail_url="https://youtube.com/thumb.jpg",
        )
        d = job.to_dict()
        self.assertEqual(d["source_type"], "youtube")
        self.assertEqual(d["thumbnail_url"], "https://youtube.com/thumb.jpg")

        job2 = JobState.from_dict(d)
        self.assertEqual(job2.source_type, "youtube")
        self.assertEqual(job2.thumbnail_url, "https://youtube.com/thumb.jpg")

    def test_muse_provider_uploads_image_before_submit(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            test_img = Path(tmp_dir) / "test.png"
            test_img.write_bytes(b"x" * 5000)

            muse = MuseProvider(cookie_raw='[{"name":"session","value":"val"}]')
            mock_driver = MagicMock()
            mock_driver.current_window_handle = "main_window"
            muse._driver = mock_driver

            with patch.object(muse, "_upload_image") as mock_upload, \
                 patch("playlist_ai.providers.muse_provider._query_muse_videos") as mock_q, \
                 patch("playlist_ai.providers.muse_provider.fill_muse_chat_prompt") as mock_fill, \
                 patch("playlist_ai.providers.muse_provider.submit_muse_chat_prompt") as mock_sub, \
                 patch("playlist_ai.providers.muse_provider._download_muse_video_file") as mock_dl:

                mock_upload.return_value = True
                mock_q.side_effect = [[], [{"id": "new_vid_1", "src": "http://muse/vid.mp4"}]]
                mock_fill.return_value = True
                mock_sub.return_value = True

                def fake_dl(driver, vid, dest, down_dir):
                    Path(dest).write_bytes(b"v" * 20000)
                    return True
                mock_dl.side_effect = fake_dl

                out_mp4 = Path(tmp_dir) / "output.mp4"
                res = muse.image_to_video(
                    image_path=test_img,
                    prompt="Master Prompt",
                    output_path=out_mp4,
                )
                self.assertEqual(Path(res).resolve(), out_mp4.resolve())
                mock_upload.assert_called_once_with(mock_driver, test_img)
                mock_fill.assert_called_once_with(mock_driver, "Master Prompt")

    def test_batch_runner_fetches_youtube_thumbnail(self):
        from playlist_ai.core.youtube_thumb import DEFAULT_MASTER_VISUALIZER_PROMPT

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            out_dir = tmp / "output"
            out_dir.mkdir(parents=True, exist_ok=True)

            state_file = tmp / "state.json"
            qm = JobQueueManager(state_file=state_file)

            track = TrackInfo(file_path=tmp / "song.mp3", title="Bài Hát Test")
            mapped = [
                MappedItem(
                    index=1,
                    track=track,
                    raw_prompt="[YouTube Thumbnail Auto]",
                    final_prompt=DEFAULT_MASTER_VISUALIZER_PROMPT,
                )
            ]
            qm.set_jobs_from_mapped_items(mapped, provider_key="wan", source_type="youtube")

            mock_provider = MagicMock()
            mock_provider.display_name = "Wan Test"
            mock_provider.key = "wan"

            def fake_i2v(image_path, prompt, **kwargs):
                target = kwargs.get("output_path") or (out_dir / "out.mp4")
                Path(target).write_bytes(b"v" * 15000)
                return target

            mock_provider.image_to_video.side_effect = fake_i2v

            fake_thumb = out_dir / "Bài Hát Test.png"

            def fake_fetch_thumb(title, output_path, **kwargs):
                Path(output_path).write_bytes(b"p" * 5000)
                return Path(output_path)

            with patch("playlist_ai.core.job_queue.fetch_and_save_youtube_thumbnail", side_effect=fake_fetch_thumb):
                runner = PlaylistBatchRunner(
                    queue_manager=qm,
                    providers={"wan": mock_provider},
                    output_dir=out_dir,
                )
                runner.run()

                # Kiểm tra kết quả: job hoàn thành, thumbnail được tạo và lưu với tên bài hát
                job = qm.jobs[0]
                self.assertEqual(job.status, "Hoàn thành")
                self.assertTrue(fake_thumb.is_file())
                self.assertTrue(Path(job.output_video_path).is_file())
                mock_provider.image_to_video.assert_called_once()
                call_args = mock_provider.image_to_video.call_args
                self.assertEqual(Path(call_args.kwargs["image_path"]).resolve(), fake_thumb.resolve())
                self.assertEqual(call_args.kwargs["prompt"], DEFAULT_MASTER_VISUALIZER_PROMPT)

    def test_muse_provider_rejects_pre_existing_videos_and_only_takes_fresh(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            test_img = Path(tmp_dir) / "test.png"
            test_img.write_bytes(b"x" * 5000)

            muse = MuseProvider(cookie_raw='[{"name":"session","value":"val"}]')
            mock_driver = MagicMock()
            mock_driver.current_window_handle = "main_window"
            muse._driver = mock_driver

            # Giả lập trước khi bấm tạo video, trên trang Muse ĐÃ CÓ 1 video cũ (id: old_vid_0, src: http://muse/old.mp4)
            muse._seen_ids.add("old_vid_0")
            muse._seen_srcs.add("http://muse/old.mp4")

            with patch.object(muse, "_upload_image") as mock_upload, \
                 patch.object(muse, "_mark_dom_pre_submit") as mock_mark, \
                 patch.object(muse, "_anchor_submitted_prompt") as mock_anchor, \
                 patch.object(muse, "_query_fresh_muse_videos") as mock_q_fresh, \
                 patch("playlist_ai.providers.muse_provider.fill_muse_chat_prompt") as mock_fill, \
                 patch("playlist_ai.providers.muse_provider.submit_muse_chat_prompt") as mock_sub, \
                 patch("playlist_ai.providers.muse_provider._download_muse_video_file") as mock_dl:

                mock_upload.return_value = True
                mock_fill.return_value = True
                mock_sub.return_value = True

                # Giả lập: lần poll 1 xuất hiện video cũ (không được nhận), lần poll 2 xuất hiện video mới tạo
                mock_q_fresh.side_effect = [
                    [{"id": "old_vid_0", "src": "http://muse/old.mp4"}],
                    [{"id": "fresh_vid_new", "src": "http://muse/fresh_new.mp4"}],
                ]

                def fake_dl(driver, vid, dest, down_dir):
                    Path(dest).write_bytes(b"v" * 20000)
                    return True
                mock_dl.side_effect = fake_dl

                out_mp4 = Path(tmp_dir) / "output.mp4"
                res = muse.image_to_video(
                    image_path=test_img,
                    prompt="New Track Prompt",
                    output_path=out_mp4,
                )

                self.assertEqual(Path(res).resolve(), out_mp4.resolve())
                # Video được tải về máy phải là video mới, không phải video cũ
                self.assertIn("fresh_vid_new", muse._seen_ids)
                self.assertIn("http://muse/fresh_new.mp4", muse._seen_srcs)
                # Đã gọi gắn cờ pre-submit và gắn anchor tin nhắn prompt
                mock_mark.assert_called_once()
                mock_anchor.assert_called_once()

    def test_muse_provider_batch_runner_notifies_start_batch(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            out_dir = tmp / "output"
            out_dir.mkdir(parents=True, exist_ok=True)
            state_file = tmp / "state.json"
            qm = JobQueueManager(state_file=state_file)

            track = TrackInfo(file_path=tmp / "song1.mp3", title="Song 1")
            mapped = [
                MappedItem(index=1, track=track, raw_prompt="Prompt 1", final_prompt="Prompt 1")
            ]
            qm.set_jobs_from_mapped_items(mapped, provider_key="muse", source_type="manual")

            muse = MuseProvider(cookie_raw='[{"name":"session","value":"val"}]')
            with patch.object(muse, "start_batch") as mock_start_b, \
                 patch.object(muse, "start_job") as mock_start_j, \
                 patch.object(muse, "text_to_image") as mock_t2i, \
                 patch.object(muse, "image_to_video") as mock_i2v:

                mock_t2i.return_value = tmp / "src.png"
                (tmp / "src.png").write_bytes(b"x" * 5000)

                def fake_i2v(*args, **kwargs):
                    target = kwargs.get("output_path") or (out_dir / "out.mp4")
                    Path(target).write_bytes(b"v" * 15000)
                    return target
                mock_i2v.side_effect = fake_i2v

                runner = PlaylistBatchRunner(
                    queue_manager=qm,
                    providers={"muse": muse},
                    output_dir=out_dir,
                )
                runner.run()

                mock_start_b.assert_called_once()
                mock_start_j.assert_called_once()
                self.assertEqual(qm.jobs[0].status, "Hoàn thành")

    def test_reference_id_and_query_cleaning(self):
        from playlist_ai.core.youtube_thumb import clean_youtube_search_query, extract_reference_video_id

        self.assertEqual(extract_reference_video_id("01. Chill Beat [ZoHtnOPSE80].mp3"), "ZoHtnOPSE80")
        self.assertEqual(extract_reference_video_id("Song Title [Abc123_-XYZ].flac"), "Abc123_-XYZ")
        self.assertEqual(extract_reference_video_id("Song Title [Abc123_-XYZ]"), "Abc123_-XYZ")
        self.assertEqual(extract_reference_video_id("Plain Song Title.mp3"), "")

        self.assertEqual(clean_youtube_search_query("Song Title [Abc123_-XYZ].mp3"), "Song Title")
        self.assertEqual(clean_youtube_search_query("Song Title.wav"), "Song Title")
        self.assertEqual(clean_youtube_search_query("Acoustic Cafe [ZoHtnOPSE80]"), "Acoustic Cafe")

    def test_search_youtube_priority_1_direct_id_bypasses_search(self):
        import json as _json
        from playlist_ai.core.youtube_thumb import search_youtube_first_video

        watch_payload = {
            "playabilityStatus": {"status": "OK"},
            "videoDetails": {
                "videoId": "ZoHtnOPSE80",
                "title": "Matched By ID",
                "lengthSeconds": "900",
                "thumbnail": {
                    "thumbnails": [
                        {"url": "https://i.ytimg.com/vi/ZoHtnOPSE80/hqdefault.jpg", "width": 480},
                        {"url": "https://i.ytimg.com/vi/ZoHtnOPSE80/maxresdefault.jpg", "width": 1280},
                    ]
                },
            },
        }
        watch_html = f"<script>var ytInitialPlayerResponse = {_json.dumps(watch_payload)};</script>"
        seen_urls: list[str] = []

        def fake_fetch(url: str, timeout: int = 12):
            seen_urls.append(url)
            return watch_html

        with patch("playlist_ai.core.youtube_thumb._fetch_html", side_effect=fake_fetch):
            res = search_youtube_first_video(
                "Different Title",
                source_title="01 - My Song [ZoHtnOPSE80].mp3",
                duration_seconds=60.0,
            )

        self.assertIsNotNone(res)
        self.assertEqual(res["video_id"], "ZoHtnOPSE80")
        self.assertEqual(res["selection"], "id")
        self.assertEqual(res["thumbnails"][0], "https://i.ytimg.com/vi/ZoHtnOPSE80/maxresdefault.jpg")
        self.assertEqual(seen_urls, ["https://www.youtube.com/watch?v=ZoHtnOPSE80"])

    def test_search_youtube_priority_2_duration_match_and_fallbacks(self):
        import json as _json
        from playlist_ai.core.youtube_thumb import search_youtube_first_video

        def make_search_html(contents: list[dict]) -> str:
            payload = {
                "contents": {
                    "twoColumnSearchResultsRenderer": {
                        "primaryContents": {
                            "sectionListRenderer": {
                                "contents": [{"itemSectionRenderer": {"contents": contents}}]
                            }
                        }
                    }
                }
            }
            return f"<script>var ytInitialData = {_json.dumps(payload)};</script>"

        def make_watch_html(vid: str, length_sec: float | None, status: str = "OK") -> str:
            details: dict = {"videoId": vid, "title": f"Title {vid}", "thumbnail": {"thumbnails": []}}
            if length_sec is not None:
                details["lengthSeconds"] = str(length_sec)
            return f"<script>var ytInitialPlayerResponse = {_json.dumps({'playabilityStatus': {'status': status}, 'videoDetails': details})};</script>"

        # 1. Unavailable filename ID falls back to search and selects <2s duration match
        search_html = make_search_html([
            {"adSlotRenderer": {"videoId": "AdSkip12345"}},
            {"shortsLockupViewModel": {"entityId": "ShortSkip11"}},
            {
                "lockupViewModel": {
                    "contentId": "PLplaylist99",
                    "contentType": "LOCKUP_CONTENT_TYPE_PLAYLIST",
                    "contentImage": {"collectionThumbnailViewModel": {}},
                }
            },
            {"videoRenderer": {"videoId": "FirstVid001", "lengthText": {"simpleText": "1:30"}}},
            {
                "lockupViewModel": {
                    "contentId": "MatchVid002",
                    "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
                    "contentImage": {
                        "thumbnailViewModel": {
                            "image": {"sources": [{"url": "https://i.ytimg.com/vi/MatchVid002/hqdefault.jpg"}]},
                            "overlays": [{"thumbnailBottomOverlayViewModel": {"badges": [{"thumbnailBadgeViewModel": {"text": "1:00"}}]}}],
                        }
                    },
                    "metadata": {"lockupMetadataViewModel": {"title": {"content": "Exact 60s Lockup"}}},
                }
            },
        ])

        def router_unavailable_id(url: str, timeout: int = 12):
            if "v=BadId123456" in url:
                return make_watch_html("BadId123456", 60, status="ERROR")
            if "search_query=" in url:
                return search_html
            if "v=MatchVid002" in url:
                return make_watch_html("MatchVid002", 60.4)
            return make_watch_html("FirstVid001", 90)

        with patch("playlist_ai.core.youtube_thumb._fetch_html", side_effect=router_unavailable_id):
            res = search_youtube_first_video(
                "Chill Track",
                source_title="Chill Track [BadId123456].mp3",
                duration_seconds=60.0,
            )
        self.assertIsNotNone(res)
        self.assertEqual(res["video_id"], "MatchVid002")
        self.assertEqual(res["selection"], "duration")
        self.assertAlmostEqual(res["duration_delta_seconds"], 0.4, places=2)

        # 2. Strict <2s boundary: 58 and 62 fall back to first; 58.001 and 61.999 match duration
        for cand_sec, expected_method in ((58.0, "first"), (58.001, "duration"), (61.999, "duration"), (62.0, "first")):
            with self.subTest(cand_sec=cand_sec):
                s_html = make_search_html([
                    {"videoRenderer": {"videoId": "FirstVid001", "lengthText": {"simpleText": "1:30"}}},
                    {"videoRenderer": {"videoId": "MatchVid002", "lengthSeconds": str(cand_sec)}},
                ])

                def boundary_router(url: str, timeout: int = 12, _s=s_html, _sec=cand_sec):
                    if "search_query=" in url:
                        return _s
                    if "v=MatchVid002" in url:
                        return make_watch_html("MatchVid002", _sec)
                    return make_watch_html("FirstVid001", 90)

                with patch("playlist_ai.core.youtube_thumb._fetch_html", side_effect=boundary_router):
                    r_b = search_youtube_first_video("Song", duration_seconds=60.0)
                self.assertEqual(r_b["selection"], expected_method)

        # 3. Search badge mismatch on watch page rejects false candidate and picks next valid match; missing badge resolves via watch
        s_html_verify = make_search_html([
            {"videoRenderer": {"videoId": "FalseVid001", "lengthText": {"simpleText": "1:00"}}},
            {"videoRenderer": {"videoId": "NoBadge0002"}},
            {"videoRenderer": {"videoId": "TrueVid0003", "lengthText": {"simpleText": "1:01"}}},
        ])

        def verify_router(url: str, timeout: int = 12):
            if "search_query=" in url:
                return s_html_verify
            if "v=FalseVid001" in url:
                return make_watch_html("FalseVid001", 500)
            if "v=TrueVid0003" in url:
                return make_watch_html("TrueVid0003", 61)
            return make_watch_html("NoBadge0002", 95)

        with patch("playlist_ai.core.youtube_thumb._fetch_html", side_effect=verify_router):
            r_v = search_youtube_first_video("Song", duration_seconds=60.0)
        self.assertEqual(r_v["video_id"], "TrueVid0003")
        self.assertEqual(r_v["selection"], "duration")

        # Missing badge resolved via watch page
        s_html_nobadge = make_search_html([
            {"videoRenderer": {"videoId": "FirstVid001", "lengthText": {"simpleText": "1:30"}}},
            {"videoRenderer": {"videoId": "NoBadge0002"}},
        ])

        def nobadge_router(url: str, timeout: int = 12):
            if "search_query=" in url:
                return s_html_nobadge
            if "v=NoBadge0002" in url:
                return make_watch_html("NoBadge0002", 60.2)
            return make_watch_html("FirstVid001", 90)

        with patch("playlist_ai.core.youtube_thumb._fetch_html", side_effect=nobadge_router):
            r_nb = search_youtube_first_video("Song", duration_seconds=60.0)
        self.assertEqual(r_nb["video_id"], "NoBadge0002")
        self.assertEqual(r_nb["selection"], "duration")

        # 4. Priority 3: missing/invalid target duration falls back to first result
        for bad_dur in (None, 0, -5, float("nan"), float("inf")):
            with self.subTest(bad_dur=bad_dur), patch("playlist_ai.core.youtube_thumb._fetch_html", return_value=search_html):
                r_first = search_youtube_first_video("Song", duration_seconds=bad_dur)
            self.assertEqual(r_first["video_id"], "FirstVid001")
            self.assertEqual(r_first["selection"], "first")

    def test_batch_runner_passes_source_filename_and_track_duration_not_clip_duration(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            out_dir = tmp / "output"
            out_dir.mkdir(parents=True, exist_ok=True)
            mp3_file = tmp / "01. Midnight Rain [ZoHtnOPSE80].mp3"
            mp3_file.write_bytes(b"fake_mp3")

            qm = JobQueueManager(state_file=tmp / "state.json")
            track = TrackInfo(index=1, file_path=mp3_file, title="Midnight Rain", duration=215.5)
            mapped = [MappedItem(index=1, track=track, raw_prompt="[YouTube Thumbnail Auto]", final_prompt="Master Prompt")]
            qm.set_jobs_from_mapped_items(mapped, provider_key="muse", duration_seconds=5, source_type="youtube")

            mock_provider = MagicMock()
            mock_provider.display_name = "Muse AI"
            mock_provider.key = "muse"

            def fake_i2v(image_path, prompt, **kwargs):
                target = kwargs.get("output_path") or (out_dir / "out.mp4")
                Path(target).write_bytes(b"v" * 15000)
                return target

            mock_provider.image_to_video.side_effect = fake_i2v
            captured_calls: list[dict] = []

            def fake_fetch(title, output_path, **kwargs):
                captured_calls.append({"title": title, **kwargs})
                Path(output_path).write_bytes(b"p" * 5000)
                return Path(output_path)

            with patch("playlist_ai.core.job_queue.fetch_and_save_youtube_thumbnail", side_effect=fake_fetch):
                runner = PlaylistBatchRunner(
                    queue_manager=qm,
                    providers={"muse": mock_provider},
                    output_dir=out_dir,
                )
                runner.run()

            self.assertEqual(len(captured_calls), 1)
            self.assertEqual(captured_calls[0]["title"], "Midnight Rain")
            self.assertEqual(captured_calls[0]["source_title"], "01. Midnight Rain [ZoHtnOPSE80].mp3")
            self.assertAlmostEqual(captured_calls[0]["duration_seconds"], 215.5, places=2)

    def test_veo_flow_provider_interface_health_and_update_cookie(self):
        from auth.veo_flow_auth import VeoFlowAccountStore
        from playlist_ai.providers.veo_flow_provider import VeoFlowProvider

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            store = VeoFlowAccountStore(root / "veo_accounts.json", profiles_dir=root / "profiles")
            prov = VeoFlowProvider(model="Veo 3.1 - Fast", store=store)

            self.assertEqual(prov.key, "flow")
            self.assertIn("Google Flow", prov.display_name)
            self.assertIn("Veo 3.1 - Fast", prov.display_name)

            with patch("playlist_ai.providers.veo_flow_provider.detect_veo_browser", return_value=("", None)):
                ok, msg = prov.check_health()
                self.assertFalse(ok)
                self.assertIn("Chrome", msg)

            with patch("playlist_ai.providers.veo_flow_provider.detect_veo_browser", return_value=("chrome", root / "chrome.exe")):
                ok, msg = prov.check_health()
                self.assertFalse(ok)
                self.assertIn("Chưa có tài khoản", msg)

                raw_cookie = '[{"name": "SID", "value": "abc", "domain": ".google.com"}]'
                acc = prov.update_cookie(raw_cookie, account_name="Flow Test", email="flow@gmail.com")
                self.assertEqual(acc.name, "Flow Test")
                self.assertEqual(prov.account_id, acc.account_id)

                ok2, msg2 = prov.check_health()
                self.assertTrue(ok2)
                self.assertIn("1 TK Google Flow", msg2)

                # Simulate exhausted -> update_cookie clears exhausted flag
                prov._exhausted_account_ids.add(acc.account_id)
                prov.update_cookie('[{"name": "SID", "value": "new_abc", "domain": ".google.com"}]')
                self.assertNotIn(acc.account_id, prov._exhausted_account_ids)
                self.assertEqual(store.get(acc.account_id).cookies[0]["value"], "new_abc")

    def test_veo_flow_provider_distinguishes_youtube_thumb_vs_manual_placeholder(self):
        from auth.veo_flow_auth import VeoFlowAccountStore
        from playlist_ai.providers.veo_flow_provider import VeoFlowProvider

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            store = VeoFlowAccountStore(root / "veo_accounts.json", profiles_dir=root / "profiles")
            store.import_from_json('[{"name": "SID", "value": "abc", "domain": ".google.com"}]', default_name="Veo 1")
            prov = VeoFlowProvider(store=store)

            # 1. Manual placeholder generated by text_to_image -> NOT a real ref image (mode='ingredients')
            with patch("playlist_ai.providers.veo_flow_provider.detect_veo_browser", return_value=("chrome", root / "chrome.exe")):
                placeholder = prov.text_to_image("calm ocean", cache_path=root / "playlist_t2i" / "job_1_source.png")
            self.assertTrue(placeholder.is_file())
            self.assertFalse(prov._is_real_reference_image(placeholder))

            # 2. Real YouTube thumbnail in output dir -> IS a real ref image (mode='frames')
            yt_thumb = root / "output" / "Bài Hát Đẹp.png"
            yt_thumb.parent.mkdir(parents=True, exist_ok=True)
            yt_thumb.write_bytes(b"p" * 4096)
            self.assertTrue(prov._is_real_reference_image(yt_thumb))

    def test_veo_flow_provider_image_to_video_youtube_thumb_and_manual_modes(self):
        from auth.veo_flow_auth import VeoFlowAccountStore
        from playlist_ai.providers.veo_flow_provider import VeoFlowProvider

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            store = VeoFlowAccountStore(root / "veo_accounts.json", profiles_dir=root / "profiles")
            acc = store.import_from_json('[{"name": "SID", "value": "abc", "domain": ".google.com"}]', default_name="Veo 1")
            prov = VeoFlowProvider(model="Veo 3.1 - Lite [Lower Priority]", resolution="1080p", store=store)

            yt_thumb = root / "output" / "Track One.png"
            yt_thumb.parent.mkdir(parents=True, exist_ok=True)
            yt_thumb.write_bytes(b"p" * 4096)
            out_mp4 = root / "output" / "Track One.mp4"

            applied_modes: list[str] = []
            mock_driver = MagicMock()

            def fake_apply(_drv, cfg, **_kwargs):
                applied_modes.append(cfg.mode)
                return {"model": cfg.model, "mode": cfg.mode}

            def fake_dl(_drv, _v, dl_dir, **_kwargs):
                raw = Path(dl_dir) / "raw.mp4"
                raw.write_bytes(b"v" * 20480)
                return raw

            def fake_ensure_1080p(raw_dl, dest, **_kwargs):
                Path(dest).write_bytes(Path(raw_dl).read_bytes())
                return Path(dest), 1920, 1080, False

            with (
                patch("playlist_ai.providers.veo_flow_provider.detect_veo_browser", return_value=("chrome", root / "chrome.exe")),
                patch("playlist_ai.providers.veo_flow_provider.create_veo_flow_chrome_driver", return_value=mock_driver),
                patch("playlist_ai.providers.veo_flow_provider.inject_veo_flow_cookies"),
                patch("playlist_ai.providers.veo_flow_provider.wait_for_veo_flow_login", return_value=(True, "u@gmail.com", "OK")),
                patch("playlist_ai.providers.veo_flow_provider.ensure_flow_project_workspace", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._has_new_project_button", return_value=False),
                patch("playlist_ai.providers.veo_flow_provider._apply_flow_video_settings", side_effect=fake_apply),
                patch("playlist_ai.providers.veo_flow_provider._attach_image_to_flow_composer", return_value=True) as mock_attach,
                patch("playlist_ai.providers.veo_flow_provider._fill_flow_prosemirror_prompt", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._submit_flow_prompt_button", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._wait_composer_cleared", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._snapshot_flow_failed_card_signatures", return_value=[]),
                patch("playlist_ai.providers.veo_flow_provider.check_flow_page_errors", return_value=("", "")),
                patch("playlist_ai.providers.veo_flow_provider.count_flow_failed_cards", return_value=(0, "")),
                patch("playlist_ai.providers.veo_flow_provider.snapshot_flow_videos", side_effect=[[], [], [{"index": 0, "kind": "tile", "key": "tile_1", "img_src": "https://cdn/t1.jpg"}]]),
                patch("playlist_ai.providers.veo_flow_provider.download_flow_video_1080p", side_effect=fake_dl),
                patch("playlist_ai.providers.veo_flow_provider.ensure_video_1080p", side_effect=fake_ensure_1080p),
                patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
            ):
                res = prov.image_to_video(yt_thumb, "Master Visualizer Prompt", duration_seconds=5, width=1280, height=704, output_path=out_mp4)
                self.assertEqual(res.resolve(), out_mp4.resolve())
                self.assertTrue(out_mp4.is_file())
                self.assertEqual(applied_modes, ["frames"])
                mock_attach.assert_called_once()
                self.assertEqual(store.get(acc.account_id).tasks_completed, 1)

            # Second job using manual placeholder -> mode='ingredients', NO image attach
            placeholder = root / "playlist_t2i" / "job_2_source.png"
            placeholder.parent.mkdir(parents=True, exist_ok=True)
            placeholder.write_bytes(b"p" * 1024)
            out_mp4_2 = root / "output" / "Track Two.mp4"

            with (
                patch("playlist_ai.providers.veo_flow_provider.detect_veo_browser", return_value=("chrome", root / "chrome.exe")),
                patch("playlist_ai.providers.veo_flow_provider._has_new_project_button", return_value=False),
                patch("playlist_ai.providers.veo_flow_provider.ensure_flow_project_workspace", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._apply_flow_video_settings", side_effect=fake_apply),
                patch("playlist_ai.providers.veo_flow_provider._attach_image_to_flow_composer", return_value=True) as mock_attach_2,
                patch("playlist_ai.providers.veo_flow_provider._fill_flow_prosemirror_prompt", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._submit_flow_prompt_button", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._wait_composer_cleared", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._snapshot_flow_failed_card_signatures", return_value=[]),
                patch("playlist_ai.providers.veo_flow_provider.check_flow_page_errors", return_value=("", "")),
                patch("playlist_ai.providers.veo_flow_provider.snapshot_flow_videos", side_effect=[[], [{"index": 0, "kind": "tile", "key": "tile_2", "img_src": "https://cdn/t2.jpg"}]]),
                patch("playlist_ai.providers.veo_flow_provider.download_flow_video_1080p", side_effect=fake_dl),
                patch("playlist_ai.providers.veo_flow_provider.ensure_video_1080p", side_effect=fake_ensure_1080p),
                patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
            ):
                res2 = prov.image_to_video(placeholder, "Sunset beach", duration_seconds=8, width=1280, height=704, output_path=out_mp4_2)
                self.assertTrue(res2.is_file())
                self.assertEqual(applied_modes[-1], "ingredients")
                mock_attach_2.assert_not_called()

            prov.close()

    def test_veo_flow_provider_credit_fallback_and_account_rotation(self):
        from auth.veo_flow_auth import VeoFlowAccountStore
        from auth.veo_flow_generation import VEO_LOW_PRIORITY_FALLBACK_MODEL, is_lower_priority_veo_model
        from playlist_ai.providers.veo_flow_provider import VeoFlowProvider

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            store = VeoFlowAccountStore(root / "veo_accounts.json", profiles_dir=root / "profiles")
            a1 = store.import_from_json('[{"name": "SID", "value": "tok1", "domain": ".google.com"}]', default_name="Veo 1")
            a2 = store.import_from_json('[{"name": "SID", "value": "tok2", "domain": ".google.com"}]', default_name="Veo 2")
            prov = VeoFlowProvider(model="Veo 3.1 - Fast", resolution="720p", store=store)

            out_mp4 = root / "output" / "Rotated.mp4"
            applied_models: list[str] = []
            state = {"open_count": 0, "switched": False}

            def fake_apply(_drv, cfg, **_kwargs):
                applied_models.append(cfg.model)
                if is_lower_priority_veo_model(cfg.model):
                    state["switched"] = True
                return {"model": cfg.model}

            def fake_check(_drv, **_kwargs):
                # Account 1: session expired immediately after submit
                if state["open_count"] == 1:
                    return ("session", "Phiên hết hạn")
                # Account 2: credit dialog on paid model -> switches to Lite Lower Priority
                if not state["switched"]:
                    return ("credits_dialog", "Not enough credits")
                return ("", "")

            def fake_open(*_args, **_kwargs):
                state["open_count"] += 1
                return MagicMock()

            def fake_dl(_drv, _v, dl_dir, **_kwargs):
                raw = Path(dl_dir) / "raw.mp4"
                raw.write_bytes(b"v" * 20480)
                return raw

            submitted_flag = {"done": False}

            def fake_submit(_drv):
                if state["open_count"] == 2 and state["switched"]:
                    submitted_flag["done"] = True
                return True

            def fake_snapshot(_drv):
                if not submitted_flag["done"]:
                    return []
                return [{"index": 0, "kind": "tile", "key": "tile_ok", "img_src": "https://cdn/ok.jpg"}]

            with (
                patch("playlist_ai.providers.veo_flow_provider.detect_veo_browser", return_value=("chrome", root / "chrome.exe")),
                patch("playlist_ai.providers.veo_flow_provider.create_veo_flow_chrome_driver", side_effect=fake_open),
                patch("playlist_ai.providers.veo_flow_provider.inject_veo_flow_cookies"),
                patch("playlist_ai.providers.veo_flow_provider.wait_for_veo_flow_login", return_value=(True, "u@gmail.com", "OK")),
                patch("playlist_ai.providers.veo_flow_provider.ensure_flow_project_workspace", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._has_new_project_button", return_value=False),
                patch("playlist_ai.providers.veo_flow_provider._dismiss_flow_dialogs"),
                patch("playlist_ai.providers.veo_flow_provider._apply_flow_video_settings", side_effect=fake_apply),
                patch("playlist_ai.providers.veo_flow_provider._fill_flow_prosemirror_prompt", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._submit_flow_prompt_button", side_effect=lambda _drv, timeout=15.0, **_kw: fake_submit(_drv)),
                patch("playlist_ai.providers.veo_flow_provider._wait_composer_cleared", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._snapshot_flow_failed_card_signatures", return_value=[]),
                patch("playlist_ai.providers.veo_flow_provider.check_flow_page_errors", side_effect=fake_check),
                patch("playlist_ai.providers.veo_flow_provider.count_flow_failed_cards", return_value=(0, "")),
                patch("playlist_ai.providers.veo_flow_provider.snapshot_flow_videos", side_effect=fake_snapshot),
                patch("playlist_ai.providers.veo_flow_provider.download_flow_video_1080p", side_effect=fake_dl),
                patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
            ):
                res = prov.image_to_video(root / "nonexistent.png", "Scenic mountain", duration_seconds=6, output_path=out_mp4)
                self.assertTrue(res.is_file())
                self.assertIn(a1.account_id, prov._exhausted_account_ids)
                self.assertEqual(prov._active_account.account_id, a2.account_id)
                self.assertIn("Veo 3.1 - Fast", applied_models)
                self.assertIn(VEO_LOW_PRIORITY_FALLBACK_MODEL, applied_models)
                self.assertEqual(store.get(a1.account_id).status, "expired")

            # When all accounts are exhausted -> raises CookieExpiredError
            prov._exhausted_account_ids.add(a2.account_id)
            prov._close_driver()
            with patch("playlist_ai.providers.veo_flow_provider.detect_veo_browser", return_value=("chrome", root / "chrome.exe")):
                with self.assertRaises(CookieExpiredError):
                    prov.image_to_video(root / "nonexistent.png", "Another prompt", output_path=out_mp4)

    def test_batch_runner_runs_job_with_flow_provider(self):
        from auth.veo_flow_auth import VeoFlowAccountStore
        from playlist_ai.providers.veo_flow_provider import VeoFlowProvider

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            out_dir = tmp / "output"
            out_dir.mkdir(parents=True, exist_ok=True)
            store = VeoFlowAccountStore(tmp / "veo_accounts.json", profiles_dir=tmp / "profiles")
            flow_prov = VeoFlowProvider(model="Veo 3.1 - Fast", store=store)

            qm = JobQueueManager(state_file=tmp / "state.json")
            track = TrackInfo(index=1, file_path=tmp / "song.mp3", title="Flow Song")
            mapped = [MappedItem(index=1, track=track, raw_prompt="[YouTube Thumbnail Auto]", final_prompt="Master Prompt")]
            qm.set_jobs_from_mapped_items(mapped, provider_key="flow", source_type="youtube")

            def fake_fetch(title, output_path, **kwargs):
                Path(output_path).write_bytes(b"p" * 5000)
                return Path(output_path)

            def fake_i2v(image_path, prompt, **kwargs):
                target = kwargs.get("output_path") or (out_dir / "out.mp4")
                Path(target).write_bytes(b"v" * 15000)
                return target

            with (
                patch("playlist_ai.core.job_queue.fetch_and_save_youtube_thumbnail", side_effect=fake_fetch),
                patch.object(flow_prov, "image_to_video", side_effect=fake_i2v) as mock_i2v,
                patch.object(flow_prov, "start_batch") as mock_sb,
                patch.object(flow_prov, "start_job") as mock_sj,
                patch.object(flow_prov, "close") as mock_close,
            ):
                runner = PlaylistBatchRunner(
                    queue_manager=qm,
                    providers={"flow": flow_prov},
                    output_dir=out_dir,
                )
                runner.run()

            self.assertEqual(qm.jobs[0].status, "Hoàn thành")
            mock_sb.assert_called_once()
            mock_sj.assert_called_once()
            mock_i2v.assert_called_once()
            mock_close.assert_called_once()

    def test_playlist_studio_ui_google_flow_panel_and_pending_switch(self):
        import os
        from PySide6.QtWidgets import QApplication, QMessageBox
        from auth.veo_flow_auth import VEO_FLOW_MODELS, VeoFlowAccountStore
        from models.settings_model import AppSettings
        from playlist_ai.ui.playlist_studio import PlaylistStudioPage

        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        _app = QApplication.instance() or QApplication([])

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            store = VeoFlowAccountStore(root / "veo_accounts.json", profiles_dir=root / "profiles")
            acc = store.import_from_json('[{"name": "SID", "value": "tok1", "domain": ".google.com"}]', default_name="Veo 1", default_email="v1@gmail.com")
            settings = AppSettings()

            page = PlaylistStudioPage(settings=settings, flow_account_store=store)
            page.queue_manager.state_file = root / "test_jobs_state.json"
            try:
                combo_keys = [page.provider_combo.itemData(i) for i in range(page.provider_combo.count())]
                self.assertEqual(combo_keys, ["wan", "muse", "flow"])

                # Select Google Flow
                page.provider_combo.setCurrentIndex(page.provider_combo.findData("flow"))
                self.assertEqual(settings.playlist_provider, "flow")
                self.assertTrue(page.wan_panel.isHidden())
                self.assertTrue(page.muse_panel.isHidden())
                self.assertFalse(page.flow_panel.isHidden())

                # All VEO_FLOW_MODELS are listed
                ui_models = [page.flow_model_combo.itemText(i) for i in range(page.flow_model_combo.count())]
                for m in VEO_FLOW_MODELS:
                    self.assertIn(m, ui_models)

                # Changing Flow settings updates AppSettings & flow_provider
                page.flow_model_combo.setCurrentText("Veo 3.1 - Quality")
                self.assertEqual(settings.playlist_flow_model, "Veo 3.1 - Quality")
                self.assertEqual(page.flow_provider.model, "Veo 3.1 - Quality")

                page.flow_res_combo.setCurrentIndex(page.flow_res_combo.findData("720p"))
                self.assertEqual(settings.playlist_flow_resolution, "720p")
                self.assertEqual(page.flow_provider.resolution, "720p")

                page.flow_headless_check.setChecked(True)
                self.assertTrue(settings.playlist_flow_headless)
                self.assertTrue(page.flow_provider.headless)

                page.flow_account_combo.setCurrentIndex(page.flow_account_combo.findData(acc.account_id))
                self.assertEqual(settings.playlist_flow_account_id, acc.account_id)
                self.assertEqual(page.flow_provider.account_id, acc.account_id)

                # Switch pending/failed jobs to FLOW
                page.queue_manager.jobs = [
                    JobState(id="j1", index=1, track_file="a.mp3", track_title="A", raw_prompt="p", final_prompt="p", provider_key="muse", status="Chờ"),
                    JobState(id="j2", index=2, track_file="b.mp3", track_title="B", raw_prompt="p", final_prompt="p", provider_key="wan", status="Lỗi"),
                    JobState(id="j3", index=3, track_file="c.mp3", track_title="C", raw_prompt="p", final_prompt="p", provider_key="muse", status="Hoàn thành"),
                ]
                with patch.object(QMessageBox, "information"):
                    page._update_pending_jobs_ai()

                self.assertEqual(page.queue_manager.jobs[0].provider_key, "flow")
                self.assertEqual(page.queue_manager.jobs[1].provider_key, "flow")
                self.assertEqual(page.queue_manager.jobs[2].provider_key, "muse")
                self.assertEqual(page.job_table.item(0, 2).text(), "FLOW")
                self.assertEqual(page.job_table.item(1, 2).text(), "FLOW")
                self.assertEqual(page.job_table.item(2, 2).text(), "MUSE")
            finally:
                page.shutdown()

    def test_strip_search_icons_preserves_vietnamese_and_thai_and_trailing_id(self):
        from playlist_ai.core.youtube_thumb import (
            clean_youtube_search_query,
            extract_reference_video_id,
            strip_search_icons,
        )

        # Strips emoji, keycap, flag tag sequences, variation selectors while preserving Vietnamese & Thai
        raw = "1️⃣ Top Hits 🌊 Nhạc Chill Việt 🎶 รวมฮิตลูกทุ่ง Cover เพลงดัง 💜\ufe0f 🏴\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f"
        self.assertEqual(
            strip_search_icons(raw),
            "Top Hits Nhạc Chill Việt รวมฮิตลูกทุ่ง Cover เพลงดัง",
        )
        self.assertEqual(
            clean_youtube_search_query("01. Nhạc Buồn 🌊 [ZoHtnOPSE80].mp3"),
            "01. Nhạc Buồn",
        )
        self.assertEqual(
            clean_youtube_search_query("01. Chill Beat [ZoHtnOPSE80] 🎵"),
            "01. Chill Beat",
        )
        self.assertEqual(
            clean_youtube_search_query("01. Chill Beat [ZoHtnOPSE80] 🎵.mp3"),
            "01. Chill Beat",
        )
        self.assertEqual(
            extract_reference_video_id("01. Chill Beat [ZoHtnOPSE80] 🎵"),
            "ZoHtnOPSE80",
        )
        self.assertEqual(
            extract_reference_video_id("01. Chill Beat [ZoHtnOPSE80] 🎵.mp3"),
            "ZoHtnOPSE80",
        )

    def test_search_youtube_priority_3_fallback_skips_unavailable_and_keeps_bot_checked(self):
        import json as _json
        from playlist_ai.core.youtube_thumb import search_youtube_first_video

        def make_search_html(ids: list[str]) -> str:
            contents = [{"videoRenderer": {"videoId": vid}} for vid in ids]
            payload = {
                "contents": {
                    "twoColumnSearchResultsRenderer": {
                        "primaryContents": {
                            "sectionListRenderer": {
                                "contents": [{"itemSectionRenderer": {"contents": contents}}]
                            }
                        }
                    }
                }
            }
            return f"<script>var ytInitialData = {_json.dumps(payload)};</script>"

        def make_watch_html(vid: str, status: str = "OK", reason: str = "") -> str:
            playability: dict = {"status": status}
            if reason:
                playability["reason"] = reason
            details = {"videoId": vid, "title": f"Title {vid}", "lengthSeconds": "120", "thumbnail": {"thumbnails": []}}
            return (
                f"<script>var ytInitialPlayerResponse = "
                f"{_json.dumps({'playabilityStatus': playability, 'videoDetails': details})};</script>"
            )

        # 1. Rank #1 is ERROR, rank #2 is OK -> selects #2
        s_html = make_search_html(["DeadVid0001", "LiveVid0002", "LiveVid0003"])

        def router_error(url: str, timeout: int = 12):
            if "search_query=" in url:
                return s_html
            if "v=DeadVid0001" in url:
                return make_watch_html("DeadVid0001", status="ERROR")
            if "v=LiveVid0002" in url:
                return make_watch_html("LiveVid0002", status="OK")
            return make_watch_html("LiveVid0003", status="OK")

        with patch("playlist_ai.core.youtube_thumb._fetch_html", side_effect=router_error):
            res = search_youtube_first_video("Song A")
        self.assertIsNotNone(res)
        self.assertEqual(res["video_id"], "LiveVid0002")
        self.assertEqual(res["selection"], "first")
        self.assertEqual(res["selection_label"], "Kết quả tìm kiếm khả dụng đầu tiên (#2)")

        # 2. Rank #1 is LOGIN_REQUIRED private -> skipped for #2
        def router_private(url: str, timeout: int = 12):
            if "search_query=" in url:
                return s_html
            if "v=DeadVid0001" in url:
                return make_watch_html("DeadVid0001", status="LOGIN_REQUIRED", reason="This video is private")
            return make_watch_html("LiveVid0002", status="OK")

        with patch("playlist_ai.core.youtube_thumb._fetch_html", side_effect=router_private):
            res_priv = search_youtube_first_video("Song A")
        self.assertIsNotNone(res_priv)
        self.assertEqual(res_priv["video_id"], "LiveVid0002")
        self.assertEqual(res_priv["selection_label"], "Kết quả tìm kiếm khả dụng đầu tiên (#2)")

        # 3. Rank #1 is LOGIN_REQUIRED bot-check -> NOT treated as unavailable, keeps #1
        def router_bot(url: str, timeout: int = 12):
            if "search_query=" in url:
                return s_html
            if "v=DeadVid0001" in url:
                return make_watch_html(
                    "DeadVid0001",
                    status="LOGIN_REQUIRED",
                    reason="Sign in to confirm you're not a bot",
                )
            return make_watch_html("LiveVid0002", status="OK")

        with patch("playlist_ai.core.youtube_thumb._fetch_html", side_effect=router_bot):
            res_bot = search_youtube_first_video("Song A")
        self.assertIsNotNone(res_bot)
        self.assertEqual(res_bot["video_id"], "DeadVid0001")
        self.assertEqual(res_bot["selection"], "first")
        self.assertEqual(res_bot["selection_label"], "Kết quả tìm kiếm đầu tiên")

    def test_attach_image_to_flow_composer_frames_interceptor_and_datatransfer(self):
        from playlist_ai.providers.veo_flow_provider import (
            _attach_end_frame_to_flow_composer,
            _attach_image_to_flow_composer,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            img = Path(tmp_dir) / "thumb.png"
            img.write_bytes(b"p" * 4096)

            # 1. Primary CDP drop attaches 'Bắt đầu' ONCE, then 'Kết thúc' picks from modal (zero duplicate upload)
            mock_driver = MagicMock()
            mock_driver.execute_script.side_effect = [
                {"x": 500, "y": 700},  # flow-prompt-box rect
                True,                  # flow-prompt-box-drop-zone appeared
            ]

            with (
                patch("playlist_ai.providers.veo_flow_provider._clear_composer_attached_images", return_value=0),
                patch("playlist_ai.providers.veo_flow_provider._count_composer_attached_images", side_effect=[0, 1, 2]),
                patch("playlist_ai.providers.veo_flow_provider._wait_flow_prompt_box_upload_complete", return_value=True) as mock_wait,
                patch("playlist_ai.providers.veo_flow_provider._click_composer_image_slot") as mock_slot,
                patch("playlist_ai.providers.veo_flow_provider._attach_via_frames_modal_once") as mock_modal,
                patch("playlist_ai.providers.veo_flow_provider._has_empty_end_frame_slot", side_effect=[True, False]),
                patch("playlist_ai.providers.veo_flow_provider._click_composer_end_frame_slot", return_value=True) as mock_end_slot,
                patch("playlist_ai.providers.veo_flow_provider._wait_modal_top_item_ready_and_select", return_value=True) as mock_end_sel,
                patch("playlist_ai.providers.veo_flow_provider._click_add_to_prompt_in_modal", return_value=True) as mock_end_add,
                patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
            ):
                ok = _attach_image_to_flow_composer(mock_driver, img, mode="frames")
                self.assertTrue(ok)
                cdp_types = [c.args[1]["type"] for c in mock_driver.execute_cdp_cmd.call_args_list]
                self.assertEqual(cdp_types, ["dragEnter", "dragOver", "drop"])
                self.assertEqual(
                    mock_driver.execute_cdp_cmd.call_args_list[2].args[1]["data"]["files"],
                    [str(img.resolve())],
                )
                mock_wait.assert_called_once()
                mock_slot.assert_not_called()
                mock_modal.assert_not_called()
                mock_end_slot.assert_called_once()
                mock_end_sel.assert_called_once()
                self.assertEqual(mock_end_sel.call_args.kwargs.get("preferred_name"), img.stem)
                mock_end_add.assert_called_once()

            # 2. When 'Kết thúc' modal fails, fallback dismisses overlays and runs 1 CDP drop targeting end_frame
            mock_driver_end_fb = MagicMock()
            with (
                patch("playlist_ai.providers.veo_flow_provider._has_empty_end_frame_slot", side_effect=[True, True, False]),
                patch("playlist_ai.providers.veo_flow_provider._count_composer_attached_images", return_value=1),
                patch("playlist_ai.providers.veo_flow_provider._click_composer_end_frame_slot", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._wait_modal_top_item_ready_and_select", return_value=False),
                patch("playlist_ai.providers.veo_flow_provider._dismiss_flow_overlays") as mock_dismiss_end,
                patch("playlist_ai.providers.veo_flow_provider._drop_image_onto_flow_prompt_box", return_value=("dropped", True)) as mock_drop_end,
                patch(
                    "playlist_ai.providers.veo_flow_provider._inspect_composer_upload_state",
                    return_value={"loaded_imgs": 2, "uploading": False},
                ),
                patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
            ):
                ok_end = _attach_end_frame_to_flow_composer(mock_driver_end_fb, img)
                self.assertTrue(ok_end)
                mock_dismiss_end.assert_called_once()
                mock_drop_end.assert_called_once()
                self.assertEqual(mock_drop_end.call_args.kwargs.get("target_slot"), "end_frame")

            # 3. When CDP drop WAS dispatched but upload times out -> returns False WITHOUT re-uploading or opening modal
            mock_driver2 = MagicMock()
            mock_driver2.execute_script.side_effect = [
                {"x": 500, "y": 700},
                True,
            ]
            with (
                patch("playlist_ai.providers.veo_flow_provider._clear_composer_attached_images", return_value=0),
                patch("playlist_ai.providers.veo_flow_provider._count_composer_attached_images", return_value=0),
                patch("playlist_ai.providers.veo_flow_provider._wait_flow_prompt_box_upload_complete", return_value=False) as mock_wait2,
                patch("playlist_ai.providers.veo_flow_provider._attach_via_frames_modal_once") as mock_modal2,
                patch("playlist_ai.providers.veo_flow_provider._attach_via_datatransfer") as mock_dt2,
                patch("playlist_ai.providers.veo_flow_provider._attach_end_frame_to_flow_composer") as mock_end2,
                patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
            ):
                ok2 = _attach_image_to_flow_composer(mock_driver2, img, mode="frames")
                self.assertFalse(ok2)
                self.assertEqual(
                    sum(1 for c in mock_driver2.execute_cdp_cmd.call_args_list if c.args[1]["type"] == "drop"),
                    1,
                )
                mock_wait2.assert_called_once()
                mock_modal2.assert_not_called()
                mock_dt2.assert_not_called()
                mock_end2.assert_not_called()

            # 4. When CDP dragEnter does NOT show flow-prompt-box-drop-zone in frames mode:
            #    fallback opens 'Bắt đầu', uploads once, waits for item ready, clicks 'Thêm vào câu lệnh', then attaches 'Kết thúc'.
            mock_driver3 = MagicMock()
            fake_input = MagicMock()
            with (
                patch("playlist_ai.providers.veo_flow_provider._clear_composer_attached_images", return_value=0),
                patch("playlist_ai.providers.veo_flow_provider._count_composer_attached_images", return_value=0),
                patch("playlist_ai.providers.veo_flow_provider._drop_image_onto_flow_prompt_box", return_value=("no_drop_zone", False)),
                patch("playlist_ai.providers.veo_flow_provider._click_composer_image_slot", return_value="bắt đầu") as mock_slot3,
                patch("playlist_ai.providers.veo_flow_provider._install_file_input_interceptor", return_value=True) as mock_install,
                patch("playlist_ai.providers.veo_flow_provider._restore_file_input_interceptor") as mock_restore,
                patch("playlist_ai.providers.veo_flow_provider._click_upload_option_in_overlay", return_value="tải nội dung lên"),
                patch("playlist_ai.providers.veo_flow_provider._get_captured_file_input", return_value=fake_input),
                patch("playlist_ai.providers.veo_flow_provider._wait_modal_top_item_ready_and_select", return_value=True) as mock_sel,
                patch("playlist_ai.providers.veo_flow_provider._click_add_to_prompt_in_modal", return_value=True) as mock_add,
                patch("playlist_ai.providers.veo_flow_provider._wait_flow_prompt_box_upload_complete", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._attach_end_frame_to_flow_composer", return_value=True) as mock_end3,
                patch("playlist_ai.providers.veo_flow_provider._dismiss_flow_overlays"),
                patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
            ):
                ok3 = _attach_image_to_flow_composer(mock_driver3, img, mode="frames")
                self.assertTrue(ok3)
                mock_slot3.assert_called_once_with(mock_driver3, "frames")
                mock_install.assert_called_once()
                fake_input.send_keys.assert_called_once_with(str(img.resolve()))
                mock_restore.assert_called_once()
                mock_sel.assert_called_once()
                mock_add.assert_called_once()
                mock_end3.assert_called_once()

    def test_fill_flow_prosemirror_prompt_multiline_and_submit_waits_enabled(self):
        from selenium.webdriver.common.keys import Keys
        from playlist_ai.providers.veo_flow_provider import (
            _fill_flow_prosemirror_prompt,
            _submit_flow_prompt_button,
        )

        # 1. Multiline prompt uses Shift+Enter between lines (no premature Enter submit)
        mock_driver = MagicMock()
        mock_editor = MagicMock()
        mock_driver.execute_script.side_effect = [
            mock_editor,                    # find ProseMirror
            None,                           # scrollIntoView
            "line 1 line 2",                # read back textContent
        ]
        chain_instance = MagicMock()
        chain_instance.key_down.return_value = chain_instance
        chain_instance.send_keys.return_value = chain_instance
        chain_instance.key_up.return_value = chain_instance
        chain_instance.perform.return_value = None

        with (
            patch("selenium.webdriver.common.action_chains.ActionChains", return_value=chain_instance),
            patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
        ):
            ok = _fill_flow_prosemirror_prompt(mock_driver, "line 1\nline 2")
        self.assertTrue(ok)
        mock_editor.click.assert_called_once()
        # Shift+Enter sequence was sent once between the two lines
        key_down_args = [c.args[0] for c in chain_instance.key_down.call_args_list]
        self.assertIn(Keys.CONTROL, key_down_args)
        self.assertIn(Keys.SHIFT, key_down_args)
        send_args = [c.args[0] for c in chain_instance.send_keys.call_args_list]
        self.assertIn("line 1", send_args)
        self.assertIn(Keys.ENTER, send_args)
        self.assertIn("line 2", send_args)

        # 2. Submit button waits while disabled, then clicks real WebElement and verifies effect
        mock_driver_sub = MagicMock()
        mock_btn = MagicMock()
        with (
            patch("playlist_ai.providers.veo_flow_provider._is_flow_settings_panel_open", return_value=False),
            patch("playlist_ai.providers.veo_flow_provider._capture_flow_pre_submit_counts", return_value={"busy_cards": 0, "media_cards": 0, "failed_cards": 0}),
            patch(
                "playlist_ai.providers.veo_flow_provider._locate_flow_submit_button",
                side_effect=[
                    ("disabled", mock_btn, (900, 750)),
                    ("disabled", mock_btn, (900, 750)),
                    ("ready", mock_btn, (900, 750)),
                ],
            ) as mock_loc,
            patch("playlist_ai.providers.veo_flow_provider._did_flow_submit_take_effect", return_value=True) as mock_eff,
            patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
        ):
            ok_sub = _submit_flow_prompt_button(mock_driver_sub, timeout=5.0)
        self.assertTrue(ok_sub)
        self.assertEqual(mock_loc.call_count, 3)
        mock_btn.click.assert_called_once()
        mock_eff.assert_called_once()

    def test_submit_flow_prompt_button_escalation_and_failure(self):
        from playlist_ai.providers.veo_flow_provider import _submit_flow_prompt_button

        chain_instance = MagicMock()
        chain_instance.move_to_element.return_value = chain_instance
        chain_instance.pause.return_value = chain_instance
        chain_instance.click.return_value = chain_instance
        chain_instance.perform.return_value = None

        # 1. Single click with persistent composer (_did_flow_submit_take_effect=False):
        #    btn_el.click() called EXACTLY ONCE, NO ActionChains/CDP/JS second click!
        mock_driver_ok = MagicMock()
        mock_btn_ok = MagicMock()
        with (
            patch("playlist_ai.providers.veo_flow_provider._is_flow_settings_panel_open", return_value=False),
            patch("playlist_ai.providers.veo_flow_provider._capture_flow_pre_submit_counts", return_value={"busy_cards": 0, "media_cards": 1, "failed_cards": 0}),
            patch("playlist_ai.providers.veo_flow_provider._locate_flow_submit_button", return_value=("ready", mock_btn_ok, (880, 740))),
            patch("playlist_ai.providers.veo_flow_provider._did_flow_submit_take_effect", return_value=False) as mock_eff_ok,
            patch("selenium.webdriver.common.action_chains.ActionChains", return_value=chain_instance),
            patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
        ):
            ok_single = _submit_flow_prompt_button(mock_driver_ok, timeout=5.0, had_attached_image=True)
        self.assertTrue(ok_single)
        mock_btn_ok.click.assert_called_once()
        chain_instance.perform.assert_not_called()
        mock_driver_ok.execute_cdp_cmd.assert_not_called()
        mock_eff_ok.assert_called_once()

        # 2. If btn_el.click() raises -> escalates to ActionChains ONCE
        mock_driver_ac = MagicMock()
        mock_btn_ac = MagicMock()
        mock_btn_ac.click.side_effect = RuntimeError("intercepted")
        with (
            patch("playlist_ai.providers.veo_flow_provider._is_flow_settings_panel_open", return_value=False),
            patch("playlist_ai.providers.veo_flow_provider._capture_flow_pre_submit_counts", return_value={"busy_cards": 0, "media_cards": 0, "failed_cards": 0}),
            patch("playlist_ai.providers.veo_flow_provider._locate_flow_submit_button", return_value=("ready", mock_btn_ac, (880, 740))),
            patch("playlist_ai.providers.veo_flow_provider._did_flow_submit_take_effect", return_value=True),
            patch("selenium.webdriver.common.action_chains.ActionChains", return_value=chain_instance),
            patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
        ):
            ok_ac = _submit_flow_prompt_button(mock_driver_ac, timeout=5.0)
        self.assertTrue(ok_ac)
        chain_instance.perform.assert_called_once()
        mock_driver_ac.execute_cdp_cmd.assert_not_called()

        # 3. If both btn_el.click() and ActionChains raise -> escalates to CDP mouse click ONCE
        mock_driver_cdp = MagicMock()
        mock_btn_cdp = MagicMock()
        mock_btn_cdp.click.side_effect = RuntimeError("intercepted")
        chain_fail = MagicMock()
        chain_fail.move_to_element.return_value = chain_fail
        chain_fail.pause.return_value = chain_fail
        chain_fail.click.return_value = chain_fail
        chain_fail.perform.side_effect = RuntimeError("action failed")
        with (
            patch("playlist_ai.providers.veo_flow_provider._is_flow_settings_panel_open", return_value=False),
            patch("playlist_ai.providers.veo_flow_provider._capture_flow_pre_submit_counts", return_value={"busy_cards": 0, "media_cards": 0, "failed_cards": 0}),
            patch("playlist_ai.providers.veo_flow_provider._locate_flow_submit_button", return_value=("ready", mock_btn_cdp, (880, 740))),
            patch("playlist_ai.providers.veo_flow_provider._did_flow_submit_take_effect", return_value=True),
            patch("selenium.webdriver.common.action_chains.ActionChains", return_value=chain_fail),
            patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
        ):
            ok_cdp = _submit_flow_prompt_button(mock_driver_cdp, timeout=5.0)
        self.assertTrue(ok_cdp)
        cdp_mouse = [c.args[1]["type"] for c in mock_driver_cdp.execute_cdp_cmd.call_args_list]
        self.assertEqual(cdp_mouse, ["mouseMoved", "mousePressed", "mouseReleased"])

        # 4. If ALL click methods raise (element, ActionChains, CDP, JS) -> returns False
        mock_driver_fail = MagicMock()
        mock_driver_fail.execute_cdp_cmd.side_effect = RuntimeError("cdp failed")
        mock_driver_fail.execute_script.side_effect = [None, RuntimeError("js failed")]
        mock_btn_fail = MagicMock()
        mock_btn_fail.click.side_effect = RuntimeError("click failed")
        with (
            patch("playlist_ai.providers.veo_flow_provider._is_flow_settings_panel_open", return_value=False),
            patch("playlist_ai.providers.veo_flow_provider._capture_flow_pre_submit_counts", return_value={"busy_cards": 0, "media_cards": 0, "failed_cards": 0}),
            patch("playlist_ai.providers.veo_flow_provider._locate_flow_submit_button", return_value=("ready", mock_btn_fail, (880, 740))),
            patch("playlist_ai.providers.veo_flow_provider._did_flow_submit_take_effect", return_value=False) as mock_eff_fail,
            patch("selenium.webdriver.common.action_chains.ActionChains", return_value=chain_fail),
            patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
        ):
            ok_fail = _submit_flow_prompt_button(mock_driver_fail, timeout=5.0)
        self.assertFalse(ok_fail)
        mock_eff_fail.assert_not_called()

    def test_save_image_bytes_as_png_rejects_html_and_prominent_person_fails_fast(self):
        from PySide6.QtCore import QBuffer, QByteArray, QIODevice
        from PySide6.QtGui import QColor, QImage
        from auth.veo_flow_auth import VeoFlowAccountStore
        from playlist_ai.providers.veo_flow_provider import VeoFlowProvider, _save_image_bytes_as_png

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)

            # 1. HTML login redirect (> 4KB) must NEVER be saved as a corrupt .png
            bad_dest = root / "bad.png"
            html_bytes = (b"<!DOCTYPE html><html><body>Sign in</body></html>" * 120)
            self.assertIsNone(_save_image_bytes_as_png(html_bytes, bad_dest))
            self.assertFalse(bad_dest.exists())

            # Valid PNG (>= 64x64, non-trivial size) saves properly
            qimg = QImage(160, 120, QImage.Format.Format_RGB32)
            for y in range(120):
                for x in range(160):
                    qimg.setPixelColor(x, y, QColor((x * 7 + y * 3) % 256, (x * 11 + y * 5) % 256, (x * 13 + y * 17) % 256))
            ba = QByteArray()
            buf = QBuffer(ba)
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            qimg.save(buf, "PNG")
            good_dest = root / "good.png"
            saved_good = _save_image_bytes_as_png(bytes(ba.data()), good_dest)
            self.assertIsNotNone(saved_good)
            self.assertTrue(good_dest.is_file())

            # 2. Prominent-person blocked card fails THAT track fast (no F5 retry, no account exhaustion)
            store = VeoFlowAccountStore(root / "veo_accounts.json", profiles_dir=root / "profiles")
            acc = store.import_from_json('[{"name": "SID", "value": "abc", "domain": ".google.com"}]', default_name="Veo 1")
            prov = VeoFlowProvider(model="Veo 3.1 - Lite [Lower Priority]", resolution="720p", store=store)
            mock_driver = MagicMock()
            blocked_card = (
                "txt:200:khong thanh cong",
                "policy",
                "Không thành công This result was blocked because it may include a prominent person.",
            )
            thumb = root / "output" / "Celebrity.png"
            thumb.parent.mkdir(parents=True, exist_ok=True)
            thumb.write_bytes(bytes(ba.data()))

            with (
                patch("playlist_ai.providers.veo_flow_provider.detect_veo_browser", return_value=("chrome", root / "chrome.exe")),
                patch("playlist_ai.providers.veo_flow_provider.create_veo_flow_chrome_driver", return_value=mock_driver),
                patch("playlist_ai.providers.veo_flow_provider.inject_veo_flow_cookies"),
                patch("playlist_ai.providers.veo_flow_provider.wait_for_veo_flow_login", return_value=(True, "u@gmail.com", "OK")),
                patch("playlist_ai.providers.veo_flow_provider.ensure_flow_project_workspace", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._has_new_project_button", return_value=False),
                patch("playlist_ai.providers.veo_flow_provider._apply_flow_video_settings", return_value={"model": "Veo 3.1 - Lite [Lower Priority]"}),
                patch("playlist_ai.providers.veo_flow_provider._attach_image_to_flow_composer", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._fill_flow_prosemirror_prompt", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._submit_flow_prompt_button", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._wait_composer_cleared", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider.count_flow_failed_cards", return_value=(0, "")),
                patch("playlist_ai.providers.veo_flow_provider.snapshot_flow_videos", return_value=[]),
                patch(
                    "playlist_ai.providers.veo_flow_provider._snapshot_flow_failed_card_signatures",
                    side_effect=[[], [], [blocked_card]],
                ),
                patch("playlist_ai.providers.veo_flow_provider.check_flow_page_errors", return_value=("", "")),
                patch("playlist_ai.providers.veo_flow_provider.recover_flow_workspace_via_f5") as mock_f5,
                patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
            ):
                with self.assertRaises(ProviderError) as ctx:
                    prov.image_to_video(thumb, "Visualizer", output_path=root / "output" / "Celebrity.mp4")

            self.assertIn("prominent person", str(ctx.exception).lower())
            mock_f5.assert_not_called()
            self.assertNotIn(acc.account_id, prov._exhausted_account_ids)
            self.assertIn(blocked_card[0], prov._known_blocked_card_sigs)
            prov.close()

    def test_veo_flow_provider_redesign_image_nano_banana_3(self):
        from auth.veo_flow_auth import VeoFlowAccountStore
        from playlist_ai.providers.veo_flow_provider import (
            DEFAULT_FLOW_IMAGE_REDESIGN_PROMPT,
            VeoFlowProvider,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            store = VeoFlowAccountStore(root / "veo_accounts.json", profiles_dir=root / "profiles")
            store.import_from_json('[{"name": "SID", "value": "abc", "domain": ".google.com"}]', default_name="Veo 1")
            prov = VeoFlowProvider(
                model="Veo 3.1 - Lite [Lower Priority]",
                image_model="Nano Banana 3",
                image_resolution="2K",
                image_thinking="Cao",
                store=store,
            )

            ref_img = root / "yt_ref.png"
            ref_img.write_bytes(b"r" * 4096)
            out_img = root / "output" / "Redesigned.png"

            captured_cfg: dict = {}

            def fake_img_settings(_drv, aspect_ratio, image_model, image_resolution, image_thinking, **_kw):
                captured_cfg.update(
                    aspect_ratio=aspect_ratio,
                    image_model=image_model,
                    image_resolution=image_resolution,
                    image_thinking=image_thinking,
                )
                return {"model": image_model, "resolution": image_resolution, "thinking": image_thinking}

            downloaded_items: list[dict] = []

            def fake_dl_img(_drv, item, _dl_dir, dest, **_kw):
                downloaded_items.append(item)
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(b"n" * 6000)
                return Path(dest)

            mock_driver = MagicMock()
            ref_card = {"index": 0, "kind": "tile", "key": "uploaded_ref_1", "img_src": "https://cdn/uploaded_ref.png", "card_id": "card_ref_1"}
            new_card = {"index": 1, "kind": "tile", "key": "img_card_1", "img_src": "https://cdn/new_2k.png", "card_id": "card_img_1"}

            with (
                patch("playlist_ai.providers.veo_flow_provider.detect_veo_browser", return_value=("chrome", root / "chrome.exe")),
                patch("playlist_ai.providers.veo_flow_provider.create_veo_flow_chrome_driver", return_value=mock_driver),
                patch("playlist_ai.providers.veo_flow_provider.inject_veo_flow_cookies"),
                patch("playlist_ai.providers.veo_flow_provider.wait_for_veo_flow_login", return_value=(True, "u@gmail.com", "OK")),
                patch("playlist_ai.providers.veo_flow_provider.ensure_flow_project_workspace", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider._has_new_project_button", return_value=False),
                patch("playlist_ai.providers.veo_flow_provider._apply_flow_image_settings", side_effect=fake_img_settings),
                patch("playlist_ai.providers.veo_flow_provider._attach_image_to_flow_composer", return_value=True) as mock_attach,
                patch("playlist_ai.providers.veo_flow_provider._fill_flow_prosemirror_prompt", return_value=True) as mock_fill,
                patch("playlist_ai.providers.veo_flow_provider._submit_flow_prompt_button", return_value=True) as mock_submit,
                patch("playlist_ai.providers.veo_flow_provider._wait_composer_cleared", return_value=True),
                patch("playlist_ai.providers.veo_flow_provider.check_flow_page_errors", return_value=("", "")),
                patch("playlist_ai.providers.veo_flow_provider.count_flow_failed_cards", return_value=(0, "")),
                # 1: open session ([]), 2: pre-submit AFTER upload ([ref_card]), 3: poll ([ref_card, new_card])
                patch("playlist_ai.providers.veo_flow_provider.snapshot_flow_videos", side_effect=[[], [ref_card], [ref_card, new_card]]),
                patch("playlist_ai.providers.veo_flow_provider._download_flow_generated_image", side_effect=fake_dl_img),
                patch("playlist_ai.providers.veo_flow_provider._mark_video_card_downloaded") as mock_mark,
                patch("playlist_ai.providers.veo_flow_provider.time.sleep", return_value=None),
            ):
                saved = prov.redesign_image(
                    reference_image=ref_img,
                    prompt=DEFAULT_FLOW_IMAGE_REDESIGN_PROMPT,
                    width=1280,
                    height=704,
                    output_path=out_img,
                )

            self.assertEqual(saved.resolve(), out_img.resolve())
            self.assertTrue(out_img.is_file())
            self.assertEqual(
                captured_cfg,
                {
                    "aspect_ratio": "16:9",
                    "image_model": "Nano Banana 3",
                    "image_resolution": "2K",
                    "image_thinking": "Cao",
                },
            )
            mock_attach.assert_called_once()
            self.assertEqual(mock_attach.call_args.kwargs.get("mode"), "image")
            mock_fill.assert_called_once_with(mock_driver, DEFAULT_FLOW_IMAGE_REDESIGN_PROMPT)
            mock_submit.assert_called_once()
            mock_mark.assert_called_once()
            # Uploaded reference card MUST be skipped; only newly generated card is downloaded
            self.assertEqual(len(downloaded_items), 1)
            self.assertEqual(downloaded_items[0]["key"], "img_card_1")
            self.assertIn("uploaded_ref_1", prov._known_video_keys)
            # Generated image card must be recorded in _known_video_keys so Stage 2 doesn't mistake it for a video!
            self.assertIn("img_card_1", prov._known_video_keys)
            self.assertIn("https://cdn/new_2k.png", prov._known_video_keys)
            self.assertIn("card_img_1", prov._known_video_keys)
            prov.close()

    def test_batch_runner_two_stage_youtube_redesign_then_video_and_retry_skips_stage1(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            out_dir = tmp / "output"
            out_dir.mkdir(parents=True, exist_ok=True)
            qm = JobQueueManager(state_file=tmp / "state.json")
            track = TrackInfo(index=1, file_path=tmp / "song.mp3", title="Two Stage Song")
            mapped = [MappedItem(index=1, track=track, raw_prompt="[YouTube Thumbnail Auto]", final_prompt="Master Video Prompt")]
            qm.set_jobs_from_mapped_items(mapped, provider_key="flow", source_type="youtube")

            mock_flow = MagicMock()
            mock_flow.key = "flow"
            mock_flow.display_name = "Google Flow"
            thumb_out = out_dir / "Two Stage Song.png"

            def fake_fetch(_title, output_path, **_kw):
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(output_path).write_bytes(b"y" * 4096)
                return Path(output_path)

            def fake_redesign(reference_image, prompt, output_path, **_kw):
                self.assertTrue(Path(reference_image).is_file())
                self.assertEqual(prompt, "Redesign Prompt")
                Path(output_path).write_bytes(b"r" * 6000)
                return Path(output_path)

            def fake_i2v(image_path, prompt, output_path, **_kw):
                self.assertEqual(Path(image_path).resolve(), thumb_out.resolve())
                self.assertEqual(prompt, "Master Video Prompt")
                Path(output_path).write_bytes(b"v" * 20480)
                return Path(output_path)

            mock_flow.redesign_image.side_effect = fake_redesign
            mock_flow.image_to_video.side_effect = fake_i2v

            with patch("playlist_ai.core.job_queue.fetch_and_save_youtube_thumbnail", side_effect=fake_fetch):
                runner = PlaylistBatchRunner(
                    queue_manager=qm,
                    providers={"flow": mock_flow},
                    output_dir=out_dir,
                    redesign_provider=mock_flow,
                    redesign_prompt="Redesign Prompt",
                )
                runner.run()

            job = qm.jobs[0]
            self.assertEqual(job.status, "Hoàn thành")
            self.assertEqual(Path(job.redesigned_image_path).resolve(), thumb_out.resolve())
            mock_flow.redesign_image.assert_called_once()
            mock_flow.image_to_video.assert_called_once()
            # Shared provider should only be started/closed once
            mock_flow.start_batch.assert_called_once()
            mock_flow.close.assert_called_once()

            # Retry job after redesigned_image_path exists -> skips Stage 1
            mock_flow.reset_mock()
            job.status = "Lỗi"
            job.output_video_path = ""
            runner2 = PlaylistBatchRunner(
                queue_manager=qm,
                providers={"flow": mock_flow},
                output_dir=out_dir,
                redesign_provider=mock_flow,
                redesign_prompt="Redesign Prompt",
            )
            runner2.run()
            self.assertEqual(job.status, "Hoàn thành")
            mock_flow.redesign_image.assert_not_called()
            mock_flow.image_to_video.assert_called_once()

    def test_playlist_studio_ui_flow_image_redesign_defaults_and_persistence(self):
        import os
        from PySide6.QtWidgets import QApplication
        from auth.veo_flow_auth import VeoFlowAccountStore
        from models.settings_model import AppSettings
        from playlist_ai.providers.veo_flow_provider import DEFAULT_FLOW_IMAGE_REDESIGN_PROMPT
        from playlist_ai.ui.playlist_studio import PlaylistStudioPage

        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        _app = QApplication.instance() or QApplication([])

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            store = VeoFlowAccountStore(root / "veo_accounts.json", profiles_dir=root / "profiles")
            settings = AppSettings()
            page = PlaylistStudioPage(settings=settings, flow_account_store=store)
            try:
                self.assertTrue(page.flow_redesign_check.isChecked())
                self.assertFalse(page.flow_image_cfg_panel.isHidden())
                self.assertEqual(page.flow_image_model_combo.currentText(), "Nano Banana 3")
                self.assertEqual(page.flow_image_res_combo.currentData(), "2K")
                self.assertEqual(page.flow_image_thinking_combo.currentData(), "Cao")
                self.assertEqual(page.flow_image_prompt_edit.toPlainText().strip(), DEFAULT_FLOW_IMAGE_REDESIGN_PROMPT)

                page.flow_image_model_combo.setCurrentText("Nano Banana Pro")
                page.flow_image_res_combo.setCurrentIndex(page.flow_image_res_combo.findData("1K"))
                page.flow_image_thinking_combo.setCurrentIndex(page.flow_image_thinking_combo.findData("Thấp"))
                page.flow_image_prompt_edit.setPlainText("custom image prompt")

                self.assertEqual(settings.playlist_flow_image_model, "Nano Banana Pro")
                self.assertEqual(page.flow_provider.image_model, "Nano Banana Pro")
                self.assertEqual(settings.playlist_flow_image_resolution, "1K")
                self.assertEqual(page.flow_provider.image_resolution, "1K")
                self.assertEqual(settings.playlist_flow_image_thinking, "Thấp")
                self.assertEqual(page.flow_provider.image_thinking, "Thấp")
                self.assertEqual(settings.playlist_flow_image_prompt, "custom image prompt")

                page.flow_redesign_check.setChecked(False)
                self.assertFalse(settings.playlist_flow_redesign_thumb)
                self.assertTrue(page.flow_image_cfg_panel.isHidden())
            finally:
                page.shutdown()


if __name__ == "__main__":
    unittest.main()
