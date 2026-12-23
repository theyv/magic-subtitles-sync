# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""The way of Windows: an ffmpeg program reads the sound through the relay. No Kodi.

It runs here with the installed ffmpeg, on a generated film from a local socket. Small
scripts stand in for programs that are missing, fail, hang or write too much.
"""

import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "addons/service.magic.subsync")
)

import audio_program
import audio_reader as reader
import test_subsync_ffmpeg as films

Failure = reader.Failure
NO_PROGRAM, NO_LIBRARY = films.NO_PROGRAM, films.MISSING
SHELL = "#!/bin/sh\nPATH=/usr/bin:/bin\n"
SCRIPT = f"""{SHELL}
if [ "$1" = -version ]; then echo "ffmpeg version 9.9-test Copyright"; exit; fi
"""
TONE = "yes ab | head -c 320000"  # 10 s that are not silent
FOREVER = "while :; do sleep 0.05; done"


class ProgramCase(films.SoundCase):
    """After each test every program has ended, and the log has nothing private."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.lines, self.processes = [], []
        start = audio_program.start_program

        def noted(command):
            self.processes.append(start(command))
            return self.processes[-1]

        for patch in (
            mock.patch.object(reader, "report", self.lines.append),
            mock.patch.object(reader, "working_programs", set()),
            mock.patch.object(reader, "reads_with_program", lambda: True),
            mock.patch.object(audio_program, "start_program", noted),
            mock.patch.dict(os.environ, PATH=""),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(audio_program.closing.clear)
        self.threads = set(threading.enumerate())

    def tearDown(self):
        for process in self.processes:
            # A code means that the system has no such process any more.
            self.assertIsNotNone(process.returncode)
        self.assertEqual(audio_program.programs, set())
        left = set(threading.enumerate()) - self.threads
        self.assertFalse([t for t in left if "collect" in repr(t)])
        for line in self.lines:
            self.assertRegex(
                line,
                r"^decoder ffmpeg [\w.+?-]+ self-test (passed|failed [a-z -]+) \d\.\d s$",
            )

    def script(self, text, name="ffmpeg.exe"):
        path = self.folder / name
        path.write_text(text if text.startswith(SHELL) else SCRIPT + text)
        path.chmod(0o755)
        return str(path)

    def serve(self, data):
        self.source = films.FilmSource(data)
        self.addCleanup(self.source.close)
        return self.source

    def sample(self, program, start=0, audio=0, active=lambda: True, **more):
        limit = more.pop("limit", 10**8)
        return reader.sample(
            self.source.url, start, 10, active, limit, audio, program=program, **more
        )

    def failure(self, *args, **more):
        with self.assertRaises(Failure) as caught:
            self.sample(*args, **more)
        for private in ("127.0.0.1", "secret", str(self.folder)):
            self.assertNotIn(private, str(caught.exception))
        return caught.exception.reason, caught.exception.stage


@unittest.skipIf(NO_PROGRAM, NO_PROGRAM)
class InstalledProgram(ProgramCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            film, late = Path(folder) / "film.mkv", Path(folder) / "late.mkv"
            films.make_film(film)
            films.make_film(late, begin=1.5)
            cls.film, cls.late = film.read_bytes(), late.read_bytes()

    def setUp(self):
        super().setUp()
        self.program = str(self.folder / "ffmpeg.exe")
        os.symlink(films.PROGRAM, self.program)
        self.serve(self.film)

    def test_each_soundtrack_as_with_the_functions(self):
        for track in films.TRACKS:
            for start in (0, 17.3):
                with self.subTest(track=films.TRACKS[track], start=start):
                    progress = reader.SampleProgress()
                    # Another soundtrack never replaces TrueHD here.
                    sound = self.sample(
                        self.program, start, track, instead=0, progress=progress
                    )
                    self.assertEqual(sound[0], 16000)
                    self.assert_speech(sound, start, 10)
                    self.assertEqual((progress.track, progress.audio), (track, 10))
                    self.assertGreater(progress.data, 10**5)
                    if NO_LIBRARY:
                        continue
                    with mock.patch.object(reader, "reads_with_program", lambda: False):
                        other = reader.sample(
                            self.source.url, start, 10, lambda: True, 10**8, track
                        )
                    for got, right in zip(films.beats(*sound), films.beats(*other)):
                        self.assertAlmostEqual(got, right, delta=0.02)
        checks = [line for line in self.lines if "passed" in line]
        self.assertEqual(len(checks), 1 + (not NO_LIBRARY))

    def test_a_film_that_begins_later_keeps_the_clock_of_the_player(self):
        self.source.data = self.late
        for start in (0, 17.3):
            self.assert_speech(self.sample(self.program, start), start, 10)

    def test_a_short_gap_in_the_soundtrack(self):
        """Sound after a gap of 50 ms is not 50 ms early."""
        film = self.folder / "gap.mkv"
        tones = f"aevalsrc={films.SPEECH}:c=mono:s=48000:d=30"
        gap = "asetpts=PTS+gte(T\\,20)*0.05/TB"
        command = [films.PROGRAM, "-nostdin", "-v", "error", "-f", "lavfi", "-i", tones]
        command += ["-af", gap, "-c:a", "pcm_s16le", str(film)]
        subprocess.run(command, check=True)
        self.source.data = film.read_bytes()
        found = films.beats(*self.sample(self.program, 17))
        right = [t + 0.05 * (t > 3) for t in films.expected_beats(17, 10)]
        found = [t for t in found if t > 0.5][: len(right)]
        self.assertEqual(len(found), len(right))
        for got, wanted in zip(found, right):
            self.assertAlmostEqual(got, wanted, delta=0.02)

    def test_a_playlist_opens_no_other_address(self):
        other = films.FilmSource(self.film)
        self.addCleanup(other.close)
        address = other.address + "/other.ts"
        for playlist in (
            f"#EXTM3U\n#EXT-X-TARGETDURATION:40\n#EXTINF:40,\n{address}\n#EXT-X-ENDLIST\n",
            f"ffconcat version 1.0\nfile {address}\n",
        ):
            self.source.data = playlist.encode()
            self.assertEqual(self.failure(self.program), ("internal", "program failed"))
        self.assertEqual(other.asked, [])

    def test_the_limits_of_a_sample(self):
        reason, stage = self.failure(self.program, limit=100000)
        self.assertEqual(reason, "too-heavy")
        self.assertRegex(stage, "^(read|program failed) data limit$")
        began = time.monotonic()
        self.sample(self.program, pace=2 * len(self.film))
        self.assertGreater(time.monotonic() - began, 0.1)

    def test_deadline_and_cancellation_of_a_silent_source(self):
        self.sample(self.program)
        self.source.stall = 200000
        for cancel, result in (
            (False, ("too-heavy", "read deadline")),
            (True, ("cancelled", "read cancelled")),
        ):
            began = time.monotonic()
            end = began + 0.7
            found = self.failure(
                self.program,
                active=lambda end=end, cancel=cancel: (
                    not cancel or time.monotonic() < end
                ),
                deadline=None if cancel else end,
            )
            self.assertEqual(found, result)
            self.assertLess(time.monotonic() - began, 1.6)

    def test_a_soundtrack_that_does_not_exist(self):
        self.assertEqual(
            self.failure(self.program, audio=9), ("internal", "program failed")
        )

    def test_the_program_behind_a_starter_ends_too(self):
        """Some package managers install a small program that starts the real one."""
        note = self.folder / "number"
        starter = self.script(
            f'"{films.PROGRAM}" "$@" & echo $! > "{note}"; wait', "starter.exe"
        )
        self.source.stall = 200000
        end = time.monotonic() + 1
        found = self.failure(starter, active=lambda: time.monotonic() < end)
        self.assertEqual(found[0], "cancelled")
        number = int(note.read_text())
        for _ in range(50):
            try:
                os.kill(number, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail("the real program still runs")


class FakeProgram(ProgramCase):
    def setUp(self):
        super().setUp()
        self.serve(bytes(1000))

    def test_programs_that_do_not_work(self):
        for text, result in (
            ("exit 1", ("internal", "program failed")),
            (f"{TONE} | head -c 1000; exit 1", ("internal", "program failed")),
            ("exit 0", ("internal", "program silent")),
            (f"{TONE} | head -c 1000", ("no-match", "short audio")),
            ("head -c 320000 /dev/zero", ("no-match", "short audio")),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.failure(self.script(text)), result)

    def test_much_output_and_error_text_block_nothing(self):
        noise = "head -c 3000000 /dev/zero >&2"
        program = self.script(f"{noise}; {TONE}; {noise}; yes")
        rate, pcm = self.sample(program)
        self.assertEqual((rate, len(pcm)), (16000, 320000))

    def test_a_program_that_ignores_every_signal(self):
        deaf = self.script(f"trap '' HUP INT PIPE TERM; {FOREVER}")
        reader.choose_reader(deaf)
        for cancel, reason in ((False, "too-heavy"), (True, "cancelled")):
            began = time.monotonic()
            end = began + 0.4
            found = self.failure(
                deaf,
                active=lambda end=end, cancel=cancel: (
                    not cancel or time.monotonic() < end
                ),
                deadline=None if cancel else end,
            )
            self.assertEqual(found[0], reason)
            self.assertLess(time.monotonic() - began, 1.5)

    def test_the_end_of_kodi_ends_the_program(self):
        deaf = self.script(f"trap '' HUP INT PIPE TERM; {FOREVER}")
        found = []
        # Nothing cancels this sample: its thread may be gone when Kodi quits.
        sample = threading.Thread(target=lambda: found.append(self.failure(deaf)))
        sample.start()
        while len(self.processes) < 2:
            time.sleep(0.01)
        reader.close()
        self.processes[-1].wait(1)
        sample.join(3)
        self.assertEqual(found, [("internal", "program failed")])
        self.assertEqual(self.failure(deaf)[1], "program start")
        self.assertEqual(len(self.processes), 2)

    def test_the_check_before_the_first_use(self):
        """Without a good result it runs again, so a repair needs no restart."""
        broken = self.folder / "broken.exe"
        broken.write_bytes(b"no program")
        for setting, stage in (
            ("", "not found"),
            (str(self.folder / "absent.exe"), "not found"),
            (str(broken), "program start"),
            (self.script(SHELL + "exit 1", "a.exe"), "program version"),
            (self.script(SHELL + "echo hello", "b.exe"), "program version"),
            (self.script(SHELL + FOREVER, "c.exe"), "program silent"),
        ):
            limit = 0.5 if stage == "program silent" else 5
            with mock.patch.object(audio_program, "CHECK_TIME", limit):
                with self.subTest(stage=stage):
                    with self.assertRaises(Failure) as caught:
                        reader.choose_reader(setting)
                    self.assertEqual(caught.exception.reason, "program-missing")
                    self.assertIn(f"ffmpeg ? self-test failed {stage} ", self.lines[-1])
        good = self.script("")
        count = len(self.lines)
        for _ in range(2):
            reader.choose_reader(good)
        self.assertEqual(len(self.lines), count + 1)
        self.assertIn("ffmpeg 9.9-test self-test passed ", self.lines[-1])


class Search(unittest.TestCase):
    def test_only_named_folders_and_real_files(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name).resolve()
            for place in ("path", "own", "here", "here/sub"):
                (folder / place).mkdir()
                (folder / place / "ffmpeg.exe").touch()
            (folder / "own/ffmpeg.bat").touch()
            in_path = str(folder / "path/ffmpeg.exe")
            own = str(folder / "own/ffmpeg.exe")
            before = os.getcwd()
            os.chdir(folder / "here")
            try:
                for setting, path, found in (
                    (own, [folder / "path"], own),
                    (f" {own} ", [], own),
                    ("", [folder / "empty", folder / "path"], in_path),
                    ("", [f'"{folder / "path"}"'], in_path),
                    (str(folder / "own"), [folder / "path"], in_path),
                    (str(folder / "own/ffmpeg.bat"), [], None),
                    # Everything that depends on the current folder.
                    ("ffmpeg.exe", ["", ".", "sub", "./sub"], None),
                ):
                    with self.subTest(setting=setting, path=path):
                        folders = os.pathsep.join(map(str, path))
                        self.assertEqual(audio_program.find(setting, folders), found)
                        with mock.patch.dict(os.environ, PATH=folders):
                            self.assertEqual(audio_program.find(setting), found)
            finally:
                os.chdir(before)


class Windows(unittest.TestCase):
    def test_start_without_a_window_or_a_shell(self):
        env = {"HTTP_PROXY": "http://proxy", "FFReport": "file=x", "SystemRoot": "C:"}
        with mock.patch.object(sys, "platform", "win32"):
            self.assertTrue(reader.reads_with_program())
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(audio_program.subprocess, "Popen") as start:
                    process = audio_program.start_program(
                        ["C:\\ffmpeg.exe", "-version"]
                    )
        audio_program.programs.discard(process)
        (command,), options = start.call_args
        self.assertEqual(command, ["C:\\ffmpeg.exe", "-version"])
        self.assertEqual(options["creationflags"], 0x08000000)  # CREATE_NO_WINDOW
        self.assertFalse(options.get("shell"))
        self.assertEqual(options["env"], {"SystemRoot": "C:"})
        for stream in ("stdin", "stderr"):
            self.assertEqual(options[stream], audio_program.subprocess.DEVNULL)

    def test_the_command_has_only_the_local_address(self):
        local = b"http://127.0.0.1:1/0f"
        with mock.patch.object(audio_program, "ProgramRun") as run:
            link = reader.SourceLink("https://source.invalid/a.mkv", lambda: True, 1)
            with self.assertRaises(Failure):
                run.return_value.__enter__.return_value.output = b""
                run.return_value.__enter__.return_value.exit_code.return_value = 1
                audio_program.read_sample("C:\\ffmpeg.exe", link, local, 60, 65, 2)
        command = run.call_args[0][0]
        self.assertEqual(command[command.index("-i") + 1], local.decode())
        self.assertNotIn("source.invalid", " ".join(command))
        for option, value in (
            ("-protocol_whitelist", "http,tcp"),
            ("-format_whitelist", "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2"),
            ("-ss", "60.000"),
            ("-map", "0:a:2"),
            ("-t", "65"),
        ):
            self.assertEqual(command[command.index(option) + 1], value)
        # What comes before -i belongs to the film, not to the output.
        self.assertLess(command.index("-ss"), command.index("-i"))
        self.assertTrue(all(re.fullmatch(r"[ -~]+", word) for word in command))


if __name__ == "__main__":
    unittest.main()
