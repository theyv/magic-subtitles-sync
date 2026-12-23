# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Retiming for the active OpenSubtitles download. Only the monitor controls Kodi."""

import contextlib
import glob
import json
import os
import re
import stat
import threading
import time
import uuid
from typing import NamedTuple

import align
import audio_reader
import guide
import hud
import lan
import other_addons
import sampling
import status
import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

monitor = xbmc.Monitor()
win = xbmcgui.Window(10000)
temp = xbmcvfs.translatePath("special://profile/addon_data/service.magic.subsync/")
os.makedirs(temp, exist_ok=True)
align.budget = align.SyncBudget(temp)

LENGTH = sampling.LENGTH
NEXT = 155
CLOUD_NEXT = 210
LOOKAHEAD = 330
# The speed test ends by itself after 6 s.
TEST_TIME = 8
# Each one after the first since a start or a seek needs this much cache, in %.
REPEAT_CACHE = 20
ATTACH_GRACE = 30
MAX_SIZE = 2 * 1024**2
# Kodi may report a subtitle selection this many seconds late, or report one
# that failed. A reading asked for later than that tells the truth.
SELECTION_CACHE = 1.0
# The longest that one attempt to switch tracks may take, with its check.
SWITCH_TIME = 4
SWITCH_TRIES = 3
SWITCH_PAUSE = 5
# Kodi's player thread carries out a selection when it is free. A seek over the
# network, as after a soundtrack change, can hold it for seconds.
REQUEST_TIME = 10
COPY_TRIES = 2
# Seconds to read the index and to search for a frame rate ratio: before the first
# sample, then in the background.
INDEX_TIMES = (6, 8), (20, 40)
# Time for a blocked connection to end, and for the comparison at ratio 1.
INDEX_ROOM = 6
# Wait after each failed attempt.
INDEX_PAUSES = 20, 60, 180
# Seconds of playback with a cache too low for any reading, until that is a failure.
CACHE_TIME = 180
# A worker ends within this time after its job was given up, or it is stuck. Whatever
# keeps the next sample from starting for so long does not end soon either.
STUCK_TIME = 90
# Kodi has this long to resume playback after a hold, until the viewer is asked.
RESUME_TIME = 5
# Kodi can report a video for a moment that it already closes. Reading the player fails
# then. After this many seconds that is an error.
CLOSING_TIME = 10
# Nothing is shown for a shorter video. Some source add-ons play one before the film.
SHORT_VIDEO = 120
# The message about the provider waits this long after the start of a film, so that no
# pause of the first seconds replaces it.
PROVIDER_WAIT = 30
# The film line waits this long for the size of the file.
FILM_LINE_TIME = 60
# Languages as the provider writes them (pl, eng, pt-br) and as Kodi reads them (pt_br).
TAG = r"(?:[a-z]{2,3}|[a-z]{2}[-_][a-z0-9]{2,4})"
# The provider puts the language last. It is a code, or any name from Kodi's dialog,
# such as "portuguese (brazil)", so only the part before it identifies a download.
DOWNLOAD = re.compile(
    r"(TempSubtitle\.[0-9a-f]{8}|os_auto_[0-9]+)(?:\.(.*))?", re.IGNORECASE | re.DOTALL
)
MANUAL_FOLDER = "/addon_data/service.subtitles.opensubtitles-com/temp"
KODI_COPY = re.compile(
    r"TempSubtitle\.([^.]*)\.(?:srt|vtt|ass|ssa)", re.IGNORECASE | re.DOTALL
)
worker = None
old_addon = "off"  # the last answer, for the log


def log(msg):
    xbmc.log("OS-AUTO: " + msg, xbmc.LOGINFO)


audio_reader.report = log


def versions():
    """What decides whether this Kodi offers its FFmpeg to the addon."""
    addon = xbmcaddon.Addon().getAddonInfo("version")
    return f"addon {addon} kodi {xbmc.getInfoLabel('System.BuildVersion')}"


notices = status.Notices(temp, win, versions)


def alone(session):
    """The old add-on is certainly off, so this one may read, pause and correct.

    Somebody can enable it at any time, so ask Kodi at every use. Any other answer
    also discards what the session (or None) has measured but not confirmed.
    """
    global old_addon
    before, old_addon = old_addon, other_addons.old_addon()
    if old_addon != before:
        log("old add-on " + old_addon)
    if old_addon == "off":
        return True
    if session:
        session.discard_unconfirmed()
    return False


def program_setting():
    """The path of an ffmpeg program that the viewer entered. Only Windows uses it."""
    try:
        return xbmcaddon.Addon().getSettings().getString("ffmpeg_path")
    except Exception:  # noqa: BLE001 - PATH may still have the program
        return ""


def call(method, **params):
    return json.loads(
        xbmc.executeJSONRPC(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "Player." + method,
                    "params": {"playerid": 1, **params},
                }
            )
        )
    ).get("result")


def properties(tracks=False):
    keys = ["subtitleenabled", "currentsubtitle", "currentaudiostream", "speed"]
    if tracks:
        keys.append("subtitles")
    asked = time.monotonic()
    data = call("GetProperties", properties=keys)
    return {**data, "asked": asked} if data else {}


def settled(data, since):
    """The reading cannot come from Kodi's cache of the time before since."""
    return data.get("asked", 0) >= since + SELECTION_CACHE


def selection(data):
    sub = data.get("currentsubtitle") or {}
    return sub.get("index", -1), (data.get("currentaudiostream") or {}).get("index", -1)


def last_download():
    """Return path, time and size of the last download for any video.

    Kodi keeps its name until it exits, so it can be older than the playback.
    A size of 0: the provider has not written it yet, or never will. Without a file
    the time is 0 as well.
    """
    path = win.getProperty("os_com:last_loaded_subtitle")
    if not path:
        return None
    if path.startswith("special://"):
        path = xbmcvfs.translatePath(path)
    try:
        info = os.stat(path)
    except OSError:
        return path, 0, 0
    if stat.S_ISREG(info.st_mode):
        return path, info.st_mtime_ns, info.st_size
    return path, 0, 0


def tracked(url):
    """Return the last download when it is for this video, usable or not."""
    if win.getProperty("os_com:last_loaded_subtitle_for") == url:
        return last_download()


def source(url):
    file = tracked(url)
    if (
        file
        and file[0].lower().endswith((".srt", ".ass", ".ssa", ".vtt"))
        and 0 < file[2] <= MAX_SIZE
    ):
        return file


def followed(url, file):
    """The session of this download may go on: it is the last one, or it was deleted.

    The session holds its content. A file that has changed is a new download.
    """
    return tracked(url) in (file, (file[0], 0, 0), None)


def split_name(path):
    """Return the name of a subtitle file before its language, and the language in it."""
    stem = os.path.splitext(os.path.basename(path))[0]
    match = DOWNLOAD.fullmatch(stem)
    if match:
        return match[1], match[2] or ""
    base, _, tag = stem.rpartition(".")
    return (base, tag) if base and re.fullmatch(TAG, tag, re.IGNORECASE) else (stem, "")


def language(path):
    """Return the language of a subtitle file as a code, "" when Kodi knows none."""
    tag = split_name(path)[1].strip().lower()
    if tag and not re.fullmatch(TAG, tag):
        tag = (xbmc.convertLanguage(tag, xbmc.ISO_639_1) or "").lower()
        if not re.fullmatch(TAG, tag):
            return ""
    # Kodi converts to "pb", but does not know it in the name of a file.
    return "pt-br" if tag in ("pb", "pob") else tag.replace("_", "-")


def words(name):
    """Split a name where Kodi does when it looks for a language in a file name."""
    return [word for word in re.split("[ .-]+", name) if word]


def names(base, tag):
    """List the track names that Kodi can make of a file name, see split_name().

    It drops the last part that it knows as a language: "x.pt-br" becomes "x pt"
    in Breton, "x.portuguese (brazil)" becomes "x (brazil)" in Portuguese.
    """
    base, parts = words(base.casefold()), words(tag.casefold())
    shorter = [base + parts[:i] + parts[i + 1 :] for i in range(len(parts))]
    return [base, base + parts, *shorter]


def title(sub):
    """Kodi may strip the language and wrap the localized marker in parentheses."""
    name = sub.get("name", "").casefold().strip()
    suffix = xbmc.getLocalizedString(21602).casefold().strip(" ()")
    for marker in {suffix, "external"}:
        if not marker:
            continue
        for label in (f"({marker})", marker):
            if name == label:
                return "", True
            if name.endswith(" " + label):
                return name[: -len(label)].rstrip(), True
    return name, bool(sub.get("isexternal"))


def compatible(sub, lang):
    if sub.get("isexternal") is False:
        return False
    actual = sub.get("language", "").lower().split("-")[0]
    parts = lang.split("-")
    if not lang or actual in ("", "und", "unk", *parts):
        return True
    if (lang, actual) == ("pt-br", "pb"):  # Kodi's own code
        return True
    expected = xbmc.convertLanguage(parts[0], xbmc.ISO_639_1)
    return bool(expected and expected == xbmc.convertLanguage(actual, xbmc.ISO_639_1))


def named_download(file, subs, previous):
    """Accept an exact unique stem even when en and pl arrive in the same poll."""
    base, tag = split_name(file[0])
    lang = language(file[0])
    accepted = names(base, tag)
    matches = [
        i
        for i, sub in enumerate(subs)
        if words(title(sub)[0]) in accepted and compatible(sub, lang)
    ]
    if len(matches) != 1 or base.casefold().startswith("audio_sync_"):
        return None
    index = matches[0]
    if subs[index].get("index") != index:
        return None
    if previous is not None and (
        index < len(previous) or subs[: len(previous)] != previous
    ):
        return None
    return index


def listed_download(file, subs, previous, manual_index=None):
    """Return the index of the download in Kodi's list, selected or not."""
    if manual_download(file):
        return manual_index
    index = named_download(file, subs, previous)
    if index is not None or os.path.basename(file[0]).startswith("os_auto_"):
        return index
    # A provider may set the window properties before AddSubtitle completes.
    # An unlabelled track needs to be a witnessed, single addition.
    if previous is not None:
        found = [len(previous)] if subs[:-1] == previous else []
    else:
        found = [i for i, sub in enumerate(subs) if title(sub)[1]]
    if len(found) != 1 or found[0] >= len(subs):
        return None
    sub = subs[found[0]]
    if (
        title(sub)[0]
        or sub.get("index") != found[0]
        or not compatible(sub, language(file[0]))
    ):
        return None
    return found[0]


def empty_in_kodi(path):
    with xbmcvfs.File(path) as check:
        return check.readBytes(1) == b""


def fresh_autoload(file):
    path, modified, _ = file
    return (
        re.fullmatch(
            r"os_auto_[0-9]+\.(?:.*\.)?(?:srt|vtt|ass|ssa)",
            os.path.basename(path),
            re.IGNORECASE | re.DOTALL,
        )
        and -2 <= time.time() - modified / 1e9 <= 30
        and os.path.normpath(os.path.dirname(path))
        == os.path.normpath(xbmcvfs.translatePath("special://temp/"))
    )


def cloud_spent(reserve):
    """The limit of OpenSubtitles is used up, for longer than the pause after a job."""
    budget = align.budget
    return budget.spent(budget.now() + align.JOB_PAUSE, reserve)


feedback = hud.Feedback()


class Player(xbmc.Player):
    """leftover: the last download at the last start or end of a playback.

    The callback reads it, because the monitor loop can notice a new playback late,
    when the provider has already written a new file. After a restart of the service
    nothing tells when the download came, so it counts as a leftover too.
    """

    leftover = last_download()
    generation = 0
    seek_id = 0
    resumes = 0

    def onPlayBackSeek(self, time, seekOffset):
        self.seek_id += 1

    def onPlayBackResumed(self):
        self.resumes += 1

    def onPlayBackStarted(self):
        self.next_playback()

    def onPlayBackStopped(self):
        self.next_playback()

    def onPlayBackEnded(self):
        self.next_playback()

    def next_playback(self):
        self.generation += 1
        feedback.close()
        self.leftover = last_download()


player = Player()


class PlayerClosed(Exception):
    """Kodi has no video to read from, although it may just have reported one."""


def read_player(name):
    """Call player.<name>() for the time, the length or the address of the video.

    Kodi raises RuntimeError from the moment when it closes the video, also right
    after isPlayingVideo() was true. Playback.tick() tells the end from an error.
    """
    try:
        return getattr(player, name)()
    except RuntimeError:
        raise PlayerClosed from None


def cache():
    try:
        return int(xbmc.getInfoLabel("Player.CacheLevel") or 0)
    except (RuntimeError, ValueError):
        return 0


def cache_floor():
    """The level at which a reading beside playback must give way to it."""
    return max(12, min(45, cache() - 6))


