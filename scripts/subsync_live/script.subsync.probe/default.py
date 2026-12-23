# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Temporary helper inside Kodi for live checks of Magic Subtitles Sync.

Started by device.py with key=value parameters, one mode for each start:

    provider  read auto_download and the remaining downloads; set=true|false changes it
    playing   properties of the running video
    index     read the MKV index with the add-on's own code
    places    read sound at at=300+900 and ask the paired server; sub=FILE:FILE
    speed     the add-on's speed test every every=4 seconds until last=60
    step      play a video (video=N), then load sub=FILE; audio_only=1, audio=N, seek=S
    load      load sub=FILE into the running video
    record    player readings each second, for seconds=120
    clear     remove the switches that a step has set
    cleanup   remove everything that this helper wrote, and the helper

Results go to result.jsonl in its own data folder, never to the Kodi log. The address
of a video stays in playing.json there. Do not use assert: Kodi runs Python with -O.
Do not leave a thread behind: it keeps Kodi from quitting.
"""

import sys

sys.dont_write_bytecode = True
import json
import os
import re
import shutil
import time
import traceback

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

ID = "script.subsync.probe"
SERVICE = "service.magic.subsync"
PROVIDER = "service.subtitles.opensubtitles-com"
ADDONS = xbmcvfs.translatePath("special://home/addons/")
DATA = xbmcvfs.translatePath("special://profile/addon_data/")
OUT = os.path.join(DATA, ID, "")
MIB = 1024 * 1024
AUDIO_ONLY = "magic_subsync.audio_only"
DOWNLOAD = "os_com:last_loaded_subtitle"
DOWNLOAD_FOR = "os_com:last_loaded_subtitle_for"
PROPERTIES = AUDIO_ONLY, DOWNLOAD, DOWNLOAD_FOR

args = dict(a.lstrip("?").split("=", 1) for a in sys.argv[1:] if "=" in a)
monitor, player = xbmc.Monitor(), xbmc.Player()
home_window = xbmcgui.Window(10000)


class Refused(Exception):
    """An error of this helper. Its text is fixed and holds no data."""


def emit(**fields):
    row = dict(tag=args.get("tag", ""), t=round(time.time(), 2), **fields)
    with open(OUT + "result.jsonl", "a") as f:
        f.write(json.dumps(row) + "\n")


def save(name, data):
    with open(OUT + name, "w") as f:
        json.dump(data, f)


def load_json(name):
    with open(OUT + name) as f:
        return json.load(f)


def rpc(method, **params):
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return json.loads(xbmc.executeJSONRPC(json.dumps(request))).get("result")


def running():
    return not monitor.abortRequested()


def video_address():
    """videos.json holds the addresses of the test videos, playing.json the last one."""
    if "video" in args:
        url = load_json("videos.json")[int(args["video"])]
    else:
        url = load_json("playing.json")["url"]
    if not url.startswith("http"):
        raise Refused("not an http address")
    return url


def provider():
    if args.get("set") in ("true", "false"):
        xbmcaddon.Addon(PROVIDER).setSetting("auto_download", args["set"])
        monitor.waitForAbort(2)
    addon = xbmcaddon.Addon(PROVIDER)
    # The field also holds account data: take only the number out of it.
    found = re.search(r"Quota: (\d+)", addon.getSetting("account_details"))
    emit(
        auto_download=addon.getSetting("auto_download"),
        remaining=int(found[1]) if found else None,
    )


def playing():
    if not player.isPlayingVideo():
        emit(playing=False)
        return
    label, url = xbmc.getInfoLabel, player.getPlayingFile()
    size = None
    if url.startswith("http"):
        import requests

        with requests.get(
            url, headers={"Range": "bytes=0-0"}, stream=True, timeout=(5, 8)
        ) as reply:
            found = re.search(r"/(\d+)$", reply.headers.get("Content-Range", ""))
            size = int(found[1]) if found else None
    details = rpc(
        "Player.GetProperties",
        playerid=1,
        properties=["audiostreams", "currentaudiostream", "subtitles"],
    )
    save("playing.json", {"url": url, "details": details})
    seconds = player.getTotalTime()
    path = url.split("?")[0].lower()
    kind = re.search(r"\.(mkv|mp4|m4v|avi|mov|m2ts|ts|webm|wmv)$", path)
    emit(
        playing=True,
        size=size,
        total=round(seconds),
        mbit=round(size * 8 / seconds / 1e6, 1) if size and seconds else None,
        container=kind[1] if kind else "unknown",
        codec=label("VideoPlayer.AudioCodec"),
        channels=label("VideoPlayer.AudioChannels"),
        language=label("VideoPlayer.AudioLanguage"),
        fps=label("Player.Process(videofps)"),
    )


def index():
    sys.path.insert(0, ADDONS + SERVICE)
    import guide

    began = time.monotonic()
    found = guide.read_index(video_address(), running, 40)
    save("index.json", [list(times) for times in found.refs])
    emit(
        tracks=[len(times) for times in found.refs],
        rate=found.rate,
        cause=found.cause,
        seconds=round(time.monotonic() - began, 1),
    )


def places():
    sys.path.insert(0, ADDONS + SERVICE)
    import align
    import audio_reader
    import lan

    url = video_address()
    files = {}
    for name in args["sub"].split(":"):
        with open(OUT + name, "rb") as f:
            files[name] = align.timings(f.read())
    for start in [int(place) for place in args["at"].split("+")]:
        began = time.monotonic()
        try:
            rate, sound = audio_reader.sample(url, start, 65, running, 1500 * MIB)
        except Exception as e:  # noqa: BLE001 - the next place can still work
            emit(place=start, read_failed=safe_text(e))
            continue
        seconds = round(time.monotonic() - began, 1)
        with open(OUT + f"sound_{start}.raw", "wb") as f:
            f.write(sound)
        for name, cues in files.items():
            cut = align.cut(cues, start, 65)
            try:
                found = lan.request(DATA + SERVICE + "/", rate, sound, cut, running)
                answer = found["transform"]["offset_ms"] if found else "no match"
            except Exception as e:  # noqa: BLE001 - the sound is still useful
                answer = "failed " + safe_text(e)
            emit(
                place=start,
                file=name,
                cues=len(cut),
                rate=rate,
                read_seconds=seconds,
                answer=answer,
            )


def speed():
    sys.path.insert(0, ADDONS + SERVICE)
    import audio_reader

    url = video_address()
    if not start_video(url):
        return
    began, total = time.monotonic(), player.getTotalTime()
    every, last = float(args.get("every", 4)), float(args.get("last", 60))
    size, due = None, 1.0
    while due <= last and running():
        monitor.waitForAbort(max(0.01, began + due - time.monotonic()))
        if not player.isPlayingVideo():
            break
        at, busy = time.monotonic(), time.thread_time()
        row = {
            "at": round(at - began, 1),
            "cache": xbmc.getInfoLabel("Player.CacheLevel"),
        }
        try:
            fraction = min(0.95, (player.getTime() + 70) / total)
            found = audio_reader.probe_speed(url, fraction, running, size)
            size, row["mib_per_second"] = found.size, round(found.speed / MIB, 2)
        except Exception as e:  # noqa: BLE001 - a failed test is a result
            row["failed"] = safe_text(e)
        took = time.monotonic() - at
        emit(
            took=round(took, 2),
            cpu=round((time.thread_time() - busy) / took, 2),
            caching=xbmc.getCondVisibility("Player.Caching"),
            cache_after=xbmc.getInfoLabel("Player.CacheLevel"),
            **row,
        )
        while began + due < time.monotonic():
            due += every


def reading():
    properties = ["speed", "subtitleenabled", "currentsubtitle"]
    data = rpc("Player.GetProperties", playerid=1, properties=properties) or {}
    subtitle = data.get("currentsubtitle") or {}
    try:
        position = round(player.getTime(), 2)
    except RuntimeError:  # the video is closing
        position = None
    return {
        "t": round(time.time(), 2),
        "position": position,
        "speed": data.get("speed"),
        "caching": bool(xbmc.getCondVisibility("Player.Caching")),
        "cache": xbmc.getInfoLabel("Player.CacheLevel"),
        "subtitle": subtitle.get("index"),
        "language": subtitle.get("language"),
        "enabled": data.get("subtitleenabled"),
    }


def record():
    """Readings from now on, or from the start of a video, until it ends."""
    end = time.monotonic() + float(args.get("seconds", 120))
    seen = False
    while time.monotonic() < end and running():
        if player.isPlayingVideo():
            seen = True
            with open(OUT + "readings_{}.jsonl".format(args.get("tag", "")), "a") as f:
                f.write(json.dumps(reading()) + "\n")
        elif seen:
            break
        monitor.waitForAbort(float(args.get("every", 1)))


def load_subtitles():
    """Give Kodi and the add-on a file the way the provider does."""
    name = args["sub"]  # NAME.LANGUAGE.EXTENSION
    _, language, kind = name.rsplit(".", 2)
    with open(OUT + name, "rb") as f:
        content = f.read()
    target = f"{OUT}probe_{int(time.time())}.{language}.{kind}"
    # Kodi does not see a file that Python's open() creates in a folder it has listed.
    with xbmcvfs.File(target, "w") as f:
        f.write(bytearray(content))
    if os.path.getsize(target) != len(content):
        raise Refused("copy not written")
    home_window.setProperty(DOWNLOAD, target)
    home_window.setProperty(DOWNLOAD_FOR, player.getPlayingFile())
    player.setSubtitles(target)
    emit(loaded=True, position=round(player.getTime(), 1))


def clear():
    for key in PROPERTIES:
        home_window.clearProperty(key)
    emit(cleared=True)


def start_video(url):
    if player.isPlaying():
        raise Refused("something already plays")
    clear()
    if args.get("audio_only") == "1":
        home_window.setProperty(AUDIO_ONLY, "1")
    # Not play(url). For an address without a known file type it selects a playlist and
    # leaves it empty. The next start with a ListItem, also by another add-on, reads the
    # current entry without a check (TMSG_MEDIA_PLAY in xbmc/PlayListPlayer.cpp), and
    # Kodi crashes. A playlist with one entry starts through TMSG_PLAYLISTPLAYER_PLAY,
    # which checks the size, and its current entry exists while the film plays.
    monitor.waitForAbort(1)  # a stop just before this still resets the playlist
    playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
    playlist.clear()
    playlist.add(url)
    player.play(playlist)
    end = time.monotonic() + 60
    while time.monotonic() < end and running():
        if player.isPlayingVideo() and player.getTime() > 0:
            save("playing.json", {"url": url})
            emit(started=True, total=round(player.getTotalTime()))
            return True
        monitor.waitForAbort(0.1)
    emit(started=False)
    return False


def step():
    if not start_video(video_address()):
        return
    if "audio" in args:
        monitor.waitForAbort(2)
        rpc("Player.SetAudioStream", playerid=1, stream=int(args["audio"]))
    if "seek" in args:
        monitor.waitForAbort(1)
        player.seekTime(float(args["seek"]))
    if "sub" in args:
        monitor.waitForAbort(float(args.get("delay", 4)))
        load_subtitles()
    record()


def cleanup():
    clear()
    shutil.rmtree(OUT)
    shutil.rmtree(ADDONS + ID)


def safe_text(error):
    """The name of an error. Its text can hold a host, a path or a file name.

    Only errors of this helper and the Failure of the add-on have fixed words.
    """
    kind = type(error)
    fixed = kind is Refused or (kind.__module__, kind.__name__) == ("status", "Failure")
    return f"{kind.__name__} {error}" if fixed else kind.__name__


MODES = {
    "provider": provider,
    "playing": playing,
    "index": index,
    "places": places,
    "speed": speed,
    "step": step,
    "load": load_subtitles,
    "record": record,
    "clear": clear,
    "cleanup": cleanup,
}

if __name__ == "__main__":
    mode = args.get("mode", "")
    os.makedirs(OUT, exist_ok=True)
    try:
        if mode not in MODES:
            raise Refused("unknown mode")
        MODES[mode]()
        if mode != "cleanup":
            emit(done=mode)
    except Exception as e:  # noqa: BLE001 - the computer reads it from the results
        frames = traceback.extract_tb(e.__traceback__)
        own = [f.lineno for f in frames if f.filename.endswith("default.py")]
        os.makedirs(OUT, exist_ok=True)
        emit(failed=safe_text(e), line=own[-1] if own else None, mode=mode)
