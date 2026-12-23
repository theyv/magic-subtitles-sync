# Live tests of Magic Subtitles Sync

The tests with synthetic data cannot show how a real device behaves. This guide checks one build of the add-on on an Android device with Kodi, such as a Chromecast or an Android TV. It takes an evening, and nobody else can use the device meanwhile. "The provider" is the add-on OpenSubtitles.com, version 2.

First run all suites as in the [guide](guide.md#run-the-tests-and-build-the-zip), and then the random films. They cost nothing and find most errors:

```sh
python3 -B scripts/test_subsync_random_films.py
python3 -B scripts/test_subsync_random_films.py --films 2000 --seed 5000
```

A failure names its seed. `--films 1 --seed <seed> --log` repeats that film with its whole log. For a change in shared player logic, run a few thousand films with new seeds.

## Tools

The tools are in `scripts/subsync_live/`. Each one explains itself with `--help`. They need Python 3.9 or later.

| File | Use |
|---|---|
| `device.py` | Status, installation, restart, screenshots, log, single calls to Kodi |
| `step.py` | Runs one step or follows a normal start, and collects the evidence |
| `make_subtitles.py` | Makes test subtitles with a known error |
| `match_sound.py` | Shows what the speech matcher finds in saved sound |
| `script.subsync.probe/` | Temporary add-on that plays a video and loads a file the way the provider does. Never part of the ZIP |

**`device.py` needs an Android device**, because it works through `adb`, and `step.py` uses `device.py`. There are no such tools for Kodi on Linux, macOS or Windows. The probe itself is a normal Kodi add-on.

You need `adb` from Google's Android platform tools, debugging access to the device, and Kodi's web server with remote control over HTTP. Keep both inside your own network. Set the values for the session. Read the password in, so that it does not stay in the shell history:

```sh
export SUBSYNC_ADB=<path of adb>
export SUBSYNC_DEVICE=<ADB address, host:port>
export SUBSYNC_KODI_URL=http://<host>:<port>
export SUBSYNC_KODI_USER=<user, if there is one>
read -rs SUBSYNC_KODI_PASSWORD && export SUBSYNC_KODI_PASSWORD
```

Use one version of adb only. A second version restarts the adb server and can lose the connection.

## Preparation and safety

1. **Ask whether the device is free.** `device.py status` must say that nothing plays. If a video or a key press appears that is not yours, stop at once.
2. **Back up Kodi's data folder** to the computer and check that the backup is not empty. It is normally `/sdcard/Android/data/org.xbmc.kodi/files/.kodi`, and `adb pull` copies it. It holds passwords, so protect the copy. For another folder, set `SUBSYNC_KODI_HOME`.
3. **Keep the screen off.** Turn off HDMI-CEC on the device for the test, because waking the device can switch the screen on. While it is on, the tools refuse every command that starts Kodi or a video, before they stop anything.
4. **Note what you will restore:** HDMI-CEC, sleep timer, volume, mute, the provider's `auto_download`, the preferred subtitle languages, and the watched state and resume point of each video.
5. **Mute Kodi**, not the device: `device.py mute`. Kodi forgets this at each restart. `device.py` mutes again after its own restarts.
6. **Check the free space** (`status`) and keep at least 100 MB.
7. **Choose videos that nobody is following.** A source add-on can report playback to a tracking service. Stay below 75 % of the running time.
8. **Make a folder for the evidence outside Git.** Screenshots, whole logs, saved sound, `playing.json` and answers of `device.py rpc` hold titles or addresses. `log.txt` and the other output show only the class of an error, not its text: the text is in the whole log (`device.py save-log`). Call the videos V1, V2 and so on in every report.

### Install the build

```sh
python3 -B scripts/package_magic_subsync.py
python3 -B scripts/test_subsync_package.py --archive releases/<ZIP>
python3 -B scripts/subsync_live/device.py install releases/<ZIP>
python3 -B scripts/subsync_live/device.py install-probe
python3 -B scripts/subsync_live/device.py log
```

`install` stops Kodi, copies the files, removes old bytecode, compares every file and starts Kodi again. The pairing stays. If the old add-on Audio Subtitle Sync is on the device, switch it off, or the new one corrects nothing. The package tool never replaces a ZIP: move the old one away first.

**Expected:** one line `started <version> build <hash>` and no `error` line. This hash names the build in all evidence.

### Turn off automatic downloads for stage A

The provider would replace the subtitles of the probe and use up the daily downloads.

```sh
python3 -B scripts/subsync_live/device.py probe mode=provider set=false
python3 -B scripts/subsync_live/device.py restart
python3 -B scripts/subsync_live/device.py probe mode=provider
```

**The restart is necessary.** The provider keeps the setting in memory. The last command also shows the remaining downloads. The provider updates that number only when you use its connection test.

### Videos and subtitles for the probe

- Write the direct addresses of the test videos as a JSON list into `videos.json`. Or start a video the normal way and run `probe mode=playing`: later steps without `video=` use that address. Addresses can expire.
- Take subtitles that fit the video, and make the test files from them:

```sh
cd scripts/subsync_live
python3 -B make_subtitles.py fits.en.srt early3.en.srt --move -3000
python3 -B make_subtitles.py fits.en.srt early1.en.srt --move -1000
python3 -B make_subtitles.py fits.en.srt rate.en.srt --ratio 25/23.976
python3 -B make_subtitles.py fits.en.srt utf16.en.srt --utf16
python3 -B device.py push videos.json fits.en.srt early3.en.srt early1.en.srt rate.en.srt utf16.en.srt
```

## Stage A: single functions, without downloads

Use a film above 15 Mbit/s with multichannel sound and a usable MKV index (`probe mode=index`). `audio_only=1` makes the add-on ignore the index. Example for A2:

```sh
python3 -B step.py <evidence>/a2 --until 'verified track' --after 15 --stop \
  video=0 sub=early3.en.srt audio_only=1
```

| Step | What | Expected |
|---|---|---|
| A1 | Start screen, no video | The start line, no `error` |
| A2 | `early3`, `audio_only=1` | Before the first sample after a start of Kodi: `decoder ffmpeg … self-test passed`. Then `hold start`, `sample read`, `matched ms`, `confirm agreed`, `verified track`. The confirmation can come after `hold ended`; with `second sample later` in the log it always does. A pause of at most 60 s with a panel, then a panel with about +3.0 s |
| A3 | `early1`, with the index | `index segments`, `verified track`, all values of `index error ms` within 500. A green badge with about +1.0 s for 3 s, `shown label ms` with the value, no pause |
| A4 | `rate`, with the index | `ratio search`, `verified track … ratio 1.0427`, `index error ms` within 500. Note the search time |
| A5 | `rate`, `audio_only=1` | `confirm waiting`, then `confirm agreed`, the same ratio. No failure message in between |
| A6 | `fits` | The badge "in sync" once, no `switch attempt` |
| A7 | `utf16` | `failure unsupported file` and one message. The subtitles stay selected |
| A8 | `audio_only=1`, home server stopped | `failure server-unreachable`, one message, analysis goes on, no line with `cloud` while the cloud switch is off. After the server is back, a later sample says `paired` |
| A9 | Play in a hold, pause in a hold, seek in a sample | Playback follows the viewer at once, `cancelled` or `viewer-choice` in the log, no message |

- **A8:** start the server again also when the step fails: `--do 'shown reason_server=2:run:<start command>' --finally-run '<start command>'`. Then check that it runs.
- **A9:** act on a log line, for example `--do 'hold start=5:toggle'` or `--do 'sample at=3:seek:1500'`.
- Repeat A2 with other sound formats that you can get. Codecs with very short frames, such as TrueHD and DTS, have failed before.

## Stage B: one episode the normal way

Turn `auto_download` on again (`set=true`, then restart). Start `step.py`, then the episode the way a viewer does, from the skin:

```sh
python3 -B step.py <evidence>/b1 --follow --expect '<part of the title or file name>' --timeout 900
```

1. Kodi often fails to open the automatic file. **Expected:** `recovery …`, `recovery ended original` or `copy`, `attached cues`, then a badge, a correction or a message.
2. Make a long seek. **Expected:** `seek covered` or `seek rescan`, and playback goes on.
3. Choose other subtitles by hand. **Expected:** a new `attached cues` and a new result.
4. Turn subtitles off and on. **Expected:** after "off" no correction and no message.

## Stage C: the series of eight

Start it only when A and B pass with the same build. Restart Kodi once in the middle. Start all eight videos the normal way, not through the probe: the automatic load is a frequent cause of failures.

Choose the videos first, the riskiest one first. Together they need:

- episodes of at least five series, and at least one film
- at least two file sources
- a bitrate below 5 and one above 15 Mbit/s
- a usable MKV index, and none
- stereo and multichannel sound, and at least two codecs
- an original language other than English, and two subtitle languages
- one video that runs for 30 minutes or longer

The `film …` line shows most of these values. A property that you cannot get is named in the report, and a synthetic test must cover it.

**Count the downloads before you start.** The provider loads one file for each preferred language at every start. Keep each downloaded file and use it with the probe for repeated checks.

## The bar for a release

All of this holds on one device with one build hash:

- [ ] All eight videos end with a badge, a correction or a correct failure message. At least seven end in sync.
- [ ] Every sign in the log is also in a screenshot, and the subtitle text is visible. `step.py` says at the end how many screenshots failed. If one is missing at a sign, repeat the step.
- [ ] The remaining error is at most 0.5 s at three places: `index error ms` with an index, else `matched ms … in force …` of three samples.
- [ ] Each `hold start` has a `hold ended` after at most 60 s, and playback runs afterwards.
- [ ] Subtitles are on, with a valid index, at the end of each video (`readings.jsonl`).
- [ ] No `OS-AUTO: error`, and no `EXCEPTION` or `Traceback` from the add-on.
- [ ] Kodi has the same process number as before (`status`), apart from your own restarts.
- [ ] The position keeps real time during samples: the add-on causes no buffering.
- [ ] The 30-minute video has no further pause after its first match.

A skipped item is not a passed item. After a fix in shared player logic the whole series starts again. After a fix for one codec or one text, repeat the steps that use it.

### When a step fails

Save the evidence before you restart Kodi: it keeps only one old log (`device.py save-log`). Find the first line that differs. If the log does not explain the failure, the missing line is a defect too. Look for the class of problem, not only for this video, and add a synthetic test that fails without the fix.

For `no reliable match`, save the sound at some places and compare it on the computer. `vad.onnx` is the model file of the home server. The first two commands download it:

```sh
uv run --no-project --python 3.12 --with pip python3 -m pip download --only-binary=:all: --no-deps silero-vad==6.3
unzip -p silero_vad-6.3-*.whl '*/silero_vad_16k_op15.onnx' > vad.onnx
python3 -B device.py probe --wait 300 mode=places at=300+900 sub=fits.en.srt
python3 -B device.py pull sound_300.raw <evidence>/sound_300.raw
uv run --no-project --python 3.12 --with numpy==1.26.4 --with onnxruntime==1.22.1 \
  python3 -B match_sound.py --model vad.onnx fits.en.srt 300:<evidence>/sound_300.raw
```

## Afterwards

1. `device.py stop`, then set `auto_download` back and restart.
2. `device.py remove-probe`. It removes the helper, its results and its subtitle files.
3. Restore everything from your list: resume points, watched states, languages, volume, sleep timer and, last, HDMI-CEC. The device can wake when CEC comes back, so check that it sleeps.
4. `device.py log` once more: no `error` line.

## Pitfalls

- **A crash of Kodi with the last log line `Error trying to retrieve an item that's out of range`** comes from the way a video was started, not from Magic Subtitles Sync, which never starts one. Kodi read the current entry of an empty playlist. An earlier version of the probe could prepare this with `xbmc.Player().play(address)`; the probe now plays a playlist with one entry. Install the current probe, restart Kodi and repeat the step. If it happens again, look at the add-on that started the video.
- **Never disable or replace the add-on while a video plays.** This once left the player stuck. Stop the video, confirm it, quit Kodi, then copy.
- **Do not quit Kodi right after its start.** Once it hung in its shutdown for more than 4 minutes, because it was quit about 10 s after the start, while other add-ons were still starting. `device.py` therefore lets Kodi run for a minute before it quits it, so `restart` right after `install-probe` takes longer. Wait as long when you quit Kodi by hand.
- **Old bytecode can run after a copy by hand.** All files of the ZIP have the same date, and Python compares only date and size. Delete `__pycache__` of the add-on while Kodi is stopped.
- **Kodi on Android runs Python without `assert`.** Work inside an `assert` never happens.
- **A file that Python creates with `open()` can stay invisible to Kodi** in a folder that Kodi has listed. Write through `xbmcvfs.File`.
- **Kodi reports a selected subtitle track from a cache of 1 s.** Judge only later readings.
- **The first 30 s after a start are slow.** Kodi is busy, and speed tests show far too low values. Screenshots make it worse, so `step.py` takes none then.
- **A script that leaves a thread behind keeps Kodi from quitting** for minutes.
- **A source add-on can play another file than the chosen one**, while Kodi shows the requested title. `--expect` checks the title and the file name, but compare the length too.
- **`EXCEPTION: Kodi is not playing any media file` can come from any script** while a video closes. The thread number (`T:`) shows which one.
- **An MKV subtitle track can hold images.** Their index times also mark when a line disappears.
- **`grep` on the device does not know `\|`.** Use `grep -E`, or read the log on the computer.