def delayed():
    """The viewer set a subtitle delay. An empty label is not a statement."""
    return bool(re.search("[1-9]", xbmc.getInfoLabel("Player.SubtitleDelay")))


def busy():
    return worker is not None and worker.is_alive()


class Request(NamedTuple):
    """A track that the addon asked Kodi to select."""

    index: int
    before: frozenset  # what Kodi may still show until it obeys
    since: float


class Times(NamedTuple):
    """A correction of the subtitle file, and what it is based on."""

    ratio: float  # frame rate ratio, film time / subtitle time
    anchors: list  # offsets for align.shift(), from scaled times onward
    points: dict  # measured offsets under this ratio, by film time in ms
    guided: bool  # the times come from the index

    def moves_like(self, other):
        return (self.ratio, self.anchors) == (other.ratio, other.anchors)


class Session:
    """One subtitle file in one playback, from its first track to its last correction.

    track: the track in force.
    ratio, anchors, points, guided: its times, see Times.
    original_cues, cues: with the times of the file, and scaled by ratio.
    ratio_open: nothing proves a ratio yet, so a sample that does not match tries others.
    evidence: the matches of samples under any ratio since then. A seek keeps them.
    wanted: planned Times whose switch is not verified yet.
    index_due: when to try the index again, None: never.
    unmeasured: a new result was not yet compared with the index for the log.
    request: None, or the last selection of our own that Kodi may not have carried out.
    ignored: how many requests in a row it did not carry out in REQUEST_TIME.
    disabled: False, or the reason why it ended.
    lost: None, or the time since which the track in force does not open.
    starved: None, or the time since which the cache is too low for any reading.
    stuck: None, or the time since which an old worker blocks the next job.
    unresumed: None, or the time since which Kodi does not resume after a hold.
    choice: what the viewer wants after the end: subtitles on, and which track.
    listed, chosen: how many tracks Kodi listed at that choice, and its time.
    pending: None, or a measurement that waits for a second one, see waits().
    ready: when the next sample may start. It is late from then on, but not in a pause.
    strong: the home server or the cloud has measured the current soundtrack.
    outcome: what the present hold has led to, for the log.
    copy, copy_state: Kodi's own copy of a manual download, see replaced().
    late: by token, copies given to Kodi that it did not list in time.
    arrived: by index, such copies and those of an interrupted switch, with the
        plan and content of each. Kodi may still select them for REQUEST_TIME.
    """

    def __init__(self, url, file, track, tracks, film, access, lost=None):
        self.film = film
        self.access = access
        self.failure = None
        self.stage = "index"
        self.url = url
        self.file = file
        self.generation = player.generation
        self.track = track
        self.tracks = tracks
        self.original = track[0]
        self.original_track = tracks[self.original]
        self.disabled = False
        self.choice = True, track[0]
        self.listed = len(tracks)
        self.chosen = 0
        self.request = None
        self.ignored = 0
        self.lost = lost
        self.step = 0
        self.late = {}
        self.arrived = {}
        self.arrival = 0
        self.settling = 0
        self.arriving = None
        self.unswitched = 0
        self.paired = False
        self.unclouded = False  # the log has the line about a long pause of the cloud
        self.soundless = False  # nothing here reads sound, and the index made up for it
        self.read_endpoint()
        self.audio_only = win.getProperty("magic_subsync.audio_only") == "1"
        self.holding = False
        self.outcome = None
        self.panel = None
        self.pending = None
        self.stuck = self.unresumed = None
        with open(file[0], "rb") as f:
            self.raw = f.read(MAX_SIZE + 1)
        whole = len(self.raw) == file[2]
        self.original_cues = align.timings(self.raw) if whole else []
        self.copy = self.copy_state = None
        if manual_download(file):
            self.copy = next(
                (
                    p
                    for p, tag in kodi_copies(file)
                    if lists_copy(tracks[track[0]], tag)
                ),
                None,
            )
        self.unchanged()
        self.reset(True)
        # Kodi's cache may still report a track that it could not open.
        self.ready = time.monotonic() + SELECTION_CACHE
        if not 10 <= len(self.cues) <= 5000:
            self.end("unsupported", "cues", cues=len(self.cues))
        elif lost is None:
            self.bound()

    def bound(self):
        kind = os.path.splitext(self.file[0])[1]
        log(
            f"attached cues {len(self.cues)} subtitle {self.track[0]} "
            f"audio {self.track[1]} {kind[1:].lower()} {language(self.file[0]) or '?'}"
        )

    def end(self, reason, stage="subtitle", **details):
        """Stop for good. A viewer's choice and a failure are different reasons."""
        if self.disabled == reason:
            return
        self.disabled = reason
        self.drop_pending()
        if self.step:
            log("recovery ended " + reason)
        log("session ended " + reason)
        self.report(status.Failure(reason, stage, **details), final=True)

    def report(self, failure, **promise):
        """Declare a failure, which also ends the holds. See failed_sample() for samples.

        promise: what the message says about later attempts, see status.Film.report().
        """
        if self.disabled == "viewer-choice" != failure.reason:
            # The viewer has acted while a sample ran. What it found is no news.
            return
        self.film.report(failure, **promise)
        self.access.failed(failure.reason, self.file)

    def aligned(self):
        """A result is in force, and its track is open."""
        return bool(self.points or self.guided) and self.lost is None

    def proven(self):
        """The result in force is more than one match under an open ratio."""
        return bool(self.guided or (self.points and not self.ratio_open))

    def failed_sample(self, failure, *, held, unconfirmed=False):
        """One sample gave nothing. status.Attempts knows when that is a failure."""
        if self.attempts.declares(
            failure.reason,
            held=held,
            waiting=self.waits(),
            aligned=bool(self.points or self.guided),
            proven=self.proven(),
            unconfirmed=unconfirmed,
        ):
            self.report(failure, doubtful=unconfirmed)

    def waits(self):
        """A measurement waits for its second sample, and that sample can still come.

        Only this function decides it. Messages wait as long as it is true, so it
        must end by itself, whatever keeps the sample from starting: a stuck worker,
        a missing download, or something that nobody has thought of.
        """
        if self.pending:
            now = time.monotonic()
            if (
                self.access.refused
                or self.film.crashing
                or (self.starved and now - self.starved >= CACHE_TIME)
                or now - self.ready >= STUCK_TIME
            ):
                self.drop_pending()
        return self.pending is not None

    def not_late(self):
        """A pause or a running job is no reason to give up the next sample."""
        self.ready = max(self.ready, time.monotonic())

    def drop_pending(self):
        if self.pending:
            self.pending = None
            log("confirm dropped")

    def discard_unconfirmed(self):
        """Also forget the measurements that a later sample could still confirm.

        The times in force stay, and so does a confirmed correction that is planned.
        """
        self.drop_pending()
        self.unproven = []
        self.evidence = []

    def unchanged(self):
        """The original subtitles are in force."""
        self.anchors = [(0, 0)]
        self.unproven = []
        self.active_content = self.raw
        self.use_ratio(1.0)

    def use_ratio(self, ratio):
        self.ratio = ratio
        self.cues = align.scale(self.original_cues, ratio)
        self.speakable = None  # not known yet, see without_dialogue()

    def reset(self, urgent):
        self.guided = False
        self.guide_found = False
        self.checked = self.audio_only
        self.index_tries = 0
        self.index_due = None if self.audio_only and self.access.index else 0
        self.unmeasured = False
        self.points = {}
        self.ratio_open = True
        self.evidence = []
        self.unproven = []  # measurements that change nothing until another one agrees
        self.faster = None  # see track_to_read(). None: Kodi has not been asked yet
        self.faster_proven = False
        self.attempted = set()
        self.wanted = None
        self.tries = 0
        self.strong = False
        self.attempts = status.Attempts()
        self.drop_pending()
        # A copy timed for the old soundtrack is no longer wanted.
        self.late = dict.fromkeys(self.late, (None, None))
        self.arrived = dict.fromkeys(self.arrived, (None, None))
        self.move(urgent)

    def move(self, urgent):
        self.origin = read_player("getTime")
        self.seek_id = player.seek_id
        # No session may have been active at the time of the seek.
        self.access.sought(self.seek_id, time.monotonic())
        self.observed = (self.origin, time.monotonic())
        self.urgent = urgent
        self.target = self.origin
        self.cloud_from = 0  # film time of the next place for the cloud, see advance()
        self.tests = []  # speed tests since then, see sampling.hold_window()
        self.ready = time.monotonic() + 0.6
        self.unread = 0  # failed readings in a row
        self.slow = False  # the last one ran out of time
        self.took = 0  # seconds of the last background sample
        self.starved = None

    def moved(self):
        # Some players report a jump in GetTime before the seek callback.
        pos, ts = self.observed
        now = time.monotonic()
        current = read_player("getTime")
        self.observed = (current, now)
        if self.seek_id == player.seek_id and not -8 <= current - pos <= now - ts + 8:
            player.seek_id += 1
        if self.seek_id == player.seek_id:
            return False
        self.access.sought(player.seek_id, now)
        return True

    def same_video(self):
        return (
            player.isPlayingVideo()
            and read_player("getPlayingFile") == self.url
            and player.generation == self.generation
        )

    def left(self, data, allowed=()):
        """The viewer turned subtitles off, chose another track or set a delay.

        An empty selection is no choice: Kodi reports it when a track does not open.
        Nor is the track that our own request leaves. answered() limits that time.
        """
        if "subtitleenabled" not in data:
            return False
        sub = selection(data)[0]
        ours = (
            sub in (-1, self.track[0], *allowed, *self.arrived)
            or self.copy_of(data.get("currentsubtitle")) in self.late
            or (self.request and sub in {self.request.index, *self.request.before})
        )
        if data["subtitleenabled"] and ours and not delayed() and not self.replaced():
            return False
        self.choose(data, sub)
        return True

    def replaced(self):
        """The viewer chose a file of another provider, and it has taken our track.

        Kodi writes the files of all providers to TempSubtitle.<language> and lists
        that name once. A new file of our own provider ends the session before.
        """
        if not self.copy or self.track[0] != self.original:
            return False
        try:
            info = os.stat(self.copy)
            state = info.st_mtime_ns, info.st_size
            if state == self.copy_state:
                return False
            with open(self.copy, "rb") as f:
                if f.read(MAX_SIZE + 1) != self.raw:
                    return True
        except OSError:
            return False
        self.copy_state = state
        return False

    def choose(self, data, sub):
        """Remember what the viewer wants, and which tracks existed at that time."""
        # An empty selection names no track, and Kodi cannot select it.
        self.choice = bool(data["subtitleenabled"]), sub if sub >= 0 else self.track[0]
        self.listed = len(data.get("subtitles") or self.tracks)
        self.chosen = time.monotonic()

    def select(self, index, *before):
        """Ask Kodi for a track. It reads as selected at once, but may switch later."""
        passing = set(before)
        if self.request and not self.overdue():
            # Kodi carries out requests in order, so it can still show these.
            passing |= {self.request.index, *self.request.before}
        # Without "enable", which would undo a viewer's "off" that did not read yet.
        if not call("SetSubtitle", subtitle=index):
            return False
        self.request = Request(index, frozenset(passing), time.monotonic())
        return True

    def reopens(self):
        """An empty selection can come from our own request, or mend() works on it.

        Kodi cannot open the original track again when its file was deleted. A copy can
        replace it.
        """
        return self.request is not None or self.lost is not None

    def overdue(self):
        return time.monotonic() >= self.request.since + REQUEST_TIME

    def answered(self, state):
        """Follow our last request. False: wait, because Kodi has not carried it out.

        A viewer who went back to the track before looks the same. So ask only
        once more, then stop.
        """
        if not self.request:
            return True
        index, before, since = self.request
        sub, audio = selection(state)
        if sub in (index, -1) or sub not in before:
            if sub in (index, -1) and not settled(state, since):
                return False
            if sub == index and index not in before:
                self.request = None
                self.ignored = 0
            elif self.overdue():
                # Until now Kodi could still pass through one of our copies.
                self.request = None
            return True
        if self.lost is not None and sub == self.track[0]:
            # The lost track opened before its copy. The copy can still arrive.
            self.request = None
            return True
        if not self.overdue() or not alone(self):
            return False
        self.ignored += 1
        log("switch failed not carried out")
        if self.ignored > 1:
            self.end("not-loaded", "switch")
        elif index != self.track[0] and audio != self.track[1]:
            # The copy was timed for the old soundtrack.
            self.request = None
            self.arrived = {}
            return True
        else:
            self.select(index, sub)
        return False

    def valid(self, data, allowed=None):
        """Recheck every predicate at the point of use, including after RPC waits."""
        try:
            return self.still_valid(data, allowed)
        except PlayerClosed:
            # The job in progress ends like after any other change.
            return False

    def still_valid(self, data, allowed):
        if not data or not self.same_video() or not followed(self.url, self.file):
            return False
        if self.left(data, allowed or ()):
            self.end("viewer-choice")
            return False
        sub, audio = selection(data)
        if sub not in (allowed if allowed is not None else (self.track[0],)):
            return False
        if self.holding and (player.resumes != self.resumes or data.get("speed") == 1):
            self.held("skipped")
            return False
        return (
            not self.disabled
            and not monitor.abortRequested()
            and data.get("speed") == (0 if self.holding else 1)
            and audio == self.track[1]
            and not self.moved()
            and self.generation == player.generation
            and alone(self)
        )

    def held(self, outcome=None):
        """The pause is over, or belongs to the viewer now."""
        self.holding = False
        self.unresumed = None
        self.not_late()
        seconds = time.monotonic() - self.started
        log(f"hold ended {outcome or self.outcome} {seconds:.1f} s")

    def release(self):
        """End the hold. When Kodi does not resume, the next tick tries again."""
        if not self.holding:
            return
        self.resume()
        if not self.holding:
            return
        now = time.monotonic()
        self.unresumed = self.unresumed or now
        if now - self.unresumed >= RESUME_TIME:
            self.film.interrupt("not-resumed", now, aligned=self.aligned())
            self.access.failed("not-resumed", self.file)

    def owns_pause(self):
        """Nobody has pressed Play, and it is still our video, also if Kodi closes it."""
        try:
            same = self.same_video()
        except PlayerClosed:
            # Without another start or stop it is the same one. It must not stay paused.
            same = player.generation == self.generation
        return same and player.resumes == self.resumes

    def resume(self):
        # A Play followed by a user pause transfers ownership, even at speed 0.
        try:
            if not self.owns_pause():
                self.held("skipped")
                return
            state = call("GetProperties", properties=["speed"]) or {}
            if state.get("speed") is None:
                return
            if state["speed"] != 0 or not self.owns_pause():
                self.held("skipped")
                return
            if (call("PlayPause", play=True) or {}).get("speed") == 1:
                self.held()
        except Exception:  # noqa: BLE001 - retry on the next monitor tick
            log("resume check failed")

    def close_panel(self):
        if self.panel:
            with contextlib.suppress(Exception):
                self.panel.close()
            self.panel = None

    def progress(self):
        elapsed = int(time.monotonic() - self.started)
        if (self.stage, elapsed) == self.displayed:
            return
        self.displayed = self.stage, elapsed
        stage = status.text("stage_" + self.stage)
        if self.panel:
            try:
                self.panel.update(stage, elapsed)
            except (AttributeError, RuntimeError, TypeError, SystemError):
                self.close_panel()
        if not self.panel and elapsed % 4 == 0:
            with contextlib.suppress(Exception):
                hud.notice(stage, elapsed)

    @contextlib.contextmanager
    def hold(self, note=""):
        """Pause playback for the block. False: Kodi did not pause.

        The pause can end earlier: by Play, by release() or when its time is over.
        At the end of the block, a hold without any measurement ends the holds.
        """
        self.started = time.monotonic()
        self.displayed = None
        self.outcome = "cancelled"
        self.stage = "reading"
        try:
            if not self.valid(properties()):
                yield False
                return
            self.resumes = player.resumes
            self.holding = True
            log("hold start" + note)
            reply = call("PlayPause", play=False) or {}
            if reply.get("speed") != 0:
                yield False
                return
            with contextlib.suppress(Exception):
                self.panel = hud.Panel()
            self.progress()
            yield True
        finally:
            self.release()
            self.close_panel()
            if self.outcome == "late":
                # The sample ended without a measurement, for whatever reason.
                self.access.ban(self.file, "late")
            elif self.outcome in status.REASONS:
                self.access.failed(self.outcome, self.file)

    def hold_left(self):
        return self.started + sampling.HOLD_TIME - time.monotonic()

    def hold_over(self, sample):
        """Resume playback in time. True: also give up the sample."""
        if sample.seconds is None:
            now = time.monotonic()
            projected = sampling.too_late(sample.progress, now, sample.read_until)
            # The reader ends itself, and then takes up to 1 s to close.
            if projected or now >= sample.read_until + 1.5:
                stage = "read projection" if projected else "read stuck"
                progress = sample.progress
                device = progress and progress.device_too_slow(now)
                reason = "device-slow" if device else "too-heavy"
                self.failure = status.Failure(reason, stage, mib=sample.mib)
                return True
        elif self.hold_left() <= sampling.SWITCH_ROOM:
            # The sound is there, so the analysis goes on during playback.
            if self.outcome == "cancelled":
                self.outcome = "late"
                # Another ratio may still match. See hold() if none does.
                if not sample.probing:
                    self.access.ban(self.file, "late")
            self.release()
        return False

    def read_endpoint(self):
        try:
            self.override = lan.overrides(xbmcaddon.Addon().getSettings())
        except Exception:  # noqa: BLE001 - malformed or unreadable settings block uploads
            self.override = None
        if self.override != ("", None) or lan.configured(temp):
            self.paired = True

    def cloud_allowed(self):
        """Only the Kodi monitor reads consent. Pairing stays latched for this session.

        With a pairing or a server field, consent covers only a sample that the
        home server failed to analyze.
        """
        self.read_endpoint()
        if self.guide_found:
            return False
        key = "cloud_fallback" if self.paired else "allow_cloud"
        try:
            return xbmcaddon.Addon().getSettings().getBool(key) is True
        except Exception:  # noqa: BLE001 - any settings failure means private playback
            return False

    def work(self, job, seconds, floor, *, cloud=False, sample=None):
        """Keep Kodi callbacks, progress and pause ownership on the monitor thread.

        cloud: the sample goes to the cloud first, so lost consent or a new pairing
        cancels it. A paired sample asks for consent only after a server failure.
        sample: None for a job that only reads a little of the film.
        None without self.failure means that the job ended without a usable result.
        """
        global worker
        self.failure = status.Failure("cancelled", self.stage)
        if busy() or not self.valid(properties()):
            return None
        deadline = time.monotonic() + seconds
        stop = threading.Event()
        requested = threading.Event()
        approved = threading.Event()
        consent = False
        output = []

        def running(*, authorize=False):
            # One worker. Each cloud checkpoint waits for a new monitor read,
            # including the one immediately before POST and each GET.
            if authorize:
                if stop.is_set():
                    return False
                approved.clear()
                requested.set()
                if not approved.wait(max(0, deadline - time.monotonic())):
                    return False
                if cloud and lan.configured(temp):
                    self.paired = True
                    return False
                if not consent:
                    return False
            return not stop.is_set() and time.monotonic() < deadline

        def execute():
            try:
                output.append(job(running))
            except Exception as exc:  # noqa: BLE001 - the monitor logs it without its message
                output.append(exc)

        self.lowest = cache()
        worker = threading.Thread(target=execute, daemon=True)
        worker.start()
        try:
            while running():
                if not self.valid(properties()):
                    return None
                level = cache()
                self.lowest = min(self.lowest, level)
                reading = sample is None or sample.seconds is None
                if self.holding:
                    self.progress()
                    if self.hold_over(sample):
                        return None
                elif reading and (
                    level < floor or xbmc.getCondVisibility("Player.Caching")
                ):
                    self.failure = status.Failure("cancelled", "cache")
                    return None
                checking = requested.is_set()
                if cloud or checking:
                    consent = self.cloud_allowed()
                    if cloud and (self.paired or not consent):
                        consent = False
                        return None
                    if checking:
                        requested.clear()
                        approved.set()
                if not busy():
                    if not output:
                        return None
                    if isinstance(output[0], status.Failure):
                        self.failure = output[0]
                        return None
                    if isinstance(output[0], Exception):
                        log(status.error(output[0]))
                        self.failure = status.Failure("internal", self.stage)
                        return None
                    self.failure = None
                    return output[0]
                if monitor.waitForAbort(0.2):
                    return None
            reading = sample is None or sample.seconds is None
            self.failure = status.Failure(
                "too-heavy" if reading else "analysis-slow",
                self.stage + " deadline",
                deadline=seconds,
            )
        finally:
            stop.set()
            approved.set()

    def correct(self):
        """Try the wanted switch once. tick() repeats a failed one."""
        if self.holding and self.hold_left() < SWITCH_TIME + 1:
            self.release()
            if self.holding:
                return False
        self.tries += 1
        self.trouble = "unknown"
        log(f"switch attempt {self.tries}")
        if self.install(self.wanted):
            self.wanted = None
            self.tries = 0
            return True
        if self.disabled:
            return False
        self.ready = time.monotonic() + SWITCH_PAUSE
        log("switch failed " + self.trouble)
        if self.trouble == "interrupted":
            self.tries -= 1
        elif self.tries >= SWITCH_TRIES:
            # Go on with other measurements. A second correction that Kodi
            # refuses as well proves that it does not take our copies.
            self.wanted = None
            self.tries = 0
            self.unswitched += 1
            self.report(status.Failure("not-switched", "switch"))
            if self.unswitched > 1:
                self.end("not-loaded", "switch")
        return False

    def in_force(self):
        return Times(self.ratio, self.anchors, self.points, self.guided)

    def install(self, times, *, repair=False):
        """Add and select a retimed copy. One attempt, at most SWITCH_TIME long.

        repair: the track in force does not open, so its copy replaces it.
        After False, self.trouble is the cause. "interrupted" is not Kodi's fault.
        """
        previous = -1 if repair else self.track[0]
        if not repair and times.moves_like(self.in_force()):
            return True
        started = time.monotonic()
        self.trouble = "interrupted"
        if not self.valid(properties(), (previous,)):
            return False
        self.stage = "loading"
        if self.holding:
            self.progress()
        # A repair copy has the times in force. A planned correction stays planned.
        content = align.shift(self.raw, times.anchors, times.ratio)
        # Kodi reads _ as the separator inside a language tag, and - as its end.
        tag = language(self.file[0]).replace("-", "_")
        token = "audio_sync_" + uuid.uuid4().hex[:12]
        name = token + ("." + tag if tag else "") + os.path.splitext(self.file[0])[1]
        path = os.path.join(temp, name)
        # Kodi does not see new files of Python's open() in a folder it has listed.
        with xbmcvfs.File(path, "w") as out:
            written = out.write(content)
        with xbmcvfs.File(path) as check:
            written = written and check.readBytes(len(content) + 1) == content
        if not written:
            self.trouble = "copy unreadable"
            return False
        before = properties(True)
        subs = before.get("subtitles", [])
        if not self.valid(before, (previous,)):
            return False
        if not self.in_place(subs):
            self.trouble = "list changed"
            return False
        target = len(subs)
        since = None
        asked = False
        if not call("AddSubtitle", subtitle=path):
            self.trouble = "refused"
            return False
        # An older late copy can take the expected index. Know this one by name.
        self.late[token] = times, content
        try:
            # AddSubtitle itself can switch asynchronously. Wait for a stable
            # selection. Never reassert a switch after the user moves away.
            polls = 0
            while time.monotonic() < started + SWITCH_TIME:
                if monitor.waitForAbort(0.12):
                    return False
                polls += 1
                state = properties(True)
                tracks = state.get("subtitles", [])
                sub, audio = selection(state)
                if not self.valid(state, (self.track[0], target, -1)):
                    return False
                if tracks == subs:
                    continue
                if tracks[:-1] != subs or not self.own(tracks[-1], target, token):
                    self.trouble = "ambiguous track"
                    return False
                if sub == target:
                    since = time.monotonic() if since is None else since
                    if settled(state, since):
                        # Kodi works in order, so earlier requests are done too.
                        self.request = None
                        del self.late[token]
                        self.adopt(target, audio, tracks, times, content)
                        return True
                elif since is not None and sub < 0:
                    self.trouble = "not opened"
                    return False
                elif since is not None and not asked:
                    # Kodi had selected our copy, so only the viewer can have gone back.
                    self.choose(state, sub)
                    self.end("viewer-choice")
                    return False
                elif repair and sub == self.track[0]:
                    return False
                elif since is None and polls > 2:
                    fresh = properties(True)
                    if (
                        not self.valid(fresh, (sub,))
                        or fresh.get("subtitles") != tracks
                    ):
                        return False
                    if not self.select(target, sub):
                        self.trouble = "refused"
                        return False
                    asked = True
                    since = time.monotonic()
            self.trouble = "timeout"
            return False
        finally:
            if self.track[0] != target:
                self.recover(target, token, repair)

    def adopt(self, index, audio, tracks, times, content):
        """Take a verified copy as the track in force."""
        if content == self.raw and self.track[0] == self.original:
            self.original = index
            self.original_track = tracks[index]
        self.tracks = tracks
        self.track = index, audio
        # An unchanged copy that only repairs a track is no correction.
        moved = None
        if content != self.active_content:
            try:
                at = read_player("getTime")
            except PlayerClosed:
                at = self.observed[0]  # finish, or the track and its times would differ
            moved = sampling.movement(at * 1000, self.in_force(), times)
        if not times.moves_like(self.in_force()):
            # A repair copy does not prove that Kodi takes a corrected one.
            self.tries = self.unswitched = 0
        if times.ratio != self.ratio:
            # What was measured under the old ratio says nothing about this one.
            self.drop_pending()
            self.use_ratio(times.ratio)
            self.attempted = {sampling.start_of(center) for center in times.points}
        _, self.anchors, self.points, self.guided = times
        self.ratio_open = self.ratio_open and self.ratio == 1 and not self.guided
        if self.wanted and self.wanted.moves_like(times):
            self.wanted = None
        self.ignored = 0
        # Kodi selects in order, so only a copy listed later can still follow.
        self.arrived = {i: copy for i, copy in self.arrived.items() if i > index}
        if self.request and self.request.index not in self.arrived:
            if self.request.index == index:
                self.request = None
            elif not self.overdue():
                # An older request can still take this copy away. Ask after it.
                self.select(index, index)
        if moved is not None:
            self.film.succeeded(moved)
        self.active_content = content
        if self.guided:
            self.urgent = False
        log(
            f"verified track {index} audio {audio} "
            f"segments {len(self.anchors)} ratio {self.ratio:.6g} "
            f"final ms {self.anchors[-1][1]}"
        )

    def in_place(self, tracks):
        index = self.track[0]
        return index < len(tracks) and tracks[index] == self.tracks[index]

    def copy_of(self, sub):
        """Return the token in the name of one of our copies."""
        name = words(title(sub or {})[0])
        return name[0] if name and name[0].startswith("audio_sync_") else None

    def own(self, sub, target, token):
        # No language here: Kodi may list another code for the same one.
        return sub.get("index") == target and self.copy_of(sub) == token

    def recover(self, target, token, repair):
        """Leave our copy after a failed switch, or remember that Kodi may yet select it."""
        state = properties(True)
        tracks = state.get("subtitles", [])
        if target >= len(tracks) or not self.own(tracks[target], target, token):
            return
        try:
            playing = self.same_video()
        except PlayerClosed:
            playing = False
        copy = self.late.pop(token)
        self.tracks = tracks[: target + 1]
        if (
            not repair
            and not self.disabled
            and playing
            and followed(self.url, self.file)
            and state.get("subtitleenabled")
            and len(tracks) == target + 1
            and selection(state)[0] in (-1, target)
            and self.select(self.track[0], selection(state)[0], target)
        ):
            log("requested previous subtitle")
        else:
            self.arrived[target] = copy
            self.arrival = self.settling = time.monotonic()

    def arrive(self, state):
        """Notice a late copy when Kodi lists it. Kodi then selects it by itself."""
        tracks = state.get("subtitles", [])
        for index in range(len(self.tracks), len(tracks)):
            token = self.copy_of(tracks[index])
            if token in self.late:
                self.arrived[index] = self.late.pop(token)
                self.arrival = self.settling = time.monotonic()

    def settle_arrival(self, state):
        """Adopt a late copy that Kodi selected, or leave it alone. False: wait."""
        sub, audio = selection(state)
        if sub != self.arriving:
            self.arriving = sub
            if sub in self.arrived and settled(state, self.settling):
                # It came after the first check. The cache can hide a failed one.
                self.settling = time.monotonic()
        if not settled(state, self.settling) or audio < 0:
            return False
        if sub not in self.arrived:
            if time.monotonic() >= self.arrival + REQUEST_TIME:
                self.arrived = {}
            return True
        times, content = self.arrived.pop(sub)
        if times and audio == self.track[1]:
            log("late copy adopted")
            self.adopt(sub, audio, state["subtitles"], times, content)
            if self.lost is not None:
                self.found("copy")
        else:
            log("late copy left")
            if not self.select(self.track[0], sub):
                self.arrived[sub] = None, None
        return False

    def give_back(self, state):
        """After the end, undo a late selection that Kodi made against the viewer."""
        if "subtitleenabled" not in state:
            return
        self.arrive(state)
        sub, enabled = selection(state)[0], bool(state["subtitleenabled"])
        wanted, chosen = self.choice
        if (
            sub == chosen != self.track[0]
            and settled(state, self.chosen)
            and not (self.request and sub in self.request.before)
        ):
            # Kodi carried out the viewer's selection, so all earlier ones are done.
            self.request = None
            self.chosen = 0
        if self.request:
            if self.overdue():
                self.request = None
            elif sub in self.request.before and sub != self.request.index:
                # Kodi still works on our last request. That is no new choice.
                sub = chosen
        ours = sub in self.arrived and sub != chosen
        steady = settled(state, self.settling)
        if ours and enabled and wanted:
            if steady:
                log("late copy left")
                self.arrived = {}
                self.select(chosen, sub)
            return
        if ours and enabled and sub >= self.listed:
            # Kodi listed and showed it after the viewer turned subtitles off.
            log("late copy hidden")
            self.arrived = {}
            # The viewer finds the own track again after turning subtitles on.
            self.select(chosen, sub)
            call("SetSubtitle", subtitle="off")
            return
        # Kodi can be late with the viewer's selection as well, and show our track.
        late = time.monotonic() < self.chosen + REQUEST_TIME and (
            sub == self.track[0] or self.copy_of(state.get("currentsubtitle"))
        )
        # An empty selection is no choice, and neither is a hidden copy.
        if sub < 0 or late or (ours and not enabled):
            sub = chosen
        if self.arrived and enabled and not wanted and sub == chosen and not steady:
            # The index of a copy that Kodi shows can read late.
            return
        if steady and not self.request:
            self.arrived = {}
        if (enabled, sub) != self.choice:
            self.choose(state, sub)

    def give_back_without_file(self, state):
        """Like give_back(), after the download was deleted. The session stays ended."""
        if not self.same_video():
            return
        lost = self.lost is not None or self.track[0] == self.original
        if (
            lost
            and self.choice == (True, self.track[0])
            and state.get("subtitleenabled")
            and self.copy_of(state.get("currentsubtitle"))
        ):
            # The viewer chose no other track, and Kodi cannot open the one before
            # this copy again. Going back would leave no subtitles on the screen.
            return
        self.give_back(state)

    def mend(self, state):
        """Repair a track that Kodi lists but did not open. No viewer's choice is known.

        A pause, a seek or an unknown soundtrack only delays the next step.
        """
        if self.lost is None:
            self.drop_pending()
            self.lost, self.step = time.monotonic(), 0
            return
        audio = selection(state)[1]
        if state["speed"] != 1 or audio < 0 or not settled(state, self.lost):
            return
        if self.moved():
            self.move(self.urgent)
        if audio != self.track[1]:
            # Corrections belong to a soundtrack. The old copy can still open late.
            if self.track[0] != self.original:
                self.arrived[self.track[0]] = None, None
                self.arrival = time.monotonic()
            self.track = self.original, audio
            self.unchanged()
            self.reset(self.urgent)
        if self.step == 0:
            # Kodi does not see a file that the provider wrote into a folder
            # listed before. A new listing lets it open the original track.
            empty = empty_in_kodi(self.file[0])
            xbmcvfs.listdir("special://temp/")
            fresh = properties(True)
            if not self.valid(fresh, (-1,)):
                return
            if self.in_place(fresh.get("subtitles", [])):
                log(
                    f"recovery relist subtitle {self.track[0]} "
                    f"kodi read {'nothing' if empty else 'data'}"
                )
                self.select(self.track[0], -1)
            self.step = 1
            self.lost = time.monotonic()
        elif self.step <= COPY_TRIES:
            log(f"recovery copy attempt {self.step}")
            if self.install(self.in_force(), repair=True):
                self.found("copy")
            elif not self.disabled:
                log("switch failed " + self.trouble)
                if self.trouble != "interrupted":
                    self.step += 1
                self.lost = time.monotonic()
        else:
            self.end("not-loaded", "load")

    def found(self, track):
        """The track in force is open. Measure from here."""
        log("recovery ended " + track)
        self.lost = None
        self.step = 0
        self.bound()
        self.move(self.urgent)

    def rates(self):
        """What Kodi and the file header say. The test mode uses no index data.

        Pass them on uncombined: a contradiction must stay visible to agreed_rate().
        """
        header = None if self.audio_only else self.access.rate
        return xbmc.getInfoLabel("Player.Process(videofps)"), header

    def film_rate(self):
        """Frame rate of the film, None: unknown or contradictory."""
        return align.agreed_rate(*self.rates())

    def prepare(self):
        """Time the subtitles from the index, or plan another attempt."""
        self.index_tries += 1
        self.stage = "index"
        search = guide.IndexSearch(self.access.index)
        cues = None if self.audio_only else self.original_cues
        rates = self.rates()
        times = INDEX_TIMES[self.index_tries > 1]
        self.work(
            lambda running: search.run(self.url, cues, rates, running, *times),
            sum(times) + INDEX_ROOM,
            0,
        )
        failure = self.failure
        self.access.index = index = search.index
        found = index.rate if index else failure.details.get("rate")
        self.access.rate = found or self.access.rate
        if not self.valid(properties()):
            # The viewer or the player ended it. That is no failed attempt.
            self.index_tries -= 1
            return
        self.checked = True
        cause = index.cause if index else failure.stage
        if index and index.refs and cues:
            match = search.match
            log(
                f"ratio search {search.search_seconds:.1f} s "
                + (
                    "out of time"
                    if not search.finished
                    else f"ratio {match.ratio:.6g}"
                    if match
                    else "no match"
                )
            )
            if match:
                self.index_due = None
                log(
                    f"index segments {len(match.spans)} ratio {match.ratio:.6g} "
                    f"{search.seconds:.1f} s"
                )
                self.follow_index(match)
                return
            cause = "no match" if search.finished else "search time"
        again = not index or (index.refs and cues and not search.finished)
        if cause:
            log(f"index failed {cause} attempt {self.index_tries}")
        self.index_due = None
        if again and self.index_tries <= len(INDEX_PAUSES):
            self.index_due = time.monotonic() + INDEX_PAUSES[self.index_tries - 1]

    def follow_index(self, match):
        """The index is better evidence than earlier samples."""
        self.attempts.succeeded()
        self.film.file_fits()
        # A Kodi track installation failure is not a reason to upload audio.
        self.guide_found = True
        self.unmeasured = True
        self.drop_pending()
        if match.ratio == 1:
            self.ratio_open = False
        times = Times(match.ratio, match.anchors, {}, True)
        if times.ratio == self.ratio and sampling.similar(times.anchors, self.anchors):
            # The samples have led to the same times. Do not switch again.
            times = times._replace(anchors=self.anchors)
        self.plan(times)

    def compare_with_index(self):
        """Log how far the subtitles in force are from the times in the index."""
        self.unmeasured = False
        cues = align.timings(self.active_content)
        error = guide.smallest_error(cues, self.access.index.refs)
        shown = " ".join("?" if ms is None else str(ms) for ms in error)
        log("index error ms " + shown)

    def plan(self, times):
        # The measurements so far belong to the times before.
        self.unproven = []
        if times.moves_like(self.in_force()):
            self.points, self.guided = times.points, times.guided
            if self.guided:
                self.urgent = self.ratio_open = False
            self.film.succeeded()
        else:
            self.wanted = times
            self.correct()

    def conclude(self, sample, found, kind):
        """Judge one result. found: a RatioSample, or None without a match.

        A large change and another ratio wait for a second sample that agrees.
        """
        if kind == "paired" and not sample.local:
            # Without a message there is no reason to end the holds either.
            self.access.lift(self.file, self.film.server_answered())
        if found is None:
            log("no reliable match " + kind)
            self.unmatched(sample, kind)
            self.place_missed(sample, kind)
            return
        self.attempts.finished()
        waiting, self.pending = self.pending, None
        self.outcome = "matched"
        self.faster_proven = self.faster_proven or self.read_faster(sample)
        scaled = found.ratio == self.ratio
        force = sampling.time_in_force(self.anchors, sample.center) if scaled else "?"
        log(
            f"matched ms {found.offset} in force {force} {kind}"
            + (f" ratio {found.ratio:.6g}" if found.ratio != 1 else "")
        )
        if self.ratio_open and self.judge_ratio(found, kind):
            return
        if scaled:
            self.judge_offset(sample, found, force, kind, waiting)
        else:
            self.judge_single(sample, found, kind, waiting)

    def judge_ratio(self, found, kind):
        """Look at all samples since the start. True: they prove another ratio."""
        self.evidence.append(found)
        verdict = align.decide_ratio(
            self.evidence,
            self.film_rate(),
            self.original_cues,
            read_player("getTotalTime") * 1000,
        )
        self.ratio_open = verdict.ratio != 1 and not verdict.refused
        if verdict.refused:
            log("ratio search refused")
        if verdict.ratio is not None:
            self.film.file_fits()
        if verdict.ratio in (None, self.ratio):
            return False
        log("confirm agreed")
        self.attempts.succeeded()
        self.strong = self.strong or kind != "energy"
        self.unmeasured = True
        cues = align.scale(self.original_cues, verdict.ratio)
        anchors = align.timeline(cues, verdict.points)
        self.plan(Times(verdict.ratio, anchors, verdict.points, False))
        return True

    def judge_offset(self, sample, found, force, kind, waiting):
        """A match under the ratio in force."""
        delta, center = found.offset, sample.center
        alike = waiting and waiting.ratio == found.ratio
        new = sampling.Waiting(center, delta, kind, sample.start, found.ratio)
        # The first one of the two can be older than the last sample.
        support = sampling.supporting(self.unproven, new)
        if waiting or support:
            log("confirm agreed" if support else "confirm dropped")
        if not support and sampling.needs_second(
            delta - force, kind, guided=self.guided, strong=self.strong
        ):
            # Two that disagree are no evidence. A third one near them could go on
            # like this, so the usual samples continue. All of them stay in mind.
            self.unproven.append(new)
            if not alike:
                self.wait(sample, found, kind)
            elif not sample.held:
                # Matches that never agree are no reliable match either.
                failure = status.Failure("no-match", "confirming")
                self.failed_sample(failure, held=False)
            return
        self.strong = self.strong or kind != "energy"
        self.unmeasured = True
        self.apply(delta, center, support)

    def judge_single(self, sample, found, kind, waiting):
        """A match under another ratio, which no other sample confirms yet."""
        if waiting:
            log("confirm dropped")
        misses = int(bool(waiting) and waiting.ratio != self.ratio)
        if not self.ratio_open or (misses and waiting.misses):
            self.unconfirmed(sample.held)
            return
        # An edit between both places also makes two right results differ.
        self.wait(sample, found, kind, misses)

    def wait(self, sample, found, kind, misses=0):
        """Change nothing until a second sample agrees. It starts at once."""
        self.pending = sampling.Waiting(
            sample.center, found.offset, kind, sample.start, found.ratio, misses
        )
        self.outcome = "waiting"
        self.ready = time.monotonic()
        log("confirm waiting")

    def waits_for_ratio(self):
        return self.pending is not None and self.pending.ratio != self.ratio

    def unconfirmed(self, held):
        """No second sample confirms another ratio. Later ones may still do."""
        self.drop_pending()
        failure = status.Failure("no-match", "ratio")
        self.failed_sample(failure, held=held, unconfirmed=True)

    def unmatched(self, sample, kind):
        """The place of this sample proves nothing, so the next one is elsewhere."""
        if self.outcome in ("cancelled", "late"):
            self.outcome = "no-match"
        if self.read_faster(sample) and not self.faster_proven:
            # Perhaps it is not the same speech after all.
            self.faster = -1
        self.failed_sample(status.Failure("no-match", "comparing"), held=sample.held)
        if self.pending:
            ratio = self.waits_for_ratio()
            self.missed(kind)
            if ratio and not self.pending:
                self.unconfirmed(sample.held)

    def place_missed(self, sample, kind):
        """Tell the film that nothing matched here. The sound was there and complete."""
        length, step = self.length(), self.step_after(sample, kind)
        ahead = sampling.usual_samples(self.cues, self.target, length, step)
        self.film.place_missed(
            sample.start,
            sample.start + LENGTH,
            usable=sampling.usable_places(
                self.cues,
                self.target,
                length,
                step,
                status.WRONG_FILE_PLACES,
                # The cloud had its longer distance before the device took over.
                before=CLOUD_NEXT if self.cloud_from else step,
            ),
            ahead=any(not sampling.repeated(at, self.attempted) for at in ahead),
        )
        if not self.film.fit().ahead:
            # "No reliable match" comes first, and the hint follows it.
            self.give_up_places()

    def missed(self, kind):
        """The confirming sample gave nothing. One more place is worth a try."""
        if self.pending.misses or kind == "cloud":
            self.drop_pending()
        else:
            self.pending = self.pending._replace(misses=1)

    def apply(self, delta, center, confirmed):
        """Use a result. confirmed: the earlier measurement that agrees with it."""
        self.attempts.succeeded()
        self.film.file_fits()
        # The times in force have just been proved, or new ones follow.
        self.unproven = []
        if self.guided:
            anchors = self.anchors.copy()
            segment = max(
                (i for i, (a, _) in enumerate(anchors) if a <= center), default=0
            )
            a, v = anchors[segment]
            if abs(v - delta) < sampling.SMALL_CHANGE:
                self.film.succeeded()
                return
            anchors[segment] = (a, delta)
            points = self.points
        else:
            points = self.points.copy()
            if confirmed:
                points[confirmed.center] = confirmed.delta
            points[center] = delta
            anchors = align.timeline(self.cues, points)
        if anchors != self.anchors:
            log(
                f"planned segments {len(anchors)} next boundary {anchors[-1][0] // 1000}"
            )
        self.plan(Times(self.ratio, anchors, points, self.guided))

    def refinement(self, now):
        # Bisect both sides of new measurements, including after a backward seek.
        points = sorted(self.points.items())
        for (a, left), (b, right) in zip(points, points[1:]):  # noqa: RUF007 - Kodi supports Python 3.9
            mid = (a + b) / 2000
            start = round(mid - LENGTH / 2)
            if (
                b - a > 85000
                and abs(left - right) >= 450
                and now + max(40, self.took) < mid <= now + LOOKAHEAD
                and not any(abs(start - t) < 20 for t in self.attempted)
            ):
                return start

    def track_to_read(self):
        """Number of another soundtrack that is faster to read, or None."""
        if self.faster is None:
            streams = call("GetProperties", properties=["audiostreams"]) or {}
            tracks = streams.get("audiostreams") or []
            active = self.track[1]
            codes = [t.get("language") for t in tracks if t.get("index") == active]
            code = codes[0] if codes else ""
            name = xbmc.convertLanguage(code, xbmc.ENGLISH_NAME) if code else ""
            found = sampling.same_speech(tracks, active, name)
            self.faster = -1 if found is None else found
        return self.faster if self.faster >= 0 else None

    def read_faster(self, sample):
        """The sample was read from another soundtrack than the active one."""
        used = sample.progress.track if sample.progress else None
        return used is not None and used != self.track[1]

    def read_sound(self, sample, running):
        """Return (rate, PCM). A hold has time for one more try after a lost connection."""
        began = time.monotonic()
        for last in (False, True):
            sample.progress = audio_reader.SampleProgress()
            try:
                sound = audio_reader.sample(
                    self.url,
                    sample.start,
                    LENGTH,
                    running,
                    sample.limits.data,
                    self.track[1],
                    instead=sample.instead,
                    pace=sample.limits.pace,
                    deadline=sample.read_until,
                    progress=sample.progress,
                    program=sample.program,
                )
                break
            except status.Failure as failure:
                expected = time.monotonic() + 1 + (sample.limits.expected or 0)
                if (
                    last
                    or not sample.held
                    or failure.reason != "connection-lost"
                    or expected > sample.read_until
                ):
                    raise
                sample.setbacks.append(failure)
                time.sleep(1)
        if not running():
            raise status.Failure("cancelled", "reading")
        sample.seconds = time.monotonic() - began
        return sound

    def trial_ratios(self):
        """The ratios to try on one sample, in this order."""
        ratios = [self.pending.ratio] if self.pending else []
        ratios.append(self.ratio)
        if self.ratio_open:
            ratios += align.ratio_probes(self.film_rate())
        return list(dict.fromkeys(ratios))

    def measure(self, sample, running):
        """Return a RatioSample, or None without a match, and the kind of analysis."""
        rate, data = self.read_sound(sample, running)
        kinds = []
        for ratio, cut in sample.cuts.items():
            sample.probing = bool(kinds)
            delta, kind = self.analyze(sample, ratio, rate, data, cut, running)
            kinds.append(kind)
            if delta is not None:
                start = sample.start * 1000
                end = start + LENGTH * 1000
                return align.RatioSample(start, end, ratio, delta), kind
        return None, kinds[0]

    def analyze(self, sample, ratio, rate, data, cut, running):
        """Compare the sound with cut, the cues under one ratio.

        One cloud job at most, and only for the ratio in force. When the server fails
        at another ratio, the device analyzes the rest. See also sample_consent().
        """
        self.stage = "comparing"
        if sample.local:
            if not running():
                raise status.Failure("cancelled", self.stage)
            return align.local_fit(rate, data, cut), "energy"
        cloud = sample.consent and ratio == self.ratio
        setbacks = sample.setbacks
        if self.paired or lan.configured(temp):
            self.paired = True
            try:
                result = lan.request(temp, rate, data, cut, running, self.override)
                return align.offset(result, LENGTH), "paired"
            except status.Failure as failure:
                # Weaker evidence must not move subtitles timed from the index.
                if failure.reason in ("cancelled", "internal") or self.guided:
                    raise
                setbacks.append(failure)
                sample.local = True
            cloud = cloud and running(authorize=True)
            if cloud and not align.budget.available(align.budget.now(), sample.reserve):
                cloud = False
                if cloud_spent(sample.reserve):
                    setbacks.append(status.Failure("cloud-limit", "quota"))

        if cloud:
            self.stage = "cloud"
            sample.local = True
            try:
                result = align.request(
                    rate, data, cut, lambda: running(authorize=True), sample.reserve
                )
                return align.offset(result, LENGTH), "cloud"
            except align.CloudFailure as failure:
                # Only a finished job is a verdict. The device analyzes the sample.
                if failure.reason == "limit":
                    failure = status.Failure("cloud-limit", "quota")
                setbacks.append(failure)
            # Let the monitor notice a seek or a viewer action first. Lost consent
            # alone does not stop the device analysis.
            running(authorize=True)
            self.stage = "comparing"
        if not running():
            raise status.Failure("cancelled", self.stage)
        return align.local_fit(rate, data, cut), "energy"

    def take(self, sample):
        """Run one sample and act on its result. Every sample ends in one result line."""
        began = time.monotonic()
        log(
            f"sample at {sample.start} cues {len(next(iter(sample.cuts.values())))} "
            f"{'hold' if sample.held else 'background'} audio {self.track[1]}"
        )
        self.stage = "confirming" if self.pending else "reading"
        sample.instead = self.track_to_read()
        sample.program = program_setting()
        result = self.work(
            lambda running: self.measure(sample, running),
            sample.read_until - began + sampling.ANALYSIS_LIMIT,
            cache_floor(),
            cloud=sample.kind == "cloud",
            sample=sample,
        )
        self.not_late()
        if sample.seconds is not None:
            log(
                f"sample read {sample.mib} MiB {sample.seconds:.1f} s "
                f"cache min {self.lowest} {sample.source}"
            )
        for setback in sample.setbacks:
            log(f"fallback after {setback.stage} {setback.reason}")
            # Other cloud failures than the limit have no viewer text. Nor has a
            # connection that worked the second time.
            if setback.reason in status.REASONS and setback.reason != "connection-lost":
                self.report(setback)
        failure = self.failure
        if not (failure and failure.stage == "cache"):
            self.starved = None
        # The film has a gap in its sound here. Reading it again gives no more.
        silent = failure and failure.reason == "no-match"
        if failure:
            log(
                f"sample failed {failure.stage} {failure.reason} "
                f"{failure.details.get('mib', '?')} MiB "
                f"{time.monotonic() - began:.1f} s {sample.source}"
            )
        if failure and not silent:
            if self.outcome == "cancelled":
                self.outcome = failure.reason
            self.failed_sample(failure, held=sample.held)
            slow = failure.reason in status.READ_TOO_SLOW
            if sample.held and self.pending and slow:
                # The rest of the hold was too short for the confirming sample.
                # That says nothing about the film. Go on in the background.
                self.ready = time.monotonic()
                return
            self.postpone(failure, sample)
            return
        if not self.valid(properties()):
            if not silent:
                log(
                    f"sample failed {self.stage} cancelled {sample.mib} MiB "
                    f"{time.monotonic() - began:.1f} s {sample.source}"
                )
            return
        self.unread = 0
        self.slow = False
        if not sample.held:
            self.took = min(time.monotonic() - began, sampling.BACKGROUND_LIMIT)
        self.attempted.add(sample.start)
        self.ready = time.monotonic() + 12
        if silent:
            self.advance(sample, sample.kind)
            self.unmatched(sample, sample.kind)
            return
        found, kind = result
        self.advance(sample, kind)
        self.conclude(sample, found, kind)

    def advance(self, sample, kind):
        """Go on behind this sample. A refinement leaves the next place as it is.

        The cloud keeps its distance, so a long pause does not lead to more jobs.
        """
        if sample.at is not None and "cloud" in (sample.kind, kind):
            self.cloud_from = sample.at + CLOUD_NEXT
        step = self.step_after(sample, kind)
        if sample.at is not None:
            self.target = sample.at + step
        elif self.pending:
            self.target = max(self.target, sample.start + step)

    def step_after(self, sample, kind):
        """In a long pause of the cloud the device goes on at its own, shorter distance."""
        cloud = "cloud" in (sample.kind, kind) and not self.cloud_paused()
        return CLOUD_NEXT if cloud else NEXT

    def postpone(self, failure, sample=None):
        """Choose the time and place of the next try after a reading that failed."""
        lost = failure.reason != "cancelled"
        if lost or failure.stage == "cache":
            self.unread += 1
        if failure.stage == "cache":
            self.starve()
        pauses = sampling.RETRY_PAUSES
        self.ready = (
            time.monotonic() + pauses[min(max(self.unread, 1), len(pauses)) - 1]
        )
        late = failure.reason in status.READ_TOO_SLOW
        if sample or late:
            # A speed test that gave way to playback says nothing about the last sample.
            self.slow = late and not (sample and sample.held)
        if lost and self.unread > 1:
            if sample:
                # Do not insist on one place.
                self.attempted.add(sample.start)
                self.advance(sample, sample.kind)
            if self.pending:
                # Also without a sample, when the source is too slow for any plan.
                self.missed(sample.kind if sample else None)

    def starve(self):
        """The cache is too low to read the film. After a while that is a failure."""
        now = time.monotonic()
        self.starved = self.starved or now
        if now - self.starved >= CACHE_TIME and not self.aligned():
            self.report(status.Failure("too-heavy", "low cache"))

    def give_up_places(self):
        """No place is left to sample. Later ones cannot bring the missing result."""
        if not self.waits() and self.attempts.exhausted(proven=self.proven()):
            self.report(status.Failure("no-match", "end of the film"))

    def without_dialogue(self):
        """The subtitles have too few cues for a sample, wherever the film is."""
        if self.speakable is None:
            self.speakable = sampling.has_dialogue(self.cues)
        if not self.speakable and not self.aligned():
            self.report(status.Failure("no-match", "no dialogue"))

    def test_speed(self, start, duration, kind, floor, held):
        """Measure the source at the sample. Return its speed, or None without a result."""
        self.stage = "reading"
        # Before the test, because a seek during the test allows a new first one.
        self.access.probed = True
        progress = audio_reader.SampleProgress()
        self.lowest = cache()
        began = time.monotonic()
        since = began - self.access.since
        shares = []
        self.soundless = False
        program = program_setting()

        def probe(running):
            # Without a way to the sound, neither the test nor a pause makes sense.
            audio_reader.choose_reader(program)
            clock, used = time.monotonic(), time.thread_time()
            try:
                return audio_reader.probe_speed(
                    self.url,
                    start / duration,
                    running,
                    self.access.size,
                    progress=progress,
                )
            finally:
                elapsed = max(0.001, time.monotonic() - clock)
                shares.append((time.thread_time() - used) / elapsed)

        found = self.work(probe, TEST_TIME, floor)
        # What a reader needs to judge the value.
        connected = "?" if progress.connected is None else f"{progress.connected:.1f}"
        # Of one core, for the reading thread. Measured on one device only, so nothing
        # depends on it.
        share = f"{shares[0]:.2f}" if shares else "?"
        facts = (
            f" connect {connected} s "
            f"read {progress.data / audio_reader.MIB:.1f} MiB "
            f"in {time.monotonic() - began:.1f} s "
            f"cache min {self.lowest} cpu {share} since start or seek {since:.0f} s"
        )
        if found:
            limits = audio_reader.plan_sample(found.size, duration, found.speed)
            low = bool(sampling.hold_problem(limits, kind))
            self.access.tested(*found, time.monotonic(), low=low, held=held)
            describe_film(self.url, self.access)
            log(f"speed test {found.speed / audio_reader.MIB:.1f} MiB/s" + facts)
            return found.speed
        if self.failure:
            log(f"speed test failed {self.failure.stage} {self.failure.reason}" + facts)
            rule = status.REASONS[self.failure.reason]
            if rule.once and self.guided:
                # The index has timed these subtitles, so nobody misses the sound.
                self.soundless = True
            elif rule.permanent:
                self.report(self.failure)
        return None

    def skip_hold(self, cause):
        self.urgent = False
        log("hold skipped " + cause)

    def too_slow_to_hold(self, speed, duration, kind):
        """Also true for an unknown speed."""
        limits = audio_reader.plan_sample(self.access.size, duration, speed)
        return bool(sampling.hold_problem(limits, kind))

    def miss_hold(self, duration):
        """No hold is possible any more. One low speed test alone is not the reason."""
        if self.tests.count("low") > 1:
            self.skip_hold("too slow")
        elif len(self.tests) >= sampling.SPEED_TESTS:
            self.skip_hold("speed unknown")
        else:
            self.skip_hold("too late" if duration else "unknown length")
            return
        # The next test sets the pace of a sample, so it must not come too early.
        self.ready = max(self.ready, self.access.since + sampling.EARLY_TIME)

    def hold_samples(self, sample):
        """Measure, confirm and switch in one pause, as far as it has time."""
        with self.hold(
            f" need {sample.limits.need / audio_reader.MIB:.0f} MiB "
            f"speed {self.access.speed / audio_reader.MIB:.1f} MiB/s "
            f"expected {sample.limits.expected:.0f} s"
        ) as paused:
            if not paused:
                return
            sample.read_until = self.started + sampling.hold_read_time(sample.kind)
            self.take(sample)
            spent = time.monotonic() - self.started
            if self.holding and self.pending:
                second = self.confirm_in_hold(sample, spent)
                if second:
                    self.take(second)

    def confirm_in_hold(self, first, spent):
        """Return the confirming sample when it fits into the rest of this hold."""
        start = self.confirming_start()
        # The first analysis tells how much time the second one needs.
        analysis = spent - (first.seconds or 0)
        if start is None or not self.second_fits(start, first, analysis):
            return None
        consent = self.sample_consent()
        kind = self.first_analysis(consent)
        ready = align.budget.now() + (first.seconds or 0)
        if kind == "cloud" and not align.budget.available(ready, 2):
            return None
        if not self.valid(properties()):
            return None
        until = time.monotonic() + self.hold_left() - sampling.SWITCH_ROOM - analysis
        cuts = sampling.ratio_cuts(self.original_cues, start, self.trial_ratios())
        return sampling.Sample(
            start, cuts, first.limits, until, kind, consent, 2, held=True
        )

    def second_fits(self, start, first, analysis):
        """Its place can hold far more data than the first one, also close to it."""
        index = self.access.index
        begin = start * 1000
        need = index.data_between(begin, begin + LENGTH * 1000) if index else None
        origin = "index" if need else "average"
        need = need or sampling.average_data(self.access.size, self.length())
        seconds = sampling.confirming_time(
            need, first.progress.data, first.seconds, analysis
        )
        left = self.hold_left()
        if seconds <= left:
            return True
        log(
            f"second sample later {origin} {need / audio_reader.MIB:.0f} MiB "
            f"needs {seconds:.1f} s left {left:.1f} s"
        )
        return False

    def confirming_start(self):
        """Return the place of the confirming sample, with dialogue under its ratio."""
        cues = align.scale(self.original_cues, self.pending.ratio)
        window = sampling.confirming_window(
            cues, self.pending, self.length(), self.attempted
        )
        return window[0] if window else None

    def sample_consent(self):
        """No cloud job for a sample that only has to confirm a ratio.

        And none is waited for in a long pause: the device analyzes the sample.
        """
        if not self.cloud_allowed() or self.waits_for_ratio():
            return False
        pause = self.cloud_paused()
        if pause and not self.unclouded:
            log(f"cloud paused {pause:.0f} s")
        self.unclouded = bool(pause)
        return not pause

    def cloud_paused(self):
        """Seconds left of a pause of the cloud in which the device takes over, or 0.

        With a home server the cloud is only a fallback, and analyze() decides.
        """
        return 0 if self.paired else align.budget.long_pause(align.budget.now())

    def limit_pauses(self, reserve):
        """In a long pause of the cloud its limit is used up too. The viewer reads it."""
        return bool(
            self.cloud_paused()
            and cloud_spent(reserve)
            and self.cloud_allowed()
            and not self.waits_for_ratio()
        )

    def first_analysis(self, consent):
        return "paired" if self.paired else "cloud" if consent else "energy"

    def length(self):
        """Seconds of the film. Without a length from Kodi, those of the subtitles."""
        return read_player("getTotalTime") or self.cues[-1][1] / 1000

    def next_sample(self):
        """Take one sample: in a hold after the start or a seek, else in the background."""
        duration = read_player("getTotalTime")
        if self.access.refused:
            return
        # With a home server, consent applies only after the server failed.
        consent = self.sample_consent()
        cloud = consent and not self.paired
        interval = CLOUD_NEXT if cloud else NEXT
        if self.guided and (self.soundless or not self.paired):
            return
        now = read_player("getTime")
        if self.urgent:
            if self.guided:
                self.urgent = False
            elif (
                abs(now - self.origin) >= sampling.hold_window(self.tests)
                or len(self.tests) >= sampling.SPEED_TESTS
            ):
                self.miss_hold(duration)
                if time.monotonic() < self.ready:
                    return
            elif not self.access.may_hold(self.file):
                self.skip_hold("after a failure")
            elif not duration:
                # Kodi can learn the length a little after the start.
                self.ready = time.monotonic() + 2
                return
        held = self.urgent
        if not held and cache() < (65 if self.guided else 32):
            self.starve()
            self.ready = time.monotonic() + 4
            return
        confirm = self.pending is not None
        refine = None if held or confirm else self.refinement(now)
        if cloud and refine and not align.budget.available(align.budget.now(), 12):
            refine = None
        setbacks = []
        # Leave ten jobs for starts, uncovered seeks and confirmations.
        # Refinements share the regular budget and yield first.
        reserve = 12 if refine is not None else 2 if held or confirm else 10
        if cloud and not align.budget.available(align.budget.now(), reserve):
            if not cloud_spent(reserve):
                self.starved = None
                self.ready = time.monotonic() + 5
                return
            cloud = consent = False
            setbacks.append(status.Failure("cloud-limit", "quota"))
        elif not consent and self.limit_pauses(min(reserve, 10)):
            setbacks.append(status.Failure("cloud-limit", "quota"))
        length = self.length()
        at = refine
        if confirm:
            start = self.confirming_start()
            if start is None:
                if self.waits_for_ratio():
                    self.unconfirmed(held)
                self.drop_pending()
                return
        else:
            if at is None:
                # Once something matched, the next result should come before the
                # film gets there.
                ahead = self.took if self.points and not held else -10
                at = max(self.target, now + ahead)
                if cloud and at < self.cloud_from:
                    cloud = consent = False
                    interval = NEXT
            if at > now + LOOKAHEAD or at >= length:
                if at >= length:
                    self.give_up_places()
                self.starved = None
                self.ready = time.monotonic() + 4
                return
            if (
                self.guided
                and self.attempted
                and not any(abs(at - a / 1000) <= 90 for a, _ in self.anchors)
            ):
                self.target = at + interval
                return
            start, cut = align.window(
                self.cues, at, LENGTH, length, 10 if refine is not None else 80
            )
            repeated = sampling.repeated(start, self.attempted)
            if not sampling.usable(cut) or repeated:
                if refine is not None:
                    self.attempted.add(refine)
                else:
                    self.target = at + interval
                if held:
                    self.skip_hold("checked before" if repeated else "no dialogue")
                if not repeated:
                    self.without_dialogue()
                self.ready = time.monotonic() + 2
                return
        kind = self.first_analysis(consent)
        speed = self.access.trusted(time.monotonic())
        if held or self.slow or not speed:
            # After a start or a seek the cache can be low, and one test must be possible.
            # It can make Kodi buffer, so no other one may do that, however it ended.
            if held and self.access.probed and cache() < REPEAT_CACHE:
                self.ready = time.monotonic() + 1
                return
            floor = 0 if held and not self.access.probed else cache_floor()
            began = time.monotonic()
            tested = self.test_speed(start, length, kind, floor, held)
            low = bool(tested) and self.too_slow_to_hold(tested, length, kind)
            outcome = "low" if low else "good" if tested else "failed"
            # The first good test still belongs to the window of those before it.
            before, self.tests = self.tests, [*self.tests, outcome]
            window = sampling.hold_window(before if outcome == "good" else self.tests)
            if self.access.refused or self.soundless or not self.valid(properties()):
                return
            if confirm and not self.pending:
                # Dropped during the test, so there is nothing to confirm here.
                return
            failure = self.failure
            if failure and failure.stage == "cache" and not held:
                self.postpone(failure)
                return
            speed = tested or self.access.trusted(time.monotonic())
            early = self.access.since + sampling.EARLY_TIME
            if not held and low and time.monotonic() < early:
                # Such a value can be far too low, so it does not plan a sample.
                self.ready = early
                return
        if held:
            if abs(read_player("getTime") - self.origin) >= window:
                self.miss_hold(duration)
                return
            if self.too_slow_to_hold(speed, duration, kind):
                if len(self.tests) >= sampling.SPEED_TESTS:
                    self.miss_hold(duration)
                else:
                    self.ready = max(
                        time.monotonic() + sampling.SPEED_TEST_PAUSE,
                        began + sampling.SPEED_TEST_INTERVAL,
                    )
                return
            self.urgent = False
            limits = audio_reader.plan_sample(self.access.size, duration, speed)
            seconds = sampling.hold_read_time(kind)
        else:
            plan = sampling.background_limits(
                self.access.size, speed, duration, start - now, slow=self.slow
            )
            if not plan:
                log("sample skipped too slow")
                failure = status.Failure("too-heavy", "speed test")
                self.failed_sample(failure, held=False)
                self.postpone(failure)
                return
            limits, seconds = plan
        sample = sampling.Sample(
            start,
            sampling.ratio_cuts(self.original_cues, start, self.trial_ratios()),
            limits,
            time.monotonic() + seconds,
            kind,
            consent,
            reserve,
            held,
            at if refine is None and not confirm else None,
        )
        sample.setbacks += setbacks
        if held:
            self.hold_samples(sample)
        else:
            self.take(sample)

    def tick(self, state):
        if not self.same_video():
            return
        sub, audio = selection(state)
        if self.disabled == "not-loaded" and self.lost is not None:
            self.arrive(state)
            untouched = self.choice == (True, self.track[0])
            late = untouched and sub in self.arrived
            # Our own request for the track reads the same until the cache ends.
            again = sub == self.track[0] and not (
                self.request
                and self.request.index == sub
                and not settled(state, self.request.since)
            )
            if (late or again) and not self.left(state):
                # The viewer selected the track again, or Kodi took a copy late.
                self.disabled = False
                self.lost = time.monotonic()
                if again:
                    self.step = 0
                    # When this is our own late request, the copies still follow.
                    self.arrival = self.lost
                    self.request = None
                    self.ignored = 0
        if self.disabled:
            self.give_back(state)
            return
        if not state or state.get("speed") not in (0, 1):
            return
        self.arrive(state)
        if self.left(state):
            self.end("viewer-choice")
            return
        if not self.answered(state):
            return
        if self.arrived and not self.settle_arrival(state):
            return
        if sub != self.track[0]:
            if state.get("currentsubtitle") == {}:
                self.mend(state)
            return
        if self.lost is not None:
            if settled(state, self.lost):
                self.found("original")
            return
        if audio < 0:
            return
        if audio != self.track[1]:
            self.drop_pending()
            if sub != self.original:
                # Restore only if both indices still identify our tracks and
                # the viewer has left the correction selected.
                fresh = properties(True)
                if (
                    selection(fresh) != (sub, audio)
                    or not fresh.get("subtitleenabled")
                    or delayed()
                    or not self.same_video()
                    or not followed(self.url, self.file)
                    or monitor.abortRequested()
                ):
                    return
                tracks = fresh.get("subtitles", [])
                if (
                    sub >= len(tracks)
                    or tracks[sub] != self.tracks[sub]
                    or tracks[self.original] != self.original_track
                ):
                    self.end("internal")
                    return
                if not self.select(self.original, sub):
                    return
                # answered() confirms the selection before the next sample.
                sub = self.original
                self.unchanged()
            self.track = (sub, audio)
            self.reset(False)
            log(f"audio changed to {audio}")
            return
        if self.moved():
            now = read_player("getTime")
            near = [t for t in self.points if abs(t / 1000 - now) < 80]
            # A small jump, as to hear a line again, keeps the first measurement.
            if self.pending and abs(self.pending.center / 1000 - now) >= 80:
                self.drop_pending()
            covered = bool(self.guided or near or self.pending)
            self.move(not covered)
            if covered:
                cloud = self.cloud_allowed() and not self.paired
                cloud = cloud and not self.cloud_paused()
                self.target += CLOUD_NEXT if cloud else NEXT
            log("seek covered" if covered else "seek rescan")
        if (
            self.unmeasured
            and not self.wanted
            and self.access.index
            and self.access.index.refs
        ):
            self.compare_with_index()
        if self.blocked() or time.monotonic() < self.ready or not self.valid(state):
            if state.get("speed") == 0:
                # The cache can fill now.
                self.starved = None
            return
        if xbmc.getCondVisibility("Player.Caching"):
            self.starve()
            return
        if self.wanted:
            self.correct()
            return
        if 0 < read_player("getTotalTime") < LENGTH:
            return
        if self.index_now():
            first = not self.checked
            self.prepare()
            if first or self.wanted or not self.valid(properties()):
                return
        self.next_sample()

    def blocked(self):
        """An old worker still runs, so no job can start."""
        now = time.monotonic()
        if not busy():
            self.stuck = None
            return False
        self.stuck = self.stuck or now
        if now - self.stuck >= STUCK_TIME and not self.guided:
            self.report(status.Failure("internal", "worker stuck"))
        return True

    def index_now(self):
        """The index comes before the first sample. Later it gives way to urgent ones."""
        if self.index_due is None or time.monotonic() < self.index_due:
            return False
        if self.checked and self.waits():
            return False
        # Without sound to read, nothing urgent can follow.
        return not (self.checked and self.urgent) or bool(self.access.refused)


