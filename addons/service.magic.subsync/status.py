# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Failure reasons, viewer texts and safe log lines. Import Kodi only inside functions."""

import hashlib
import json
import os
import re
from typing import NamedTuple, Optional

ADDON = "service.magic.subsync"
FOLDER = os.path.dirname(os.path.abspath(__file__))

# Names for the IDs in resources/language. settings.xml uses 32000 to 32019,
# 32037 and 32038 directly.
TEXTS = {
    "pair_title": 32011,
    "pair_bad_address": 32013,
    "pair_enter_code": 32014,
    "pair_code_matches": 32015,
    "pair_failed": 32016,
    "pair_done": 32017,
    "pair_update_tool": 32020,
    "hud_title": 32021,
    "stage_reading": 32022,
    "stage_comparing": 32023,
    "stage_cloud": 32024,
    "stage_confirming": 32025,
    "stage_loading": 32026,
    "hud_counter": 32027,  # {seconds}
    "badge_in_sync": 32028,
    "badge_corrected": 32029,
    "hud_moved": 32030,  # {shift}
    "failure_keeps_trying": 32031,
    "failure_final_file": 32032,
    "failure_final_film": 32033,
    "failure_keeps_timing": 32034,
    "failure_final_timing": 32035,
    "badge_corrected_by": 32036,  # {shift}
    "reason_not_loaded": 32040,
    "reason_unsupported": 32041,
    "reason_too_heavy": 32042,
    "reason_source_refused": 32043,
    "reason_reader_unsupported": 32044,
    "reason_server_unreachable": 32045,
    "reason_server_error": 32046,
    "reason_pairing_again": 32047,
    "reason_cloud_limit": 32048,
    "reason_no_match": 32049,
    "reason_internal": 32050,
    "reason_connection_lost": 32051,
    "reason_analysis_slow": 32052,
    "reason_not_resumed": 32053,
    "reason_not_switched": 32054,
    "reason_wrong_file": 32055,
    "reason_program_missing": 32056,
    # Messages about other add-ons. They belong to no film, so no Reason has them.
    "reason_old_addon": 32057,
    "failure_old_addon": 32058,
    "reason_provider": 32059,
    "failure_provider": 32060,
}


def text(name, **values):
    """Read one text in the Kodi language. A bad placeholder never raises."""
    import xbmcaddon

    result = xbmcaddon.Addon(ADDON).getLocalizedString(TEXTS[name])
    for key, value in values.items():
        result = result.replace("{" + key + "}", str(value))
    return result


# How much a message tells. While one stands, because nothing has succeeded since, only
# a higher rank gets another message. The viewer already knows the rest.
PLAIN, SERVER, PAIRING, FINAL = range(4)


class Reason(NamedTuple):
    scope: str  # "film" or "file" (the subtitle file)
    permanent: bool  # no later attempt can succeed for this scope
    text: Optional[str]  # noqa: UP045 - Python 3.9; name in TEXTS, None: only log it
    rank: int = PLAIN  # a permanent reason always counts as FINAL
    # Still true after a later success, so its message follows the success. Any other
    # failure is disproved by it: the success is the sign, and the message is dropped.
    lasting: bool = False
    # True of this computer, so it does not come again at every film, see Notices.
    once: Optional[str] = None  # noqa: UP045 - "version" or "start"


REASONS = {
    "not-loaded": Reason("file", True, "reason_not_loaded"),
    # Kodi refused a corrected copy. The subtitles stay, and a later copy can work.
    "not-switched": Reason("file", False, "reason_not_switched"),
    "unsupported": Reason("file", True, "reason_unsupported"),
    "too-heavy": Reason("film", False, "reason_too_heavy"),
    # The source is fast enough, but reading and decoding the sound takes this device too
    # long. That stays so for the whole film.
    "device-slow": Reason("film", False, "reason_analysis_slow"),
    # Says nothing about the speed. The next reading can work, so it is no film reason.
    "connection-lost": Reason("file", False, "reason_connection_lost"),
    "source-refused": Reason("film", True, "reason_source_refused", lasting=True),
    "reader-unsupported": Reason(
        "film", True, "reason_reader_unsupported", lasting=True, once="version"
    ),
    # Windows only: no ffmpeg program was found, or the found one does not start.
    "program-missing": Reason(
        "film", True, "reason_program_missing", lasting=True, once="start"
    ),
    "server-unreachable": Reason(
        "file", False, "reason_server_unreachable", SERVER, True
    ),
    "server-error": Reason("file", False, "reason_server_error", SERVER, True),
    # The server stays unusable, but the fallback can still align the subtitles.
    "pairing-again": Reason("file", False, "reason_pairing_again", PAIRING, True),
    # Also when only the reserve for starts and seeks is left.
    "cloud-limit": Reason("file", False, "reason_cloud_limit", lasting=True),
    "analysis-slow": Reason("file", False, "reason_analysis_slow"),
    "no-match": Reason("file", False, "reason_no_match"),
    # No sample declares it. It follows from all of them, see Fit.
    "wrong-file": Reason("file", False, "reason_wrong_file"),
    "internal": Reason("file", False, "reason_internal"),
    # Kodi stays paused after a hold. See Film.interrupt().
    "not-resumed": Reason("film", False, "reason_not_resumed", lasting=True),
    "viewer-choice": Reason("file", False, None),
    "manual-delay": Reason("file", False, None),
    "cancelled": Reason("file", False, None),
}

