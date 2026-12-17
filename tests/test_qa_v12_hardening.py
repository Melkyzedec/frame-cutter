"""QA v12 : lanceur, nettoyage verrouillé, copie durable, processus orphelins, annulation réseau.

Exemples exclusivement fictifs (préfixe CANARY_TEST_, domaine example.test). Les seules connexions
ouvertes restent sur la boucle locale 127.0.0.1.
"""

import errno
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import venv
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import safe_files
import video_import
from export_gallery import ExportGallery
from frame_engine import (
    FrameCutterError,
    OperationCancelled,
    _video_process,
    extract_frames,
    probe_video,
    read_preview_frame,
)
from video_import import (
    IMPORT_MARKER,
    IMPORT_MARKER_CONTENT,
    clean_abandoned_imports,
    create_import_folder,
    download_video,
    parse_video_link,
    remove_import_folder,
    save_video_copy,
)


PROJECT = Path(__file__).resolve().parents[1]
LAUNCHER = PROJECT / "Lancer Frame Cutter.bat"


# --- T-1 : tous les appels FFmpeg sont limités aux fichiers locaux ------------------------------------


class ProtocolWhitelistTests(unittest.TestCase):
    def test_every_ffmpeg_call_requires_the_file_only_protocol_whitelist(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "CANARY_TEST_video.mp4"
            source.write_bytes(b"CANARY_TEST")
            frame = root / "frame_000001.png"
            frame.write_bytes(b"CANARY_TEST")

            def extract(**options):
                extract_frames(source, root, 5, "JPEG", 4.0, lambda _: None, threading.Event(), **options)

            calls = {
                "analyse": lambda: probe_video(source),
                "aperçu": lambda: read_preview_frame(source, 0, 160, 90, threading.Event()),
                "aperçu positionné": lambda: read_preview_frame(source, 1.5, 160, 90, threading.Event()),
                "extraction": extract,
                "extraction de passages": lambda: extract(portions=((0.0, 1.0), (2.0, 3.0))),
                "extraction par intervalle": lambda: extract(interval_seconds=2),
                "galerie": lambda: ExportGallery._decode(queue.Queue(), 1, frame, threading.Event(), (160, 90)),
            }
            for name, run in calls.items():
                with self.subTest(call=name), \
                        patch("frame_engine.require_ffmpeg", return_value=("ffmpeg", "ffprobe")), \
                        patch("frame_engine.subprocess.Popen", side_effect=OSError("CANARY_TEST")) as popen:
                    if name == "galerie":
                        run()
                    else:
                        with self.assertRaises(FrameCutterError):
                            run()
                    popen.assert_called_once()
                    command = popen.call_args.args[0]
                    self.assertEqual(command.count("-protocol_whitelist"), 1)
                    position = command.index("-protocol_whitelist")
                    self.assertEqual(command[position + 1], "file")
                    self.assertLess(position, command.index("-i"))


# --- FS-1 : un dossier verrouillé garde son marqueur --------------------------------------------------


class LockedImportCleanupTests(unittest.TestCase):
    LOCKED = "CANARY_TEST_verrou.mp4"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp_root = Path(temp.name).resolve()
        patcher = patch("video_import.gettempdir", return_value=str(self.temp_root))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.close_active_imports)

    def close_active_imports(self):
        for folder in list(video_import._active_imports):
            if folder.is_relative_to(self.temp_root):
                video_import._active_imports.pop(folder).close()

    def filled_import(self):
        folder = create_import_folder()
        (folder / self.LOCKED).write_bytes(b"CANARY_TEST")
        (folder / "CANARY_TEST_sous-dossier").mkdir()
        (folder / "CANARY_TEST_sous-dossier" / "CANARY_TEST.part").write_bytes(b"CANARY_TEST")
        return folder

    def locked_unlink(self, failures):
        real_unlink = safe_files.Directory.remove
        attempts = []

        def unlink(directory, name, *args, **kwargs):
            if name == self.LOCKED:
                attempts.append(name)
                if len(attempts) <= failures:
                    raise PermissionError(errno.EACCES, "CANARY_TEST verrou")
            return real_unlink(directory, name, *args, **kwargs)

        return patch.object(safe_files.Directory, "remove", autospec=True, side_effect=unlink), attempts

    def test_a_locked_folder_keeps_its_marker_and_is_cleaned_at_the_next_start(self):
        folder = self.filled_import()
        locked, attempts = self.locked_unlink(failures=10**6)
        with locked:
            remove_import_folder(folder)
        self.assertGreater(len(attempts), 1, "La suppression doit être réessayée.")
        self.assertEqual((folder / IMPORT_MARKER).read_bytes(), IMPORT_MARKER_CONTENT)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), sorted([IMPORT_MARKER, self.LOCKED]))
        clean_abandoned_imports()
        self.assertFalse(folder.exists())

    def test_a_short_lock_is_overcome_by_retrying(self):
        folder = self.filled_import()
        locked, attempts = self.locked_unlink(failures=2)
        with locked:
            remove_import_folder(folder)
        self.assertEqual(len(attempts), 3)
        self.assertFalse(folder.exists())

    def test_startup_cleanup_also_keeps_the_marker_of_a_locked_folder(self):
        folder = self.temp_root / ("frame-cutter-v2-" + "a" * 32)
        folder.mkdir()
        (folder / IMPORT_MARKER).write_bytes(IMPORT_MARKER_CONTENT)
        (folder / self.LOCKED).write_bytes(b"CANARY_TEST")
        locked, _ = self.locked_unlink(failures=10**6)
        with locked:
            clean_abandoned_imports()
        self.assertEqual((folder / IMPORT_MARKER).read_bytes(), IMPORT_MARKER_CONTENT)
        clean_abandoned_imports()
        self.assertFalse(folder.exists())

    def test_the_marker_is_restored_when_the_empty_folder_cannot_be_removed(self):
        folder = self.filled_import()
        real_rmdir = safe_files.Directory.delete

        def rmdir(directory):
            if getattr(directory, "name", folder.name) == folder.name:
                raise PermissionError(errno.EACCES, "CANARY_TEST dossier occupé")
            return real_rmdir(directory)

        with patch.object(safe_files.Directory, "delete", autospec=True, side_effect=rmdir):
            remove_import_folder(folder)
        self.assertEqual([p.name for p in folder.iterdir()], [IMPORT_MARKER])
        clean_abandoned_imports()
        self.assertFalse(folder.exists())