def describe_film(url, access):
    """Log what the film is, once per film."""
    if access.described:
        return
    duration = read_player("getTotalTime")
    access.described = True
    label = xbmc.getInfoLabel
    log(
        status.film_line(
            url,
            access.size,
            duration,
            label("VideoPlayer.AudioCodec"),
            label("VideoPlayer.AudioChannels"),
            label("VideoPlayer.AudioLanguage"),
            label("Player.Process(videofps)") or access.rate,
        )
    )


def manual_download(file):
    """The viewer chose this file in Kodi's dialog. Its place and pattern tell it."""
    if not file:
        return False
    folder, name = os.path.split(os.path.normpath(file[0]))
    return bool(
        folder.endswith(MANUAL_FOLDER)
        and name.lower().startswith("tempsubtitle.")
        and DOWNLOAD.fullmatch(os.path.splitext(name)[0])
    )


def kodi_copies(file):
    """Find Kodi's copies of a manual download by their bytes, as (path, language).

    Kodi writes TempSubtitle.<language> with its own code, or with none when it does
    not know the language in its dialog. The provider can have written another one.
    """
    folder = glob.escape(xbmcvfs.translatePath("special://temp/"))
    copies = []
    for path in glob.glob(os.path.join(folder, "TempSubtitle.*")):
        match = KODI_COPY.fullmatch(os.path.basename(path))
        # Kodi or the provider can remove a file at any time.
        with contextlib.suppress(OSError):
            if match and os.path.getsize(path) == file[2]:
                with open(path, "rb") as copy, open(file[0], "rb") as original:
                    if copy.read() == original.read():
                        copies.append((path, match[1].lower()))
    return copies


