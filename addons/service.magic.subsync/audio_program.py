# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Read the sound of a film with an installed ffmpeg program, for Kodi on Windows.

Only audio_reader.py uses this module. It gives the program an address of its own relay,
so the program sees neither the source nor more data than the limits of the sample allow.
"""

import contextlib
import os
import re
import subprocess
import sys
import threading

from status import Failure

NAME = "ffmpeg.exe"
RATE = 16000
SAMPLE_BYTES = 2
PIPE_CHUNK = 65536
# The first start can be slow, because Windows checks a new program for viruses.
CHECK_TIME = 5
# Also how fast a program ends after a cancellation or at the deadline.
LOOK_INTERVAL = 0.1
END_TIME = 2
# From the end of the output to the end of the program, which tells its exit code.
EXIT_TIME = 1
CREATE_NO_WINDOW = 0x08000000  # subprocess has this name on Windows only
# The same limits as in audio_reader.decode_sample(). Without them a playlist behind the
# address could make the program open other addresses.
INPUT_OPTIONS = (
    ("-protocol_whitelist", "http,tcp"),
    ("-format_whitelist", "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2"),
    ("-seekable", "1"),
    ("-rw_timeout", "9000000"),
    ("-probesize", "500000"),
    ("-analyzeduration", "500000"),
)
# "<" scales the weights of the channels that exist to a sum of 1. So this is the center
# when the layout has one, which is also the only channel of mono, or else front left.
# first_pts=0 puts silence before a soundtrack that begins later, and async=1 into gaps
# of more than 10 ms. Without them, all later sound would come too early.
SPEECH_FILTER = (
    f"pan=mono|c0<FC+0.001*FL,aresample={RATE}:async=1:min_hard_comp=0.01:first_pts=0"
)


def find(setting, folders=None):
    """Path of the program from the setting or from PATH, or None.

    shutil.which() is no choice here: on Windows it looks in the current folder first.
    A batch file is refused, because Windows starts it with a shell.
    """
    if folders is None:
        folders = os.environ.get("PATH", "")
    paths = [setting.strip()]
    paths += [
        os.path.join(folder.strip('"'), NAME) for folder in folders.split(os.pathsep)
    ]
    for path in paths:
        good = os.path.isabs(path) and path.lower().endswith(".exe")
        if good and os.path.isfile(path):
            return path
    return None


programs = set()  # those that run now
programs_lock = threading.Lock()
closing = threading.Event()  # the addon ends, so no other program may start


def end_all():
    """End every program at once, and let no other one start. Kodi is about to quit."""
    with programs_lock:
        closing.set()
        for process in programs:
            with contextlib.suppress(OSError):
                process.kill()


def start_program(command):
    """Start a program without a shell or a window. Only its output is kept."""
    # A proxy cannot reach the relay, and a report file would hold the local address.
    unwanted = ("HTTP_PROXY", "FFREPORT")
    env = {k: v for k, v in os.environ.items() if k.upper() not in unwanted}
    with programs_lock:
        if closing.is_set():
            raise Failure("cancelled", "program start")
        try:
            process = subprocess.Popen(
                command,
                bufsize=0,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                # Its messages can hold the local address, and nobody reads them.
                stderr=subprocess.DEVNULL,
                env=env,
                creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
        except (OSError, ValueError):
            raise Failure("internal", "program start") from None
        programs.add(process)
    return process


class ProgramRun:
    """One run of the program. The end of the "with" block ends it in every case.

    A thread takes the output, so that a full pipe never blocks the program.
    limit: bytes of output that are wanted. received: called with their count so far.
    """

    def __init__(self, command, limit, received=lambda count: None):
        self.command, self.limit, self.received = command, limit, received
        self.output = bytearray()
        self.left = threading.Event()

    def __enter__(self):
        self.process = start_program(self.command)
        self.collector = threading.Thread(target=self.collect, daemon=True)
        self.collector.start()
        return self

    def __exit__(self, *_):
        self.left.set()
        with contextlib.suppress(OSError):
            self.process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.process.wait(END_TIME)
        with programs_lock:
            programs.discard(self.process)
        self.collector.join(END_TIME)

    def collect(self):
        # Some package managers install a small starter, and the real program outlives it.
        # That one ends when it finds this pipe and the relay closed.
        with contextlib.suppress(OSError), self.process.stdout as pipe:
            while len(self.output) < self.limit and not self.left.is_set():
                data = pipe.read(PIPE_CHUNK)
                if not data:
                    break
                self.output += data[: self.limit - len(self.output)]
                self.received(len(self.output))

    def collected(self, seconds):
        """Wait so long for the end of the output, or for all that is wanted."""
        self.collector.join(seconds)
        return not self.collector.is_alive()

    def exit_code(self):
        """None: it still runs, although its output has ended."""
        try:
            return self.process.wait(EXIT_TIME)
        except subprocess.TimeoutExpired:
            return None


def read_version(path):
    """The version that the program reports, or a Failure when it does not work."""
    with ProgramRun([path, "-version"], 200) as run:
        if not run.collected(CHECK_TIME):
            raise Failure("internal", "program silent")
        found = re.match(rb"ffmpeg version (\S+)", run.output)
    if not found:
        raise Failure("internal", "program version")
    return found[1]


def sample_command(path, local, start, seconds, audio):
    """The command line for one sample. local: address of the relay.

    -ss before -i counts from the first timestamp of the file, as Kodi's player does.
    decode_sample() uses the times in the file, so a film that does not begin at 0 gets
    another place there.
    """
    return [
        path,
        *("-nostdin", "-hide_banner", "-loglevel", "quiet"),
        *(word for option in INPUT_OPTIONS for word in option),
        *("-ss", f"{start:.3f}", "-i", local),
        *("-map", f"0:a:{audio}", "-t", f"{seconds:g}", "-af", SPEECH_FILTER),
        *("-ac", "1", "-f", "s16le", "-"),
    ]


def read_sample(path, link, local, start, seconds, audio):
    """Return (rate, PCM) of one stretch of film sound, or raise Failure.

    link: the SourceLink of the relay, with the progress, deadline and cancellation.
    """

    def received(count):
        link.progress.add_audio(count / SAMPLE_BYTES / RATE)

    audio = link.progress.track = max(0, audio)
    wanted = round(seconds * RATE) * SAMPLE_BYTES
    command = sample_command(path, local.decode(), start, seconds, audio)
    with ProgramRun(command, wanted, received) as run:
        while not run.collected(LOOK_INTERVAL):
            if link.halted():
                raise Failure("internal", "read")
        output = run.output
        if len(output) < wanted and run.exit_code() != 0:
            raise Failure("internal", "program failed")
    if link.halted() == "cancelled":
        raise Failure("cancelled", "read")
    if not output:
        raise Failure("internal", "program silent")
    # Zeros alone stand for a gap in the soundtrack.
    if len(output) <= wanted * 0.92 or output.count(0) == len(output):
        raise Failure("no-match", "short audio")
    return RATE, output.ljust(wanted, b"\0")
