# SPDX-FileCopyrightText: 2026 Melkyzedec
# SPDX-License-Identifier: AGPL-3.0-only

import ast
import io
import os
import tempfile
import threading
import unittest
import zlib
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import frame_engine
import video_import
from safe_files import Directory, delete_checked_file


ROOT = Path(__file__).resolve().parents[1]
CANARY = b"CANARY_TEST_086"
JPEG = b"\xff\xd8\xff\xd9"
JPEG_BOUNDARY = b"--ffmpeg\r\n"
JPEG_PART = b"Content-type: image/jpeg\r\nContent-length: 4\r\n\r\n" + JPEG + b"\r\n" + JPEG_BOUNDARY


def _encoded_process(data):
    return SimpleNamespace(stdout=io.BytesIO(data), stderr=io.BytesIO(), wait=lambda: 0, kill=lambda: None)


class Mission086Tests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="CANARY_TEST_086_")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def test_import_cleanup_does_not_enumerate_via_path(self):
        with patch.object(video_import, "gettempdir", return_value=str(self.root)):
            folder = video_import.create_import_folder()
            (folder / "CANARY_TEST_086.mp4").write_bytes(CANARY)
            with patch.object(video_import.os, "scandir", side_effect=AssertionError("Path enumeration")):
                video_import.remove_import_folder(folder)
            self.assertFalse(folder.exists())

    def test_export_uses_pipe_and_publishes_without_replacing(self):
        source = self.root / "CANARY_TEST_086.mp4"
        source.write_bytes(CANARY)
        destination = self.root / "CANARY_TEST_086_output"
        destination.mkdir()
        existing = destination / "frame_000001.jpg"
        existing.write_bytes(CANARY)
        commands = []

        @contextmanager
        def fake_process(command, _cancel, **_kwargs):
            commands.append(command)
            yield _encoded_process(JPEG_BOUNDARY + JPEG_PART)

        with patch.object(frame_engine, "require_ffmpeg", return_value=("ffmpeg", "ffprobe")), \
                patch.object(frame_engine, "_available_output_dir", return_value=destination), \
                patch.object(frame_engine, "_video_process", side_effect=fake_process):
            with self.assertRaisesRegex(frame_engine.FrameCutterError, "même nom"):
                frame_engine.extract_frames(source, self.root, 1, "JPEG", 1, lambda _: None, threading.Event())
        self.assertEqual(commands[0][-1], "pipe:1")
        self.assertEqual(existing.read_bytes(), CANARY)

    def test_export_preflights_global_frame_count_and_free_space(self):
        source = self.root / "CANARY_TEST_086.mp4"
        source.write_bytes(CANARY)
        for duration, portions, limit, free, message in (
            (5, ((0, 2), (3, 5)), 3, 10**12, "nombre maximal"),
            (2, ((0, 2),), 5, 0, "Espace disque"),
        ):
            with self.subTest(message=message), \
                    patch.object(frame_engine, "MAX_EXPORT_FRAMES", limit, create=True), \
                    patch("shutil.disk_usage", return_value=SimpleNamespace(free=free)), \
                    patch.object(frame_engine, "require_ffmpeg", return_value=("ffmpeg", "ffprobe")), \
                    patch.object(frame_engine, "_video_process") as process:
                with self.assertRaisesRegex(frame_engine.FrameCutterError, message):
                    frame_engine.extract_frames(source, self.root, 1, "PNG", duration, lambda _: None,
                                                threading.Event(), portions=portions)
                process.assert_not_called()

    def test_export_applies_byte_budget_and_reserve_across_portions(self):
        source = self.root / "CANARY_TEST_086.mp4"
        source.write_bytes(CANARY)
        ample = 2 * frame_engine.EXPORT_FREE_RESERVE

        @contextmanager
        def fake_process(*_args, **_kwargs):
            yield _encoded_process(JPEG_BOUNDARY + JPEG_PART)

        for limit, free, message in (
            (7, [ample], "volume maximal"),
            (100, [ample, frame_engine.EXPORT_FREE_RESERVE], "Espace disque"),
        ):
            with self.subTest(message=message), \
                    patch.object(Directory, "available_space", side_effect=[(space, 4096) for space in free]), \
                    patch.object(frame_engine, "MAX_EXPORT_BYTES", limit), \
                    patch.object(frame_engine, "require_ffmpeg", return_value=("ffmpeg", "ffprobe")), \
                    patch.object(frame_engine, "_video_process", side_effect=fake_process):
                with self.assertRaisesRegex(frame_engine.FrameCutterError, message) as error:
                    frame_engine.extract_frames(source, self.root, 1, "JPEG", 2, lambda _: None,
                                                threading.Event(), portions=((0, 1), (1, 2)))
                output = error.exception.output_dir
                self.assertEqual([entry.name for entry in output.iterdir()], ["frame_000001.jpg"])
                self.assertEqual((output / "frame_000001.jpg").read_bytes(), JPEG)

    def test_png_is_published_only_after_its_final_chunk(self):
        source = self.root / "CANARY_TEST_086.mp4"
        source.write_bytes(CANARY)

        def chunk(name, data):
            payload = name + data
            return len(data).to_bytes(4, "big") + payload + zlib.crc32(payload).to_bytes(4, "big")

        png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", b"\0\0\0\1\0\0\0\1\x08\x02\0\0\0")
               + chunk(b"IDAT", zlib.compress(b"\0\xff\0\0")) + chunk(b"IEND", b""))

        @contextmanager
        def fake_process(*_args, **_kwargs):
            yield _encoded_process(png + png[:-2])

        with patch.object(frame_engine, "require_ffmpeg", return_value=("ffmpeg", "ffprobe")), \
                patch.object(frame_engine, "_video_process", side_effect=fake_process):
            with self.assertRaisesRegex(frame_engine.FrameCutterError, "image incomplète") as error:
                frame_engine.extract_frames(source, self.root, 1, "PNG", 2, lambda _: None, threading.Event())
        output = error.exception.output_dir
        self.assertEqual([entry.name for entry in output.iterdir()], ["frame_000001.png"])
        self.assertEqual((output / "frame_000001.png").read_bytes(), png)

    def test_python_launchers_ignore_inherited_pythonpath(self):
        launcher = (ROOT / "Lancer Frame Cutter.bat").read_text(encoding="utf-8")
        with self.subTest("Frame Cutter"):
            self.assertIn('"%FC_PYTHON%" -E "%FC_DIR%app.py"', launcher)
        with self.subTest("yt-dlp"), patch.dict(os.environ, {"PYTHONPATH": "CANARY_TEST_086"}, clear=True), \
                patch.object(video_import, "IMPORT_TOOLS", self.root), \
                patch.object(video_import, "find_spec", return_value=object()), \
                patch.object(video_import, "_source_yt_dlp_version", return_value=video_import.YT_DLP_VERSION):
            _, env = video_import._platform_downloader(False)
            self.assertNotIn("PYTHONPATH", env)

    @unittest.skipUnless(os.name == "nt", "Publication Windows par handle")
    def test_saved_copy_does_not_rename_part_by_path(self):
        source_dir = self.root / "CANARY_TEST_086_import"
        source_dir.mkdir()
        source = source_dir / "CANARY_TEST_086.mp4"
        source.write_bytes(CANARY)
        (self.root / source.name).write_bytes(b"CANARY_TEST_086_existing")
        with patch.object(Path, "rename", side_effect=AssertionError("Path rename")):
            result = video_import.save_video_copy(source, self.root, threading.Event())
        self.assertEqual(result.name, "CANARY_TEST_086 (2).mp4")
        self.assertEqual(result.read_bytes(), CANARY)
        self.assertEqual((self.root / source.name).read_bytes(), b"CANARY_TEST_086_existing")

    def test_gallery_confirmation_delegates_to_checked_handle_delete(self):
        module = ast.parse((ROOT / "export_gallery.py").read_text(encoding="utf-8"))
        confirmation = next(node for node in ast.walk(module)
                            if isinstance(node, ast.FunctionDef) and node.name == "_confirm_delete")
        calls = [node.func for node in ast.walk(confirmation) if isinstance(node, ast.Call)]
        self.assertTrue(any(isinstance(call, ast.Name) and call.id == "delete_checked_file" for call in calls))
        self.assertFalse(any(isinstance(call, ast.Attribute) and call.attr == "unlink" for call in calls))

    def test_checked_delete_keeps_other_files_and_refuses_mismatched_identity(self):
        selected = self.root / "frame_000001.png"
        other = self.root / "frame_000002.png"
        selected.write_bytes(CANARY)
        other.write_bytes(CANARY)
        directory_info = self.root.lstat()
        with self.assertRaises(OSError):
            delete_checked_file(selected, directory_info, other.lstat())
        self.assertEqual(selected.read_bytes(), CANARY)
        delete_checked_file(selected, directory_info, selected.lstat())
        self.assertFalse(selected.exists())
        self.assertEqual(other.read_bytes(), CANARY)


if __name__ == "__main__":
    unittest.main()