def lists_copy(sub, tag):
    """Kodi made this track of TempSubtitle.<tag>. An unknown tag stays in the name."""
    name = words(title(sub)[0])
    if sub.get("language", "").lower() in ("", "und", "unk"):
        return name == words("tempsubtitle." + tag)
    return bool(tag) and name == ["tempsubtitle"] and compatible(sub, tag)


def kodi_tracks(file, tracks):
    """Return where Kodi's list can hold the manual download, proved by its bytes.

    Kodi lists each copy once, so a second download in the same language does not
    change the list at all. Two formats of one language look the same there.
    """
    if not manual_download(file):
        return []
    tags = [tag for _, tag in kodi_copies(file)]
    return [
        index
        for index, sub in enumerate(tracks)
        if sub.get("index") == index and any(lists_copy(sub, tag) for tag in tags)
    ]


class ManualDownload:
    """Pair two short-lived events once, then allow an unbounded picker pause."""

    def __init__(self):
        self.tracks = None
        self.seen = set()
        self.file = None
        self.file_until = self.track_until = 0
        self.unmatched_until = 0
        self.overlap_until = 0
        self.index = None
        self.copied = None  # Kodi has had its copy since then

    def observe(self, file, tracks, data):
        now = time.monotonic()
        if file != self.file:
            self.index = None
            self.copied = None
            self.file = file
            self.file_until = 0
            if manual_download(file) and file not in self.seen:
                self.seen.add(file)
                if self.tracks is not None and -2 <= time.time() - file[1] / 1e9 <= 30:
                    # A blank provider property cancels the candidate, but its
                    # stripped track can still arrive during the next download.
                    self.overlap_until = (
                        self.unmatched_until if now <= self.unmatched_until else 0
                    )
                    self.unmatched_until = self.file_until = now + 3

        if tracks is None:
            return None
        if tracks != self.tracks:
            before = self.tracks
            self.tracks = tracks
            self.index = None
            ambiguous = self.track_until and now <= self.track_until
            self.track_until = 0
            if (
                before is not None
                and tracks
                and tracks[:-1] == before
                and words(title(tracks[-1])[0])[:1] == ["tempsubtitle"]
                and not ambiguous
            ):
                self.track_until = now + 3
            else:
                self.file_until = 0

        if (
            self.file_until
            and self.track_until
            and now <= min(self.file_until, self.track_until)
        ):
            self.file_until = self.track_until = 0
            sub = tracks[-1]
            name, external = title(sub)
            lang = language(file[0])
            stripped = names("tempsubtitle", lang)
            if (
                external
                and (
                    (words(name) in stripped and not self.overlap_until)
                    or words(name) in names(*split_name(file[0]))
                )
                and sub.get("language", "").lower() not in ("", "und", "unk")
                and compatible(sub, lang)
                and sub.get("index") == len(tracks) - 1
            ):
                self.index = len(tracks) - 1
                self.unmatched_until = self.overlap_until
        if self.index is None:
            found = kodi_tracks(file, tracks)
            if found:
                self.copied = self.copied or now
                # Kodi writes its copy just before it lists and selects the track.
                if settled(data, self.copied):
                    selected = selection(data)[0]
                    if selected in found:
                        self.index = selected
                    elif len(found) == 1:
                        self.index = found[0]
        return self.index