# Every way in which an alignment can fail, and A7, which gives no message because the
# viewer chose it. Several reasons: the cause decides.
PATHS = {
    "A1": ("source-refused",),  # address is not http(s)
    "A2": ("unsupported",),  # tracked download is too large or of another type
    "A3": ("not-loaded",),  # download never matches the selected track
    "A4": ("not-loaded",),  # recovery written off
    "A5": ("not-loaded",),  # recovery window passed
    "A6": ("not-loaded",),  # recovery cancelled while it waited
    "A7": ("manual-delay",),  # delay already set
    "B1": ("unsupported",),  # cue count, format, encoding or changed file
    "B2": ("not-loaded",),  # selection empty after a parser failure
    "B4": ("not-loaded",),  # the same, seen by valid()
    "B5": ("internal",),  # our tracks no longer match after a soundtrack change
    "B6": ("not-switched", "not-loaded"),  # failed or late switch
    "B7": ("not-switched", "not-loaded"),  # switch confirmed once, then lost
    "C1": ("not-switched",),  # index found, switch failed
    # every sample fails
    "C2": (
        "source-refused",
        "reader-unsupported",
        "program-missing",
        "too-heavy",
        "device-slow",
        "connection-lost",
        "internal",
    ),
    "C3": ("server-unreachable", "server-error", "pairing-again"),
    "C4": ("cloud-limit",),
    "C5": ("too-heavy",),  # cache stays low
    "C6": ("internal", "analysis-slow"),  # worker stuck or out of time
    # Tracked file gone, and later the track closes. Until then the session goes on.
    # A changed file is a new download.
    "C7": ("not-loaded",),
    "C8": ("no-match",),  # no usable window in the whole film
    "C9": ("internal",),  # repeated exception in the monitor loop
    "C10": ("not-resumed",),  # playback cannot be resumed
}


class Failure(Exception):
    """Why a step failed. Its text is safe for the log.

    stage: a short constant word such as "open". Never pass a message of another library.
    details: numbers only, for example mib=12.5, seconds=3.1. Other values are dropped.
    """

    def __init__(self, reason, stage="?", **details):
        self.reason = reason if reason in REASONS else "internal"
        self.stage = stage if re.fullmatch("[a-z][a-z -]{0,29}", stage) else "?"
        self.details = {k: v for k, v in details.items() if type(v) in (int, float)}
        super().__init__(
            " ".join(
                [self.stage, self.reason]
                + [f"{k} {v:g}" for k, v in self.details.items()]
            )
        )


# One sample that ends for one of these reasons proves nothing: the next one can work.
# Every other reason counts at once. It is permanent, or it comes from the home
# server, the cloud or Kodi.
RETRIED = {"connection-lost", "too-heavy", "device-slow", "analysis-slow", "internal"}
# The sound did not arrive in time.
READ_TOO_SLOW = ("too-heavy", "device-slow")
# Failed background readings for the same reason that prove it, without a good one between.
ATTEMPTS = 2
# Background samples in a row without a match that prove "no reliable match".
MISSES = 3
# Unexpected exceptions in the monitor loop without a success between them.
CRASHES = 3


