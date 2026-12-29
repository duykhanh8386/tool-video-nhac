from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from render.ffprobe import format_duration, probe_media


class FFprobeTests(unittest.TestCase):
    def test_parses_streams_and_fractional_fps(self):
        payload = {
            "format": {"duration": "12.345", "bit_rate": "800000"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "avg_frame_rate": "30000/1001"},
                {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2},
            ],
        }
        with tempfile.TemporaryDirectory() as folder:
            media = Path(folder) / "sample.bin"
            media.write_bytes(b"x")
            result = Mock(returncode=0, stdout=json.dumps(payload), stderr="")
            with patch("render.ffprobe.subprocess.run", return_value=result):
                info = probe_media(str(media))
        self.assertTrue(info.has_video)
        self.assertTrue(info.has_audio)
        self.assertAlmostEqual(info.fps, 29.970, places=3)
        self.assertEqual(info.duration, 12.345)

    def test_ignores_attached_pic_cover_art_with_zero_fps(self):
        payload = {
            "format": {"duration": "185.400", "bit_rate": "192000"},
            "streams": [
                {"codec_type": "audio", "codec_name": "mp3", "sample_rate": "44100", "channels": 2},
                {
                    "codec_type": "video",
                    "codec_name": "mjpeg",
                    "width": 1000,
                    "height": 1000,
                    "avg_frame_rate": "0/0",
                    "r_frame_rate": "90000/1",
                    "disposition": {"attached_pic": 1},
                },
            ],
        }
        with tempfile.TemporaryDirectory() as folder:
            media = Path(folder) / "track.mp3"
            media.write_bytes(b"x")
            result = Mock(returncode=0, stdout=json.dumps(payload), stderr="")
            with patch("render.ffprobe.subprocess.run", return_value=result):
                info = probe_media(str(media))
        self.assertFalse(info.has_video)
        self.assertTrue(info.has_audio)
        self.assertEqual(info.fps, 0.0)
        self.assertEqual(info.duration, 185.4)

    def test_zero_or_invalid_fps_falls_back_safely_and_skips_attached_pic_before_real_video(self):
        with tempfile.TemporaryDirectory() as folder:
            media = Path(folder) / "clip.mp4"
            media.write_bytes(b"x")

            # 1. avg_frame_rate='0/0' falls back to r_frame_rate='24/1', skipping leading attached_pic
            payload_fb = {
                "format": {"duration": "10.0"},
                "streams": [
                    {
                        "codec_type": "video",
                        "codec_name": "mjpeg",
                        "avg_frame_rate": "0/0",
                        "r_frame_rate": "90000/1",
                        "disposition": {"attached_pic": 1},
                    },
                    {
                        "codec_type": "video",
                        "codec_name": "h264",
                        "width": 1280,
                        "height": 720,
                        "avg_frame_rate": "0/0",
                        "r_frame_rate": "24/1",
                    },
                ],
            }
            with patch(
                "render.ffprobe.subprocess.run",
                return_value=Mock(returncode=0, stdout=json.dumps(payload_fb), stderr=""),
            ):
                info_fb = probe_media(str(media))
            self.assertTrue(info_fb.has_video)
            self.assertEqual(info_fb.video_codec, "h264")
            self.assertEqual(info_fb.width, 1280)
            self.assertEqual(info_fb.fps, 24.0)

            # 2. Both avg_frame_rate and r_frame_rate are '0/0' -> fps=0.0 without crashing
            payload_zero = {
                "format": {"duration": "5.0"},
                "streams": [
                    {
                        "codec_type": "video",
                        "codec_name": "h264",
                        "width": 640,
                        "height": 360,
                        "avg_frame_rate": "0/0",
                        "r_frame_rate": "0/0",
                    },
                ],
            }
            with patch(
                "render.ffprobe.subprocess.run",
                return_value=Mock(returncode=0, stdout=json.dumps(payload_zero), stderr=""),
            ):
                info_zero = probe_media(str(media))
            self.assertTrue(info_zero.has_video)
            self.assertEqual(info_zero.fps, 0.0)

    def test_duration_format(self):
        self.assertEqual(format_duration(3661.125), "01:01:01.125")


if __name__ == "__main__":
    unittest.main()