class Playback:
    """Bind once per download and playback, even when the viewer changes tracks.

    leftover: None, or a download from before this playback. Nobody has asked for it
        here until Kodi lists its track, so until then it is only logged. A file that
        is written again has another time and is no leftover.
    closing: None, or the time since which Kodi reports a video that cannot be read.
    seconds: see measure().
    """

    def __init__(self):
        self.session = None
        self.leftover = None
        self.video = None
        self.previous = None
        self.recent = None
        self.watch(None, None)
        self.missed = None
        self.closing = None
        self.quiet = False  # see stand_by()
        self.old_addon_told = None  # Player.generation at the last try to tell it
        self.provider_checked = False
        self.seconds = 0
        self.film = status.Film(log, feedback, notices)
        self.access = sampling.FilmAccess()

    def leave(self, cause):
        """The session ends. Log it when it still worked, because that is no failure."""
        if self.session and not self.session.disabled:
            log("session ended " + cause)
        self.session = None

    def choose(self, file):
        """Follow the newest download, usable or not. A session of an older one ends."""
        self.film.choose(file)
        if self.session and self.session.file != file:
            self.leave("new subtitles")

    def watch(self, file, tracks):
        """Start to look for the track of a download. tracks: the list before it."""
        self.file = file
        self.before = tracks
        self.seen = False  # Kodi has tried to open the track
        self.chosen = False  # the viewer decided otherwise after that
        self.empty = None  # nothing is selected since then
        self.waiting = None
        self.gone = None  # nothing is selected and the download is deleted since then
        self.mute = None  # the film plays without a soundtrack since then

    def refuse(self, file, cause):
        if self.missed != (file, cause):
            self.missed = file, cause
            log("not attached " + cause)

    def unattached(self, file, data, index):
        """Report a download that Kodi never selected, unless the viewer chose otherwise."""
        if file == self.leftover:
            self.refuse(file, "earlier playback")
            return
        now = time.monotonic()
        selected = selection(data)[0]
        if not self.waiting:
            self.waiting = now, selected
        since, first = self.waiting
        if data.get("speed") != 1:
            since = now
            self.waiting = since, first
        if now - since < ATTACH_GRACE:
            if not self.missed or self.missed[0] != file:
                self.refuse(file, "waiting")
            return
        # A track that is not in the list cannot be refused. The selection then
        # tells something only when it changed.
        chosen = not data.get("subtitleenabled") or (
            0 <= selected != (first if index is None else index)
        )
        if chosen and data.get("subtitleenabled") and index is None:
            chosen = not self.probable(file, data, selected)
        failure = status.Failure("viewer-choice" if chosen else "not-loaded", "attach")
        missing = not chosen and not file[2]
        self.refuse(file, "empty file" if missing else failure.reason)
        self.report(failure)

    def probable(self, file, data, selected):
        """The selected track is this manual download, although nothing proves it."""
        if not manual_download(file):
            return False
        tracks = data.get("subtitles", [])
        known = len(tracks if self.before is None else self.before)
        if selected < known:
            # Kodi uses the track of an earlier one in the same language again.
            return words(title(data["currentsubtitle"])[0])[:1] == ["tempsubtitle"]
        # A later addition is another choice. Our own copies are none.
        added = [
            index
            for index in range(known, len(tracks))
            if not title(tracks[index])[0].startswith("audio_sync_")
        ]
        return added[:1] == [selected]

    def baseline(self, file, tracks):
        """Keep append evidence while the provider publishes its window properties."""
        if not file:
            if self.recent and self.recent[2]:
                self.recent = None
            if tracks is not None and tracks != self.previous:
                before = self.previous
                self.previous = tracks
                self.recent = None
                if before is not None and tracks[: len(before)] == before:
                    self.recent = before, time.monotonic() + 3, None
            return self.previous
        if self.recent:
            before, deadline, matched = self.recent
            if (
                (file == matched or (matched is None and time.monotonic() <= deadline))
                and tracks == self.previous
                and (matched or fresh_autoload(file))
                and named_download(file, tracks, before) is not None
            ):
                # Once identified, allow audio and the parser to settle for this file.
                self.recent = before, deadline, file
                return before
            self.recent = None
        return self.previous

    def bind(self, file, data, index):
        """Start a session when the track is selected, or when Kodi failed to open it."""
        selected, audio = selection(data)
        enabled = data.get("subtitleenabled")
        empty = data.get("currentsubtitle") == {}
        if selected == index and enabled:
            self.chosen = False
        if self.seen and (not enabled or delayed() or selected not in (-1, index)):
            self.chosen = True
        if self.chosen:
            self.refuse(file, "viewer-choice")
            self.report(status.Failure("viewer-choice", "attach"))
            return
        if not enabled or not (selected == index or empty):
            self.empty = None
            self.unattached(file, data, index)
            return
        if delayed():
            self.refuse(file, "manual-delay")
            self.report(status.Failure("manual-delay", "attach"))
            return
        self.seen = True
        self.waiting = None
        lost = None
        if empty:
            # One empty reading can be older than the selection.
            lost = self.empty = self.empty or time.monotonic()
            if not settled(data, lost):
                self.refuse(file, "waiting")
                return
        else:
            self.empty = None
        if data.get("speed") != 1 or audio < 0:
            self.refuse(file, "paused" if audio >= 0 else "no soundtrack")
            now = time.monotonic()
            self.mute = (self.mute or now) if data.get("speed") == 1 else None
            if self.mute and now - self.mute >= ATTACH_GRACE:
                self.report(status.Failure("no-match", "no soundtrack"))
            return
        url, generation = self.video
        if (url, generation) != (read_player("getPlayingFile"), player.generation) or (
            source(url) != file
        ):
            return
        self.recent = None
        self.session = Session(
            url,
            file,
            (index, audio),
            data["subtitles"],
            self.film,
            self.access,
            lost,
        )
        self.previous = self.session.tracks
        if empty:
            self.session.tick(data)
            self.previous = self.session.tracks

    def tick(self):
        """Look at Kodi once. Raise PlayerClosed only if the end of a video never ends."""
        try:
            self.look()
        except PlayerClosed:
            now = time.monotonic()
            self.closing = self.closing or now
            if now - self.closing < CLOSING_TIME:
                return
            self.closing = None
            raise
        self.closing = None

    def look(self):
        if player.isPlayingVideo() and not alone(self.session):
            self.stand_by()
            return
        self.quiet = False
        self.follow()
        self.film.crashing = False
        # Without a speed test the size stays unknown.
        if (
            self.video
            and self.film.file
            and time.monotonic() - self.started >= FILM_LINE_TIME
        ):
            describe_film(self.video[0], self.access)
        self.show()
        self.check_provider()

    def stand_by(self):
        """The old add-on is enabled, or nobody knows. Leave the subtitles as they are.

        The session stays: Kodi may just have missed one answer. When it goes on, it
        sees what the viewer has chosen meanwhile.
        """
        session = self.session
        if not self.quiet:
            self.quiet = True
            feedback.close()
        if session:
            session.starved = None
            if session.holding:
                session.release()
        if old_addon != "enabled" or self.old_addon_told == player.generation:
            return
        try:
            self.measure()
        except PlayerClosed:
            return
        if self.seconds >= SHORT_VIDEO and not notices.read("old-addon"):
            self.old_addon_told = player.generation
            if feedback.failure("reason_old_addon", "failure_old_addon"):
                notices.remember("old-addon", "told", lasting=False)

    def check_provider(self):
        """Once per film: without a fitting provider no download ever arrives here."""
        film, session, now = self.film, self.session, time.monotonic()
        if self.provider_checked or not self.video or self.seconds < SHORT_VIDEO:
            return
        busy_screen = (
            old_addon != "off"
            or now < max(self.started + PROVIDER_WAIT, film.message_from)
            or now < film.message_until
            or film.owed
            or film.success is not None
            or (
                session and (session.holding or session.urgent) and not session.disabled
            )
        )
        if busy_screen or not player.isPlayingVideo():
            return
        self.provider_checked = True
        version = other_addons.unfit_provider()
        if not version:
            return
        log("provider " + version)
        # One entry for each version, so that no version is told twice.
        key = "provider " + version
        if not notices.read(key, "told") and feedback.failure(
            "reason_provider", "failure_provider"
        ):
            film.other_message(now)
            notices.remember(key, "told", lasting=True)

    def show(self):
        """Show what the film has for the viewer, unless it is not the time for it."""
        if old_addon != "off":  # it can come in the middle of a tick
            return
        film, session = self.film, self.session
        active = bool(session and not session.disabled)
        hint = active and film.hint_due(time.monotonic())
        if not (film.owed or film.success is not None or hint) or not self.video:
            return
        if session and session.holding:
            return
        if not player.isPlayingVideo() or self.video[1] != player.generation:
            return
        try:
            self.measure()
            if self.video[0] != read_player("getPlayingFile"):
                return
        except PlayerClosed:
            # When this goes on, it is the error that the viewer has to know about.
            if not film.crashing:
                raise
        if self.seconds < SHORT_VIDEO:
            return
        waiting = bool(session and session.waits())
        if (film.owed or hint) and not waiting:
            # No message follows a choice that the viewer made meanwhile.
            state = properties(True)
            if not state:
                return
            if active:
                if session.left(state):
                    session.end("viewer-choice")
                    active = False
            elif not state.get("subtitleenabled") or delayed():
                film.owed = None
        try:
            badges = xbmcaddon.Addon().getSettings().getBool("show_sync")
        except Exception:  # noqa: BLE001 - the switch is on by default
            badges = True
        aligned = bool(session and session.aligned())
        film.show(
            time.monotonic(),
            waiting=waiting,
            aligned=aligned,
            badges=badges,
            active=active,
        )

    def measure(self):
        """Learn whether this is a film or a short video, see SHORT_VIDEO.

        Without a length, the time that has played tells it.
        """
        self.seconds = read_player("getTotalTime") or read_player("getTime")

    def crashed(self):
        """The monitor loop raised an exception. Tell the viewer when it goes on."""
        left = self.session and self.session.disabled == "viewer-choice"
        followed = self.file and self.file != self.leftover
        if self.film.crashed() and followed and not left:
            self.report(status.Failure("internal", "monitor"))
        self.show()

    def report(self, failure):
        """Declare a failure outside a session. A message also ends the holds."""
        self.film.report(failure)
        self.access.failed(failure.reason, self.film.file)

    def follow(self):
        # Cleanup survives disabled sessions, source changes and RPC outages.
        if self.session and self.session.holding:
            self.session.release()
            if self.session.holding:
                self.measure()  # raises when Kodi has closed the video
                return
            if player.isPlayingVideo():
                return
        if not player.isPlayingVideo():
            self.leave("stopped")
            self.video = None
            return
        url = read_player("getPlayingFile")
        video = (url, player.generation)
        self.measure()
        if self.video != video:
            self.leave("next video")
            self.video = video
            self.leftover = player.leftover
            self.started = time.monotonic()
            self.manual = ManualDownload()
            self.previous = None
            self.recent = None
            self.watch(None, None)
            self.missed = None
            self.provider_checked = False
            self.film = status.Film(log, feedback, notices)
            self.access = sampling.FilmAccess(self.started, player.seek_id)
        if not url.startswith(("https://", "http://")):
            self.unusable(tracked(url), "source-refused", "address")
            return
        file = source(url)
        data = properties(True)
        if not data:
            return
        if not file:
            file = source(url)
        if file:
            self.choose(file)
        else:
            self.not_ready(url)
        deleted = not file and self.session and not self.session.disabled
        if deleted:
            # No other download has come, and the session holds the content of this one.
            file = self.session.file
            if self.missed != (file, "deleted"):
                self.missed = file, "deleted"
                log("download deleted")
        if file != self.file:
            self.watch(file, self.manual.tracks)
        if self.session and data.get("speed") != 1:
            self.session.not_late()
        manual_index = self.manual.observe(file, data.get("subtitles"), data)
        if self.session and file:
            closed = deleted and selection(data)[0] < 0
            if closed and (self.gone or not self.session.reopens()):
                self.miss(data)
                return
            self.gone = None
            before = self.session.tracks
            self.session.tick(data)
            if before != self.session.tracks:
                # A verified correction is already part of the next baseline.
                self.manual.observe(file, self.session.tracks, data)
            self.previous = self.session.tracks
            return
        previous = self.baseline(file, data.get("subtitles"))
        if not file:
            self.miss(data)
            return
        index = listed_download(file, data.get("subtitles", []), previous, manual_index)
        if index is None:
            self.unattached(file, data, index)
        else:
            self.leftover = None
            self.bind(file, data, index)

    def miss(self, data):
        """The newest download is gone, and nothing shows its subtitles."""
        session = self.session
        if not session:
            if self.film.file and not self.film.reasons.get("file"):
                # It went before a session could start.
                self.unattached(self.film.file, data, None)
            return
        if session.disabled:
            session.give_back_without_file(data)
            return
        now = time.monotonic()
        if data.get("speed") != 1 or not self.gone:
            self.gone = now
        if now - self.gone < ATTACH_GRACE:
            return
        if session.left(data):
            session.end("viewer-choice")
            return
        session.lost = session.lost or self.gone
        session.report(status.Failure("not-loaded", "file"))

    def not_ready(self, url):
        """The newest download cannot be followed: it is empty or of another type."""
        file = tracked(url)
        if not file or file[2]:
            self.unusable(file, "unsupported", "file")
            return
        known = self.leftover, self.film.file
        if file[1] or file[0] not in [old[0] for old in known if old]:
            # Kodi has nothing to load. miss() gives the provider time to write it.
            # A known download that disappears is no new one.
            self.choose(file)

    def unusable(self, file, reason, stage):
        if not file or not (file[2] or file[1]):
            return
        self.choose(file)
        if file == self.leftover:
            tracks = properties(True).get("subtitles", [])
            copies = kodi_tracks(file, tracks)
            if listed_download(file, tracks, None, *copies[:1]) is None:
                self.refuse(file, "earlier playback")
                return
            self.leftover = None
        self.refuse(file, reason)
        self.report(status.Failure(reason, stage))