class Attempts:
    """Decide which failed sample is a failure for the viewer.

    One object per subtitle file and soundtrack.
    """

    def __init__(self):
        self.unread = {}  # by reason, failed background readings since the last good one
        self.misses = 0  # background samples since the last success, without a result

    def finished(self):
        """The sound was read and analyzed, with or without a match."""
        self.unread = {}

    def succeeded(self):
        """A result counts: the subtitles are right, or a correction is planned."""
        self.misses = 0

    def declares(self, reason, *, held, waiting, aligned, proven, unconfirmed=False):
        """Count a failed sample. True: declare it, which also ends the holds.

        held: it was taken in a hold. waiting: a measurement waits for its second
        sample. aligned: an earlier result is in force, so misses are only logged.
        proven: that result is more than one match, which can be an accident as long
        as other frame rates are possible.
        unconfirmed: one sample matched under another frame rate, but no second one
        confirms it. The subtitles are probably wrong, also with an earlier result.
        """
        if reason == "no-match":
            self.finished()
            if unconfirmed:
                return True
            if not held:
                self.misses += 1
            if waiting:
                return False
            return held or (self.misses >= MISSES and not proven)
        if reason not in RETRIED:
            return True
        if held:
            # The hold itself failed, unless it has a measurement that waits.
            return not waiting
        self.unread[reason] = self.unread.get(reason, 0) + 1
        return self.unread[reason] >= ATTEMPTS and not waiting and not aligned

    def exhausted(self, *, proven):
        """The film has no place left to sample, so fewer misses must be enough."""
        return self.misses > 0 and not proven


# Places of the film without a match that make another version of it likely. In a film
# with fewer usable places all of them are enough, but one place never is.
WRONG_FILE_PLACES = 4
WRONG_FILE_FEWEST = 2


class Fit:
    """Whether one subtitle file fits the film, from all samples of this playback.

    Unlike Attempts it outlives a seek, another soundtrack and the session.
    missed: (begin, end) in film seconds of each sample that was analyzed without a match.
    matched: the index or a confirmed measurement has fitted once.
    usable: the places that the usual samples can reach in the whole film.
    ahead: another place follows, so the addon keeps trying.
    """

    def __init__(self):
        self.missed = []
        self.matched = False
        self.usable = WRONG_FILE_PLACES
        self.ahead = True

    def places(self):
        """How many of the missed samples share no sound with each other."""
        count, free = 0, float("-inf")
        for begin, end in sorted(self.missed, key=lambda sample: sample[1]):
            if begin >= free:
                count, free = count + 1, end
        return count

    def doubtful(self):
        needed = max(WRONG_FILE_FEWEST, min(self.usable, WRONG_FILE_PLACES))
        return not self.matched and self.places() >= needed


# From this movement on, in ms, the viewer sees the value instead of the badge.
LARGE_MOVE = 2000
# hud.py shows a success this long, and leaves a message alone for so long before it.
# A message replaces every other view at once, so it has to wait here.
SUCCESS_SECONDS = 3
READING_SECONDS = 8
MESSAGE_SECONDS = 12  # hud.py removes a message after this time


class Message(NamedTuple):
    """A failure that the viewer has yet to read."""

    key: tuple  # subtitle file, or None for the film, and reason
    rank: int
    doubtful: bool  # the present timing is probably wrong
    outlived: bool = False  # something has succeeded since the failure


class Notices:
    """Remember the messages about this computer that the viewer has read.

    A Reason with once="version" is told again after an update of the addon or of Kodi,
    and one with once="start" after the next start of Kodi.

    folder: the profile of the addon. window: its properties last until Kodi ends.
    versions: returns a text that names both versions.
    """

    def __init__(self, folder, window, versions):
        self.path = os.path.join(folder, "notices.json")
        self.window, self.versions = window, versions

    def saved(self):
        """{reason: versions}. A damaged file only means that a message comes again."""
        try:
            with open(self.path, encoding="utf-8") as f:
                found = json.load(f)
        except (OSError, ValueError):
            found = None
        return found if isinstance(found, dict) else {}

    def known(self, reason):
        once = REASONS[reason].once
        if not once:
            return False
        return self.read(reason, self.versions() if once == "version" else None)

    def read(self, key, state=None):
        """The viewer has read this message since Kodi started.

        state: a text. It must have been the same then, but Kodi may have restarted.
        """
        seen = self.window.getProperty("magic_subsync.told_" + key)
        if state is None:
            return bool(seen)
        return state in (seen, self.saved().get(key))

    def tell(self, reason):
        once = REASONS[reason].once
        if once:
            self.remember(reason, self.versions(), lasting=once == "version")

    def remember(self, key, state, *, lasting):
        """lasting: also after the next start of Kodi. See read()."""
        # Also holds until Kodi ends when the file cannot be written.
        self.window.setProperty("magic_subsync.told_" + key, state)
        if lasting:
            new = self.path + ".new"
            try:
                with open(new, "w", encoding="utf-8") as f:
                    json.dump({**self.saved(), key: state}, f)
                os.replace(new, self.path)
            except OSError:
                pass


