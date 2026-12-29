from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from models.loop_project import LoopProject
from models.settings_model import AppSettings
from render.ffmpeg import build_loop_job, prepare_clean_audio, prepare_seamless_video
from render.ffprobe import MediaInfo, probe_media


class LoopEngineTests(unittest.TestCase):
    def test_streams_video_and_uses_main_audio_duration(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = root / "short.mp4"
            audio = root / "long.wav"
            video.write_bytes(b"video")
            audio.write_bytes(b"audio")
            project = LoopProject(video=str(video), main_audio=str(audio), output_folder=str(root), encoder="libx264")
            info = MediaInfo(str(video), 60.0, True, False, width=1920, height=1080, fps=30)
            with patch("render.ffmpeg.probe_media", return_value=info), patch("render.ffmpeg.main_audio_duration", return_value=7200.125), patch("render.ffmpeg.resolve_encoder", return_value="libx264"):
                job = build_loop_job(project, AppSettings())
            self.assertIn("-stream_loop", job.command)
            self.assertEqual(job.duration, 7200.125)
            self.assertEqual(job.command[job.command.index("-t") + 1], "7200.125000")

    def test_custom_duration_loops_audio_when_longer(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = root / "short.mp4"
            audio = root / "short.wav"
            video.write_bytes(b"video")
            audio.write_bytes(b"audio")
            project = LoopProject(
                video=str(video),
                main_audio=str(audio),
                output_folder=str(root),
                encoder="libx264",
                duration_mode="custom",
                custom_duration=600.0,
            )
            info = MediaInfo(str(video), 10.0, True, False, width=1920, height=1080, fps=30)
            with patch("render.ffmpeg.probe_media", return_value=info), patch(
                "render.ffmpeg.main_audio_duration", return_value=120.0
            ), patch("render.ffmpeg.resolve_encoder", return_value="libx264"):
                job = build_loop_job(project, AppSettings())
            self.assertEqual(job.duration, 600.0)
            self.assertEqual(job.command[job.command.index("-t") + 1], "600.000000")
            # Both video and audio should have -stream_loop -1 because 600 > 120
            self.assertEqual(job.command.count("-stream_loop"), 2)

    def test_auto_encoder_uses_direct_stream_copy_when_compatible(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = root / "short.mp4"
            audio = root / "audio.mp3"
            video.write_bytes(b"video")
            audio.write_bytes(b"audio")
            project = LoopProject(
                video=str(video),
                main_audio=str(audio),
                output_folder=str(root),
                encoder="Auto",
                resolution="Keep source",
                fps="Keep source",
            )
            info = MediaInfo(str(video), 10.0, True, False, video_codec="h264", width=1280, height=720, fps=24)
            with patch("render.ffmpeg.probe_media", return_value=info), patch(
                "render.ffmpeg.main_audio_duration", return_value=1800.0
            ):
                job = build_loop_job(project, AppSettings())
            self.assertEqual(job.label, "Loop Video + Music (Stream Copy)")
            self.assertIn("-c:v", job.command)
            self.assertEqual(job.command[job.command.index("-c:v") + 1], "copy")
            self.assertIn("-map", job.command)
            self.assertEqual(job.command[job.command.index("-map") + 1], "0:v:0")

    def test_direct_stream_copy_mode_requested_uses_copy(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = root / "video.mp4"
            audio = root / "audio.mp3"
            video.write_bytes(b"video")
            audio.write_bytes(b"audio")
            project = LoopProject(
                video=str(video),
                main_audio=str(audio),
                output_folder=str(root),
                encoder="Direct Stream Copy (Siêu tốc như VideoMusicLooper - Không lag)",
                resolution="Keep source",
                fps="Keep source",
            )
            info = MediaInfo(str(video), 10.0, True, False, video_codec="h264", width=1280, height=720, fps=24)
            with patch("render.ffmpeg.probe_media", return_value=info), patch(
                "render.ffmpeg.main_audio_duration", return_value=1800.0
            ):
                job = build_loop_job(project, AppSettings())
            self.assertEqual(job.label, "Loop Video + Music (Stream Copy)")
            self.assertEqual(job.command[job.command.index("-c:v") + 1], "copy")

    def test_trim_start_and_end_affects_duration_and_filter(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = root / "video.mp4"
            audio = root / "audio.wav"
            video.write_bytes(b"video")
            audio.write_bytes(b"audio")
            project = LoopProject(
                video=str(video),
                main_audio=str(audio),
                output_folder=str(root),
                encoder="libx264",
                duration_mode="audio",
                main_trim_start=5.0,
                main_trim_end=5.0,
                main_volume_db=0.0,
            )
            info = MediaInfo(str(video), 60.0, True, False, width=1920, height=1080, fps=30)
            with patch("render.ffmpeg.probe_media", return_value=info), patch(
                "render.ffmpeg.main_audio_duration", return_value=100.0
            ), patch("render.ffmpeg.resolve_encoder", return_value="libx264"):
                job = build_loop_job(project, AppSettings())
            # 100 - 5.0 - 5.0 = 90.0
            self.assertEqual(job.duration, 90.0)
            self.assertEqual(job.command[job.command.index("-t") + 1], "90.000000")
            filter_str = job.command[job.command.index("-filter_complex") + 1]
            self.assertIn("atrim=start=5.000:end=95.000", filter_str)
            self.assertIn("volume=0.0dB", filter_str)

    def test_main_and_background_volume_db(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = root / "video.mp4"
            audio = root / "audio.wav"
            bg = root / "bg.mp3"
            video.write_bytes(b"video")
            audio.write_bytes(b"audio")
            bg.write_bytes(b"bg")
            project = LoopProject(
                video=str(video),
                main_audio=str(audio),
                background_audio=str(bg),
                output_folder=str(root),
                encoder="libx264",
                duration_mode="audio",
                main_volume_db=-2.5,
                background_volume_db=-18.0,
            )
            info = MediaInfo(str(video), 60.0, True, False, width=1920, height=1080, fps=30)
            bg_info = MediaInfo(str(bg), 60.0, False, True)
            def mock_probe(p, *args):
                return bg_info if Path(p).resolve() == bg.resolve() else info
            with patch("render.ffmpeg.probe_media", side_effect=mock_probe), patch(
                "render.ffmpeg.main_audio_duration", return_value=120.0
            ), patch("render.ffmpeg.resolve_encoder", return_value="libx264"):
                job = build_loop_job(project, AppSettings())
            filter_str = job.command[job.command.index("-filter_complex") + 1]
            self.assertIn("volume=-2.5dB", filter_str)
            self.assertIn("volume=-18.0dB", filter_str)
            self.assertIn("amix=inputs=2", filter_str)

    def test_match_source_bitrate_forwards_target_and_uses_bounded_reencode(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = root / "uhd_4k.mp4"
            audio = root / "song.mp3"
            video.write_bytes(b"video")
            audio.write_bytes(b"audio")
            resolved_video = str(video.resolve())
            info = MediaInfo(
                resolved_video,
                12.0,
                True,
                False,
                video_codec="h264",
                width=3840,
                height=2160,
                fps=29.97,
                bitrate=10_000_000,
                video_bitrate=10_000_000,
            )

            # Auto combo label passes source bitrate to seamless preparation and selects stream copy
            proj_auto = LoopProject(
                video=str(video),
                main_audio=str(audio),
                output_folder=str(root),
                encoder="Auto (GPU tự động siêu tốc - Copy / QSV / NVENC)",
                seamless_video=True,
                match_source_bitrate=True,
            )
            with patch("render.ffmpeg.probe_media", return_value=info), patch(
                "render.ffmpeg.main_audio_duration", return_value=1800.0
            ), patch("render.ffmpeg.prepare_seamless_video", return_value=resolved_video) as mock_prep:
                job_auto = build_loop_job(proj_auto, AppSettings())
            mock_prep.assert_called_once_with(
                resolved_video,
                12.0,
                "ffmpeg",
                target_bitrate_bps=10_000_000,
            )
            self.assertEqual(job_auto.command[job_auto.command.index("-c:v") + 1], "copy")

            # Forced re-encode uses bounded VBR matching source 10 Mbps instead of unconstrained CRF/QSV quality
            for requested, resolved in (("Intel QSV", "h264_qsv"), ("libx264", "libx264")):
                proj_re = LoopProject(
                    video=str(video),
                    main_audio=str(audio),
                    output_folder=str(root),
                    encoder=requested,
                    seamless_video=False,
                    match_source_bitrate=True,
                )
                with patch("render.ffmpeg.probe_media", return_value=info), patch(
                    "render.ffmpeg.main_audio_duration", return_value=120.0
                ), patch("render.ffmpeg.resolve_encoder", return_value=resolved):
                    job_re = build_loop_job(proj_re, AppSettings())
                self.assertEqual(job_re.command[job_re.command.index("-b:v") + 1], "10000k")
                self.assertEqual(job_re.command[job_re.command.index("-maxrate") + 1], "10800k")
                self.assertEqual(job_re.command[job_re.command.index("-bufsize") + 1], "20000k")
                self.assertNotIn("-crf", job_re.command)
                self.assertNotIn("-global_quality", job_re.command)

    def test_prepare_seamless_video_preserves_input_bitrate_and_cleans_legacy_cache(self):
        ffmpeg_bin = shutil.which("ffmpeg")
        ffprobe_bin = shutil.which("ffprobe")
        if not ffmpeg_bin or not ffprobe_bin:
            self.skipTest("ffmpeg/ffprobe not available in PATH")

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cache_dir = root / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            legacy_cache = cache_dir / "seamless_v_old.mp4"
            legacy_cache.write_bytes(b"bloated-cache")

            src_mp4 = root / "src_1500k.mp4"
            subprocess.run(
                [
                    ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:d=3.0",
                    "-c:v", "libx264", "-preset", "veryfast",
                    "-b:v", "1500k", "-maxrate", "1600k", "-bufsize", "3000k",
                    "-pix_fmt", "yuv420p", str(src_mp4),
                ],
                check=True,
            )

            with patch("render.ffmpeg.CACHE_DIR", cache_dir), patch("render.ffmpeg.ensure_app_dirs"):
                out_path = Path(
                    prepare_seamless_video(
                        str(src_mp4),
                        3.0,
                        ffmpeg_bin,
                        target_bitrate_bps=1_500_000,
                    )
                )

            self.assertFalse(legacy_cache.exists())
            self.assertTrue(out_path.name.startswith("seamless_v2_"))
            self.assertTrue(out_path.name.endswith("_1500k.mp4"))
            self.assertTrue(out_path.is_file())
            out_info = probe_media(str(out_path), ffprobe_bin)
            calc_bps = (out_path.stat().st_size * 8.0) / max(0.5, out_info.duration)
            self.assertLessEqual(calc_bps, 1_900_000)

    def test_build_loop_job_strips_metadata_and_disables_audio_video_stream(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = root / "clip.mp4"
            audio = root / "song.mp3"
            video.write_bytes(b"video")
            audio.write_bytes(b"audio")
            info = MediaInfo(str(video), 10.0, True, False, video_codec="h264", width=1280, height=720, fps=24)

            for encoder_name, resolved in (("Auto", "copy"), ("libx264", "libx264")):
                proj = LoopProject(
                    video=str(video),
                    main_audio=str(audio),
                    output_folder=str(root),
                    encoder=encoder_name,
                )
                with (
                    patch("render.ffmpeg.probe_media", return_value=info),
                    patch("render.ffmpeg.main_audio_duration", return_value=60.0),
                    patch("render.ffmpeg.resolve_encoder", return_value=resolved),
                ):
                    job = build_loop_job(proj, AppSettings())
                cmd = job.command
                self.assertIn("-vn", cmd)
                self.assertEqual(cmd[cmd.index("-map_metadata") + 1], "-1")
                self.assertEqual(cmd[cmd.index("-map_chapters") + 1], "-1")

    def test_prepare_clean_audio_and_loop_render_strip_ai_tags_and_cover_art(self):
        import json as _json

        ffmpeg_bin = shutil.which("ffmpeg")
        ffprobe_bin = shutil.which("ffprobe")
        if not ffmpeg_bin or not ffprobe_bin:
            self.skipTest("ffmpeg/ffprobe not available in PATH")

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cache_dir = root / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            out_dir = root / "out"
            out_dir.mkdir(parents=True, exist_ok=True)

            cover = root / "cover.jpg"
            subprocess.run(
                [
                    ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=red:s=320x320:d=1",
                    "-frames:v", "1", str(cover),
                ],
                check=True,
            )
            tagged_mp3 = root / "ai_song.mp3"
            subprocess.run(
                [
                    ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0",
                    "-i", str(cover),
                    "-map", "0:a:0", "-map", "1:v:0",
                    "-c:a", "libmp3lame", "-b:a", "128k",
                    "-c:v", "mjpeg", "-disposition:v:0", "attached_pic",
                    "-id3v2_version", "3",
                    "-metadata", "title=AI Track",
                    "-metadata", "artist=Suno AI",
                    "-metadata", "comment=Generated by Suno AI",
                    str(tagged_mp3),
                ],
                check=True,
            )
            src_mp4 = root / "bg.mp4"
            subprocess.run(
                [
                    ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:d=2.0",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    str(src_mp4),
                ],
                check=True,
            )

            # 1. probe_media reads tagged MP3 with attached_pic without Fraction(0, 0)
            mp3_info = probe_media(str(tagged_mp3), ffprobe_bin)
            self.assertFalse(mp3_info.has_video)
            self.assertTrue(mp3_info.has_audio)
            self.assertGreater(mp3_info.duration, 1.5)

            # 2. prepare_clean_audio strips embedded cover art and all AI tags
            with patch("render.ffmpeg.CACHE_DIR", cache_dir), patch("render.ffmpeg.ensure_app_dirs"):
                clean_mp3 = Path(prepare_clean_audio(str(tagged_mp3), ffmpeg_bin))
                self.assertNotEqual(clean_mp3.resolve(), tagged_mp3.resolve())
                self.assertTrue(clean_mp3.is_file())
                clean_probe = _json.loads(
                    subprocess.run(
                        [ffprobe_bin, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(clean_mp3)],
                        capture_output=True, text=True, check=True,
                    ).stdout
                )
                self.assertFalse(any(s.get("codec_type") == "video" for s in clean_probe.get("streams", [])))
                clean_tags = _json.dumps(clean_probe.get("format", {}).get("tags") or {}).lower()
                for forbidden in ("suno ai", "generated by suno ai", "ai track"):
                    self.assertNotIn(forbidden, clean_tags)

                # 3. End-to-end build_loop_job produces MP4 free of AI tags
                proj = LoopProject(
                    video=str(src_mp4),
                    main_audio=str(tagged_mp3),
                    output_folder=str(out_dir),
                    output_name="clean_out",
                    encoder="Auto",
                    seamless_video=False,
                )
                settings = AppSettings(ffmpeg_path=ffmpeg_bin, ffprobe_path=ffprobe_bin)
                job = build_loop_job(proj, settings)
                exec_cmd = [tok for tok in job.command if tok not in ("pipe:1", "-progress", "-nostats")]
                res = subprocess.run(exec_cmd, capture_output=True, text=True, check=False)
                self.assertEqual(res.returncode, 0, res.stderr)
                out_probe = _json.loads(
                    subprocess.run(
                        [ffprobe_bin, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(job.output)],
                        capture_output=True, text=True, check=True,
                    ).stdout
                )
                all_tags = _json.dumps({
                    "format": (out_probe.get("format") or {}).get("tags") or {},
                    "streams": [s.get("tags") or {} for s in out_probe.get("streams", [])],
                }).lower()
                for forbidden in ("suno ai", "generated by suno ai", "ai track"):
                    self.assertNotIn(forbidden, all_tags)


if __name__ == "__main__":
    unittest.main()