def run():
    version = xbmcaddon.Addon().getAddonInfo("version")
    log(f"started {version} build {status.build()}")
    for old in glob.glob(os.path.join(temp, "audio_sync_*")):
        try:
            if (
                re.fullmatch(
                    rf"audio_sync_[a-f0-9]{{12}}(?:\.{TAG})?\.(?:srt|vtt|ass|ssa)",
                    os.path.basename(old),
                    re.IGNORECASE,
                )
                and os.path.isfile(old)
                and time.time() - os.path.getmtime(old) > 86400
            ):
                os.unlink(old)
        except OSError:
            pass
    playback = Playback()
    while not monitor.waitForAbort(0.5):
        try:
            playback.tick()
        except Exception as exc:  # noqa: BLE001 - keep monitoring after Kodi and transport errors
            log(status.error(exc))
            if playback.session and playback.session.holding:
                continue
            with contextlib.suppress(Exception):
                playback.crashed()
            if monitor.waitForAbort(5):
                break
    audio_reader.close()
    feedback.close()
    # Shutdown has no more monitor ticks. Allow a brief RPC recovery window.
    for _ in range(3):
        if not playback.session or not playback.session.holding:
            break
        time.sleep(0.2)
        playback.session.release()


if __name__ == "__main__":
    run()