class Film:
    """Take every failure and success of one film, and decide what the viewer sees.

    Only the monitor thread may call it. Everything waits here until show().

    reasons: the last reason per scope, for the log.
    told: keys of the messages that the viewer has seen.
    standing: rank of the last message if nothing has succeeded since, or None.
    promised: after a message the next success shows, also with the switch off.
    owed: the Message to show next, or None.
    message_from, read_until: when the last success has been seen, and the last message.
    message_until: when the last message has left the screen.
    fits: a Fit for each subtitle file.
    success: the success to show next: "in sync", or a movement in ms, or None.
    checked: subtitle files that had a success.
    crashes: unexpected exceptions since the last success.
    crashing: the last of them counts as a failure, and the loop has not worked since.
    notices: the Notices of this computer, or None.
    """

    def __init__(self, log, feedback, notices=None):
        self.log = log
        self.feedback = feedback
        self.notices = notices
        self.file = None
        self.reasons = {}
        self.told = set()
        self.standing = None
        self.promised = False
        self.owed = None
        self.message_from = self.read_until = self.message_until = 0
        self.fits = {}
        self.success = None
        self.checked = set()
        self.crashes = 0
        self.crashing = False

    def choose(self, file):
        """A newly chosen subtitle file starts fresh. Reasons of the film stay."""
        if file != self.file:
            self.file = file
            self.reasons.pop("file", None)
            self.standing = self.success = None
            self.crashes = 0
            if self.owed and self.owed.key[0]:
                self.owed = None

    def note(self, reason):
        """Log a reason when it changes. Return the key of its message."""
        scope = REASONS[reason].scope
        if self.reasons.get(scope) != reason:
            self.reasons[scope] = reason
            self.log(f"failure {reason} {scope}")
        return None if scope == "film" else self.file, reason

    def report(self, failure, *, final=False, doubtful=False):
        """Declare a failure. final: the session has ended with it."""
        key = self.note(failure.reason)
        rule = REASONS[failure.reason]
        if failure.reason in ("viewer-choice", "manual-delay"):
            self.owed = self.success = None
        if not rule.text or key in self.told:
            return
        if self.notices and self.notices.known(failure.reason):
            return
        rank = FINAL if final or rule.permanent else rule.rank
        known = self.owed.rank if self.owed else self.standing
        if known is None or rank > known:
            self.owed = Message(key, rank, doubtful)

    def crashed(self):
        """The monitor loop raised an exception. True: it goes on like this."""
        self.crashes += 1
        self.crashing = self.crashes >= CRASHES
        return self.crashing

    def succeeded(self, moved=None):
        """moved: ms that a verified correction moved the subtitles at the present
        position. None: a reliable result needs no change."""
        first = self.file not in self.checked
        self.checked.add(self.file)
        self.crashes = 0
        if moved is not None:
            self.success = moved
        elif self.success is None and (first or self.promised or self.owed):
            self.success = "in sync"
        self.standing = None
        if self.owed:
            lasting = REASONS[self.owed.key[1]].lasting
            self.owed = self.owed._replace(outlived=True) if lasting else None

    def fit(self):
        """The Fit of the present subtitle file."""
        return self.fits.setdefault(self.file, Fit())

    def file_fits(self):
        """The index or a confirmed measurement fits, also when no switch follows."""
        self.fit().matched = True

    def place_missed(self, begin, end, *, usable, ahead):
        """A sample was read and analyzed, and nothing matched. See Fit."""
        fit = self.fit()
        fit.missed.append((begin, end))
        fit.usable, fit.ahead = usable, ahead

    def hint_due(self, now):
        """Suggest another subtitle file now. Every other view comes first."""
        return (
            self.fit().doubtful()
            and (self.file, "wrong-file") not in self.told
            and self.owed is None
            and now >= max(self.message_from, self.message_until)
        )

    def hint(self, now):
        # Promise no more attempts after a final message or behind the last place.
        final = self.standing == FINAL or not self.fit().ahead
        key = self.file, "wrong-file"
        self.tell(Message(key, FINAL if final else PLAIN, True), now, False)
        # The next message waits until this one has left the screen.
        self.message_from = self.message_until
        if self.standing is None:
            self.standing = PLAIN  # "no reliable match" would tell less

    def server_answered(self):
        """The home server works again, so a message about it is no longer true.

        Return the reasons that the viewer has not read, and now never will.
        """
        if self.owed and self.owed.rank in (SERVER, PAIRING):
            self.owed = None
        return [
            reason
            for reason, rule in REASONS.items()
            if rule.rank in (SERVER, PAIRING) and (self.file, reason) not in self.told
        ]

    def interrupt(self, reason, now, *, aligned):
        """Show a message at once, also during a hold: the viewer has to act."""
        key = self.note(reason)
        if key not in self.told:
            self.tell(Message(key, REASONS[reason].rank, False), now, aligned)

    def tell(self, message, now, aligned):
        file, reason = message.key
        if aligned and not message.doubtful:
            final, retry = "failure_final_timing", "failure_keeps_timing"
        else:
            final = "failure_final_file" if file else "failure_final_film"
            retry = "failure_keeps_trying"
        self.told.add(message.key)
        if self.notices:
            self.notices.tell(reason)
        self.promised = True
        self.read_until = now + READING_SECONDS
        self.message_until = now + MESSAGE_SECONDS
        self.feedback.failure(
            REASONS[reason].text, final if message.rank == FINAL else retry
        )

    def other_message(self, now):
        """A message that is not about this film is on the screen from now on."""
        self.read_until = now + READING_SECONDS
        self.message_from = self.message_until = now + MESSAGE_SECONDS

    def show(self, now, *, waiting, aligned, badges, active):
        """Show what is due. A success comes first, and a message when it has been seen.

        In this order the message is true: the subtitles keep the timing that the
        success has just confirmed, and the next success has its badge.
        now: time.monotonic(). waiting: the second sample of a measurement can still
        come, so no message now. aligned: a result is in force and its track is open.
        badges: the viewer's switch. active: a session goes on with the subtitles.
        """
        success, self.success = self.success, None
        if success is not None and (badges or self.promised):
            self.promised = False
            self.message_from = max(now, self.read_until) + SUCCESS_SECONDS
            if success == "in sync":
                self.feedback.in_sync()
            elif abs(success) >= LARGE_MOVE:
                self.feedback.moved(success)
            else:
                self.feedback.show(success)
        if self.owed and not waiting and now >= self.message_from:
            message, self.owed = self.owed, None
            self.tell(message, now, aligned)
            if not message.outlived:
                self.standing = message.rank
        if active and not waiting and self.hint_due(now):
            self.hint(now)