# --- FS-2 : copie durable malgré un antivirus ---------------------------------------------------------


class DurableCopyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.destination = root / "CANARY_TEST_choisi"
        self.destination.mkdir()
        (root / "CANARY_TEST_import").mkdir()
        self.source = root / "CANARY_TEST_import" / "CANARY_TEST_video.mp4"
        self.source.write_bytes(b"CANARY_TEST_video")
        patcher = patch("video_import.MIN_FREE_BYTES", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def locked_unlink(self):
        owner, method = (safe_files, "_delete") if os.name == "nt" else (safe_files.Directory, "remove")
        return patch.object(owner, method, side_effect=PermissionError(errno.EACCES, "CANARY_TEST verrou"))

    def test_a_locked_staging_file_never_hides_the_cancellation(self):
        cancel = threading.Event()

        def cancel_during_flush(_descriptor):
            cancel.set()

        with patch("video_import.os.fsync", side_effect=cancel_during_flush), self.locked_unlink() as unlink:
            with self.assertRaises(OperationCancelled):
                save_video_copy(self.source, self.destination, cancel)
        unlink.assert_called()

    def test_a_locked_staging_file_never_hides_the_original_error(self):
        for code, expected in ((errno.ENOSPC, "Espace disque insuffisant"), (errno.EIO, "Impossible de copier")):
            with self.subTest(code=code), \
                    patch("video_import.os.fsync", side_effect=OSError(code, "CANARY_TEST")), \
                    self.locked_unlink() as unlink:
                with self.assertRaisesRegex(FrameCutterError, expected):
                    save_video_copy(self.source, self.destination, threading.Event())
                unlink.assert_called()

    def test_a_locked_staging_file_never_hides_a_functional_error(self):
        with patch("video_import.os.fsync", side_effect=FrameCutterError("CANARY_TEST d’origine")), \
                self.locked_unlink():
            with self.assertRaisesRegex(FrameCutterError, "CANARY_TEST d’origine"):
                save_video_copy(self.source, self.destination, threading.Event())


# --- NET-1 : annulation et échéance pendant une lecture réseau silencieuse ----------------------------


class _PlainConnection(HTTPConnection):
    """Same public-address connector, without TLS, so a loopback server can stay silent."""

    def __init__(self, *args, context=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = video_import._connect_public


class _SilentServer:
    """Accept one connection, send a fixed beginning of answer, then say nothing more."""

    def __init__(self, answer=b""):
        self.answer = answer

    def __enter__(self):
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.listener.settimeout(10)
        self.port = self.listener.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.serve)
        self.thread.start()
        return self

    def serve(self):
        try:
            peer, _ = self.listener.accept()
        except OSError:
            return
        with peer:
            try:
                peer.recv(65536)
                if self.answer:
                    peer.sendall(self.answer)
            except OSError:
                pass
            self.stop.wait(20)

    def __exit__(self, *_args):
        self.stop.set()
        self.thread.join()
        self.listener.close()
        return False


BODY_START = (b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b"\x00\x00\x00\x18ftypisom" + b"CANARY_TEST")


class NetworkInterruptionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        for patcher in (patch("video_import._is_public_ip", return_value=True),
                        patch("video_import.MIN_FREE_BYTES", 0),
                        patch("video_import.NETWORK_TIMEOUT", 8)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_download(self, url, cancel, plain=True):
        link = video_import.VideoLink(url)
        started = time.monotonic()
        try:
            if plain:
                with patch("video_import._PublicHttpsConnection", _PlainConnection):
                    download_video(link, self.folder, cancel)
            else:
                download_video(link, self.folder, cancel)
        finally:
            self.elapsed = time.monotonic() - started

    def test_cancel_interrupts_a_silent_server(self):
        for phase, answer in (("open", b""), ("read", BODY_START)):
            with self.subTest(phase=phase), _SilentServer(answer) as server:
                shutil.rmtree(self.folder)
                self.folder.mkdir()
                cancel = threading.Event()
                timer = threading.Timer(0.5, cancel.set)
                timer.start()
                self.addCleanup(timer.cancel)
                with self.assertRaises(OperationCancelled):
                    self.run_download(f"https://127.0.0.1:{server.port}/CANARY_TEST.mp4", cancel)
                self.assertLess(self.elapsed, 4)

    def test_the_deadline_interrupts_a_silent_server(self):
        for phase, answer in (("open", b""), ("read", BODY_START)):
            with self.subTest(phase=phase), _SilentServer(answer) as server, \
                    patch("video_import.IMPORT_TIMEOUT", 0.7):
                shutil.rmtree(self.folder)
                self.folder.mkdir()
                with self.assertRaisesRegex(FrameCutterError, "dépassé 15 minutes"):
                    self.run_download(f"https://127.0.0.1:{server.port}/CANARY_TEST.mp4", threading.Event())
                self.assertLess(self.elapsed, 4)

    def test_cancel_interrupts_a_silent_tls_handshake(self):
        with _SilentServer() as server:
            cancel = threading.Event()
            timer = threading.Timer(0.5, cancel.set)
            timer.start()
            self.addCleanup(timer.cancel)
            with self.assertRaises(OperationCancelled):
                self.run_download(f"https://127.0.0.1:{server.port}/CANARY_TEST.mp4", cancel, plain=False)
            self.assertLess(self.elapsed, 4)

    def test_no_watcher_thread_survives_a_download(self):
        before = threading.active_count()
        link = parse_video_link("https://example.test/CANARY_TEST.mp4")
        with patch("video_import.build_opener") as opener:
            opener.return_value.open.side_effect = TimeoutError("CANARY_TEST")
            with self.assertRaisesRegex(FrameCutterError, "Connexion impossible"):
                download_video(link, self.folder, threading.Event())
        self.assertEqual(threading.active_count(), before)


# --- REPO-1 : fins de ligne ---------------------------------------------------------------------------


class RepositoryAttributesTests(unittest.TestCase):
    def test_text_files_use_lf_and_launchers_keep_crlf(self):
        lines = [line.split() for line in (PROJECT / ".gitattributes").read_text(encoding="utf-8").splitlines()
                 if line.strip() and not line.startswith("#")]
        self.assertIn(["*", "text=auto", "eol=lf"], lines)
        self.assertIn(["*.bat", "text", "eol=crlf"], lines)
        # La dernière règle correspondante l’emporte : la règle générale doit précéder celle des lanceurs.
        self.assertLess(lines.index(["*", "text=auto", "eol=lf"]), lines.index(["*.bat", "text", "eol=crlf"]))


class VideoCancellationLifecycleTests(unittest.TestCase):
    def test_cancellation_closes_the_job_before_the_pipe_reader_can_finish(self):
        cancel = threading.Event()
        pipes_closed = threading.Event()
        close_calls = []
        process = Mock(_handle=1234)
        process.poll.return_value = None

        def close_job():
            close_calls.append(1)
            pipes_closed.set()

        with patch("frame_engine.os", SimpleNamespace(name="nt")), \
                patch("frame_engine.subprocess.Popen") as popen, \
                patch("frame_engine._create_kill_job", return_value=close_job):
            popen.return_value.__enter__.return_value = process
            with _video_process(["example-ffmpeg"], cancel):
                cancel.set()
                # A child which inherited stdout/stderr keeps the reader inside this scope until the job closes.
                self.assertTrue(pipes_closed.wait(2), "Job fermé seulement après la sortie du lecteur.")
            self.assertEqual(close_calls, [1])


# --- Vérifications propres à Windows (le projet et son intégration continue sont sous Windows) --------

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    from frame_engine import kill_on_close_job

    def _process_ended(pid: int, timeout_ms: int = 5000) -> bool:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return True
        try:
            return kernel32.WaitForSingleObject(handle, timeout_ms) == 0
        finally:
            kernel32.CloseHandle(handle)

    # Processus fictif qui lance un petit-fils silencieux puis note son identifiant.
    _SPAWN_GRANDCHILD = (
        "import subprocess, sys, time; time.sleep(0.5); "
        "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        "print(child.pid, flush=True); open('CANARY_TEST_pid.txt', 'w').write(str(child.pid))"
    )

    class OrphanProcessTests(unittest.TestCase):
        def test_cancelling_a_launcher_releases_inherited_output_pipes(self):
            cancel = threading.Event()
            launcher = (
                "import subprocess, sys, time; time.sleep(0.5); "
                "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)'], "
                "stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr); "
                "print(child.pid, flush=True); time.sleep(30)"
            )
            # Bound even the initial read if the fixture fails to start the child.
            watchdog = threading.Timer(5, cancel.set)
            watchdog.start()
            child_pid = None
            try:
                with _video_process([sys.executable, "-I", "-c", launcher], cancel) as process:
                    child_pid = int(process.stdout.readline())
                    cancel.set()
                    process.communicate(timeout=3)
                self.assert_ended(child_pid)
            finally:
                watchdog.cancel()
                watchdog.join()
                if child_pid is not None and not _process_ended(child_pid, timeout_ms=100):
                    os.kill(child_pid, 9)
                    _process_ended(child_pid)

        def setUp(self):
            temp = tempfile.TemporaryDirectory()
            self.addCleanup(temp.cleanup)
            self.root = Path(temp.name).resolve()

        def assert_ended(self, pid):
            ended = _process_ended(pid)
            if not ended:
                os.kill(pid, 9)
                _process_ended(pid)
            self.assertTrue(ended, "Un processus est resté orphelin.")

        def test_ffmpeg_processes_take_their_children_with_them(self):
            previous = Path.cwd()
            os.chdir(self.root)
            try:
                with _video_process([sys.executable, "-I", "-c", _SPAWN_GRANDCHILD], None) as process:
                    pid = int(process.stdout.readline())
                    process.wait(timeout=10)
            finally:
                os.chdir(previous)
            self.assert_ended(pid)

        def test_downloader_processes_take_their_children_with_them(self):
            command = [sys.executable, "-I", "-c", _SPAWN_GRANDCHILD + "; sys.exit(1)"]
            with patch("video_import._platform_downloader", return_value=(command, os.environ.copy())), \
                    patch("video_import.require_ffmpeg", return_value=("ffmpeg", "ffprobe")):
                with self.assertRaises(FrameCutterError):
                    video_import._download_platform(
                        parse_video_link("https://www.instagram.com/reel/abcdefghijk/"), self.root,
                        threading.Event(), time.monotonic() + 30)
            self.assert_ended(int((self.root / "CANARY_TEST_pid.txt").read_text()))

        def test_closing_the_job_stops_the_attached_process(self):
            with subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"]) as process:
                try:
                    with kill_on_close_job(process):
                        self.assertIsNone(process.poll())
                    process.wait(timeout=5)
                finally:
                    process.kill()

        def test_a_refused_attachment_does_not_block_the_work(self):
            with subprocess.Popen([sys.executable, "-I", "-c", "pass"]) as process:
                process.wait(timeout=10)
                reached = []
                # Un processus terminé ne peut plus être rattaché : le travail continue malgré tout.
                with kill_on_close_job(process):
                    reached.append(True)
            with kill_on_close_job(object()):
                reached.append(True)
            self.assertEqual(reached, [True, True])

    class WindowsFileLockTests(unittest.TestCase):
        def setUp(self):
            temp = tempfile.TemporaryDirectory()
            self.addCleanup(temp.cleanup)
            self.root = Path(temp.name).resolve()

        def test_a_really_locked_file_keeps_the_folder_cleanable(self):
            with patch("video_import.gettempdir", return_value=str(self.root)):
                folder = create_import_folder()
                with (folder / "CANARY_TEST_verrou.mp4").open("wb"):
                    remove_import_folder(folder)
                    self.assertEqual((folder / IMPORT_MARKER).read_bytes(), IMPORT_MARKER_CONTENT)
                clean_abandoned_imports()
            self.assertFalse(folder.exists())

        def save_with_locked_rename(self, failures):
            destination = self.root / "CANARY_TEST_choisi"
            destination.mkdir()
            (self.root / "CANARY_TEST_import").mkdir()
            source = self.root / "CANARY_TEST_import" / "CANARY_TEST_video.mp4"
            source.write_bytes(b"CANARY_TEST_video")
            real_rename = safe_files._rename
            attempts = []

            def rename(handle, parent, target):
                attempts.append(target)
                if len(attempts) <= failures:
                    raise PermissionError(errno.EACCES, "CANARY_TEST antivirus")
                return real_rename(handle, parent, target)

            with patch("video_import.MIN_FREE_BYTES", 0), \
                    patch.object(safe_files, "_rename", side_effect=rename):
                try:
                    return save_video_copy(source, destination, threading.Event()), destination, attempts
                except FrameCutterError as exc:
                    return exc, destination, attempts

        def test_a_short_antivirus_lock_is_overcome(self):
            saved, destination, attempts = self.save_with_locked_rename(failures=2)
            self.assertEqual(saved, destination / "CANARY_TEST_video.mp4")
            self.assertEqual(len(attempts), 3)
            self.assertEqual([p.name for p in destination.iterdir()], ["CANARY_TEST_video.mp4"])

        def test_a_lasting_antivirus_lock_gives_a_clear_error_and_no_partial_file(self):
            error, destination, attempts = self.save_with_locked_rename(failures=10**6)
            self.assertIsInstance(error, FrameCutterError)
            self.assertIn("Impossible de copier", str(error))
            self.assertTrue(1 < len(attempts) <= 10)
            self.assertEqual(list(destination.iterdir()), [])

    # --- T-2 : le lanceur est réellement exécuté, avec un PATH fictif ---------------------------------

    class LauncherExecutionTests(unittest.TestCase):
        """WIN-1, SEC-1 et SEC-2 : dossier accentué, programmes et modules piégés."""

        @classmethod
        def setUpClass(cls):
            temp = tempfile.TemporaryDirectory()
            cls.addClassCleanup(temp.cleanup)
            cls.root = Path(temp.name).resolve() / "CANARY_TEST_Hélène"
            cls.root.mkdir()
            venv.EnvBuilder(with_pip=False).create(cls.root / "venv")
            cls.python_dir = cls.root / "venv" / "Scripts"

        def setUp(self):
            self.case = Path(tempfile.mkdtemp(dir=self.root))
            self.app_dir = self.case / "CANARY_TEST_appli"
            self.trap = self.case / "CANARY_TEST_courant"
            self.fake_py = self.case / "CANARY_TEST_py"
            for folder in (self.app_dir, self.trap, self.fake_py):
                folder.mkdir()
            (self.app_dir / "app.py").write_text(
                "import sys\nfrom pathlib import Path\n"
                "Path(__file__).with_name('CANARY_TEST_lance.txt').write_text(sys.executable, encoding='utf-8')\n",
                encoding="utf-8")
            shutil.copyfile(LAUNCHER, self.app_dir / LAUNCHER.name)
            # Programmes et modules piégés du dossier courant : chacun laisse une trace s’il est exécuté.
            for name in ("chcp", "py", "python"):
                for suffix in (".bat", ".cmd"):
                    (self.trap / f"{name}{suffix}").write_bytes(
                        f'@echo off\r\n>"%~dp0piege_{name}.txt" echo CANARY_TEST\r\n'.encode("ascii"))
            for module in ("tkinter", "app"):
                (self.trap / f"{module}.py").write_text(
                    "from pathlib import Path\n"
                    f"Path(__file__).with_name('piege_module_{module}.txt').write_text('CANARY_TEST')\n",
                    encoding="utf-8")
            # PYTHONPATH piégé : seuls les contrôles lancés avec « -c » sans isolement le chargeraient.
            (self.trap / "sitecustomize.py").write_text(
                "import sys\nfrom pathlib import Path\n"
                "if '-c' in sys.orig_argv:\n"
                "    Path(__file__).with_name('piege_pythonpath.txt').write_text('CANARY_TEST')\n",
                encoding="utf-8")

        def launch(self, *path_entries):
            env = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith("PYTHON")
                   and key.upper() not in {"PATH", "NODEFAULTCURRENTDIRECTORYINEXEPATH"}}
            env["PATH"] = os.pathsep.join(str(entry) for entry in path_entries)
            env["PYTHONPATH"] = str(self.trap)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            command_shell = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
            # Console masquée distincte : le changement de page de codes ne touche pas celle des tests.
            return subprocess.run(
                [str(command_shell), "/d", "/c", "call", str(self.app_dir / LAUNCHER.name)], cwd=self.trap, env=env,
                stdin=subprocess.DEVNULL, capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW,
            )

        def assert_no_trap_ran(self):
            self.assertEqual(sorted(p.name for p in self.trap.glob("piege_*")), [])

        def assert_started_with_the_accented_python(self, result):
            output = result.stdout.decode("utf-8", errors="replace")
            self.assertEqual(result.returncode, 0, output)
            self.assert_no_trap_ran()
            witness = self.app_dir / "CANARY_TEST_lance.txt"
            self.assertTrue(witness.is_file(), output)
            self.assertEqual(Path(witness.read_text(encoding="utf-8")), self.python_dir / "python.exe")
            self.assertIn("Frame Cutter s'ouvre", output)

        def test_python_found_in_an_accented_folder_starts_the_application(self):
            self.assert_started_with_the_accented_python(self.launch(self.python_dir))

        def test_the_py_launcher_is_called_isolated_and_in_utf8(self):
            interpreter = os.path.relpath(self.python_dir / "python.exe", self.fake_py)
            self.assertTrue(interpreter.isascii())
            (self.fake_py / "py.cmd").write_bytes(
                f'@echo off\r\n>>"%~dp0arguments.txt" echo %*\r\necho %~dp0{interpreter}\r\n'.encode("ascii"))
            result = self.launch(self.fake_py)
            arguments = (self.fake_py / "arguments.txt").read_bytes().decode("utf-8", errors="replace")
            self.assertTrue(arguments.startswith("-3 -I -X utf8 -c "), arguments)
            # Le faux « py » renvoie un chemin avec « .. » : l’application démarre avec cet interpréteur.
            self.assertEqual(result.returncode, 0, result.stdout.decode("utf-8", errors="replace"))
            self.assertTrue((self.app_dir / "CANARY_TEST_lance.txt").is_file())
            self.assert_no_trap_ran()

        def test_without_python_the_traps_stay_unused_and_the_cause_is_explained(self):
            result = self.launch(self.fake_py)
            self.assertEqual(result.returncode, 1)
            self.assertIn("est introuvable", result.stdout.decode("utf-8", errors="replace"))
            self.assertFalse((self.app_dir / "CANARY_TEST_lance.txt").exists())
            self.assert_no_trap_ran()

        def test_a_naive_launcher_is_rejected_by_these_checks(self):
            (self.app_dir / LAUNCHER.name).write_bytes(b"@echo off\r\npython app.py\r\n")
            with self.assertRaises(AssertionError):
                self.assert_started_with_the_accented_python(self.launch(self.python_dir))


if __name__ == "__main__":
    unittest.main()
