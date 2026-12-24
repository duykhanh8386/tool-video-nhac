from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ui.batch_render import (
    natural_sort_key, scan_folder, VIDEO_EXTS, AUDIO_EXTS,
    parse_duration_string, format_seconds_to_hhmmss,
    normalize_selected_files, build_pair_entries, format_selected_files_summary,
)


class BatchRenderTests(unittest.TestCase):
    def test_natural_sort_key(self):
        files = ["video10.mp4", "video2.mp4", "video1.mp4", "video20.mp4"]
        files.sort(key=natural_sort_key)
        self.assertEqual(files, ["video1.mp4", "video2.mp4", "video10.mp4", "video20.mp4"])

    def test_scan_folder_finds_and_sorts_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "track10.mp3").write_bytes(b"audio")
            (root / "track1.mp3").write_bytes(b"audio")
            (root / "track2.wav").write_bytes(b"audio")
            (root / "notes.txt").write_bytes(b"text")

            scanned = scan_folder(str(root), AUDIO_EXTS)
            names = [f.name for f in scanned]
            self.assertEqual(names, ["track1.mp3", "track2.wav", "track10.mp3"])

    def test_scan_folder_empty_or_invalid(self):
        self.assertEqual(scan_folder("non_existent_folder_12345", VIDEO_EXTS), [])

    def test_parse_duration_string(self):
        self.assertEqual(parse_duration_string("Theo nhạc"), ("audio", 0.0))
        self.assertEqual(parse_duration_string("audio"), ("audio", 0.0))
        self.assertEqual(parse_duration_string(""), ("audio", 0.0))

        # HH:MM:SS format
        self.assertEqual(parse_duration_string("00:30:00"), ("custom", 1800.0))
        self.assertEqual(parse_duration_string("01:00:00"), ("custom", 3600.0))
        self.assertEqual(parse_duration_string("00:01:30"), ("custom", 90.0))

        # MM:SS format
        self.assertEqual(parse_duration_string("30:00"), ("custom", 1800.0))
        self.assertEqual(parse_duration_string("05:00"), ("custom", 300.0))

        # Raw seconds
        self.assertEqual(parse_duration_string("60s"), ("custom", 60.0))
        self.assertEqual(parse_duration_string("120 giây"), ("custom", 120.0))
        self.assertEqual(parse_duration_string("1800"), ("custom", 1800.0))

    def test_format_seconds_to_hhmmss(self):
        self.assertEqual(format_seconds_to_hhmmss(1800.0), "00:30:00")
        self.assertEqual(format_seconds_to_hhmmss(3600.0), "01:00:00")
        self.assertEqual(format_seconds_to_hhmmss(30.0), "00:00:30")
        self.assertEqual(format_seconds_to_hhmmss(3661.0), "01:01:01")


    def test_columns_include_backtrack(self):
        from ui.batch_render import BatchRenderPage
        self.assertIn("Nhạc backtrack", BatchRenderPage.COLUMNS)
        self.assertEqual(BatchRenderPage.COLUMNS[2], "Nhạc chính")
        self.assertEqual(BatchRenderPage.COLUMNS[3], "Nhạc backtrack")

    def test_normalize_selected_files_filters_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            v1 = root / "clip_a.mp4"
            v2 = root / "clip_b.mkv"
            txt = root / "notes.txt"
            v1.write_bytes(b"video")
            v2.write_bytes(b"video")
            txt.write_bytes(b"text")

            result = normalize_selected_files(
                [str(v2), str(v1), str(v2), str(txt), str(root / "missing.mp4"), ""],
                VIDEO_EXTS,
            )
            self.assertEqual([p.name for p in result], ["clip_b.mkv", "clip_a.mp4"])

    def test_build_pair_entries_single_and_multiple_with_collisions(self):
        v1, v2 = Path("v1.mp4"), Path("v2.mp4")
        a1, a2, a3 = Path("song.mp3"), Path("beat.wav"), Path("outro.mp3")
        b1 = Path("bg.mp3")

        single_no_bt = build_pair_entries([v1], [a1], [], loop_mismatch=True)
        self.assertEqual(single_no_bt, [(v1, a1, None, "song.mp4")])

        single_with_bt = build_pair_entries([v1], [a1], [b1], loop_mismatch=True)
        self.assertEqual(single_with_bt, [(v1, a1, b1, "song.mp4")])

        paired_loop = build_pair_entries([v1, v2], [a1, a2, a3], [b1], loop_mismatch=True)
        self.assertEqual(
            paired_loop,
            [
                (v1, a1, b1, "song.mp4"),
                (v2, a2, b1, "beat.mp4"),
                (v1, a3, b1, "outro.mp4"),
            ],
        )

        paired_min = build_pair_entries([v1, v2], [a1, a2, a3], [], loop_mismatch=False)
        self.assertEqual(len(paired_min), 2)

        collided = build_pair_entries(
            [v1],
            [a1, a1],
            [],
            loop_mismatch=True,
            existing_names={"song.mp4"},
        )
        self.assertEqual([item[3] for item in collided], ["song_2.mp4", "song_3.mp4"])

    def test_format_selected_files_summary(self):
        self.assertEqual(format_selected_files_summary([]), "")
        self.assertEqual(format_selected_files_summary([Path("only.mp4")]), "only.mp4")
        self.assertEqual(
            format_selected_files_summary([Path("a.mp4"), Path("b.mp4")]),
            "2 file: a.mp4, b.mp4",
        )
        self.assertEqual(
            format_selected_files_summary([Path(f"v{i}.mp4") for i in range(1, 6)]),
            "5 file: v1.mp4, v2.mp4, v3.mp4...",
        )


if __name__ == "__main__":
    unittest.main()