CONTAINERS = ("avi", "m2ts", "m4v", "mkv", "mov", "mp4", "mpg", "ts", "webm", "wmv")


def film_line(url, size, seconds, codec, channels, language, fps):
    """Describe a film for the log. Only known words and numbers pass, never its name."""

    def word(value, pattern):
        value = str(value or "").strip().lower()
        return value if re.fullmatch(pattern, value) else "?"

    path = url.split("|")[0].split("?")[0].split("#")[0]
    container = path.rsplit(".", 1)[-1].lower()
    known = size and seconds
    fps = f"{fps:.3f}" if isinstance(fps, float) else str(fps or "").replace(",", ".")
    return " ".join(
        [
            "film",
            f"{size / 2**20:.0f} MiB" if size else "? MiB",
            f"{seconds:.0f} s" if seconds else "? s",
            f"{size * 8 / seconds / 1e6:.1f} Mbit/s" if known else "? Mbit/s",
            container if container in CONTAINERS else "?",
            "audio",
            word(codec, r"[a-z0-9_.+-]{1,16}"),
            word(channels, r"[0-9.]{1,4}"),
            word(language, r"[a-z]{2,3}(?:[-_][a-z0-9]{2,4})?"),
            "fps",
            word(fps, r"[0-9]{1,3}(?:\.[0-9]{1,6})?"),
        ]
    )


def error(exc):
    """Describe an unexpected exception by class and innermost own line, never its message."""
    where = "?"
    trace = exc.__traceback__
    while trace:
        path = os.path.abspath(trace.tb_frame.f_code.co_filename)
        if os.path.dirname(path) == FOLDER:
            where = f"{os.path.basename(path)}:{trace.tb_lineno}"
        trace = trace.tb_next
    return f"error {type(exc).__name__} {where}"


def build(folder=FOLDER):
    """Hash every installed file, so that two builds of one version differ in the log."""
    try:
        digest = hashlib.sha256()
        names = []
        for parent, folders, files in os.walk(folder):
            folders[:] = [name for name in folders if name != "__pycache__"]
            names += [
                os.path.relpath(os.path.join(parent, name), folder) for name in files
            ]
        for name in sorted(names):
            with open(os.path.join(folder, name), "rb") as f:
                data = f.read()
            digest.update(f"{name}\0{len(data)}\0".encode())
            digest.update(data)
        return digest.hexdigest()[:8]
    except (OSError, ValueError):
        return "?"
