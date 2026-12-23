# Magic Subtitles Sync

A Kodi add-on that corrects the timing of downloaded subtitles during playback, and an optional server for the home network that finds speech.

- `addons/service.magic.subsync/`: the add-on
- `subsync-server/`, `compose.yaml`: the server
- `scripts/`: packaging, test suites and tools for tests on a device
- `.tasks/backlog/`: ideas for later, in the format of the skill [shape-and-execute](https://github.com/theyv/shape-and-execute)

## Commands

Run them in the root of the repository. The tests need [uv](https://docs.astral.sh/uv/).

```sh
uv run --no-project --with requests==2.32.4 python3 -B scripts/run_test_suites.py   # all offline suites
python3 -B scripts/run_test_suites.py --python 3.8    # oldest Python in Kodi
python3 -B scripts/run_test_suites.py --python 3.14   # newest Python in Kodi
python3 -B scripts/test_subsync_random_films.py --films 2000 --seed <new number>
python3 -B scripts/package_magic_subsync.py           # ZIP in releases/, never replaces one
```

- After a change of the add-on, run the suites on all three Python versions.
- After a change of `service.py`, `sampling.py` or `status.py`, also run the random films with a new seed.
- `test_subsync_native.py` measures real speeds. When it fails on a busy computer, run it once more alone before you look for a cause.

## Rules

- **A failure never harms the playback.** The film goes on, and the subtitles stay as they were. `REASONS` in `status.py` decides which failures give a message. Choices of the viewer, single failed samples and a missing MKV index are silent on purpose.
- **The viewer wins.** Never undo a choice of the viewer: other subtitles, subtitles off, a delay, Play or pause.
- **Sound leaves the home only with a switch that the viewer has turned on.** Both switches for uploads stay separate and off by default. An error while reading a switch means "off".
- **The log, the messages and the uploads never hold an address, a title or subtitle text.** Texts of exceptions can hold them, so log only the class.
- **Write the add-on and its tests for Python 3.8 to 3.14.** Do no work inside an `assert`, because Kodi on Android removes it. If you format with `ruff`, use `--target-version py38`, or it writes code that fails on 3.8.
- **Change a text in all 8 language files**, within the limit in the comment above it.
- **Add a new file of the add-on to two lists:** `files` in `scripts/package_magic_subsync.py` and `FILES` in `scripts/test_subsync_package.py`. Otherwise it is missing in the ZIP.
- **Keep the shared parts equal:** the pairing messages and code functions in `pair.py` and `pair_server.py`, and the wire format in `lan.py` and `server.py`. The server is installed without the add-on, so it cannot import them.
- **Start each source file with the licence line of its folder.** `subsync-server/` has AGPL-3.0-or-later, everything else GPL-2.0-or-later.
- **Commit no real data:** no subtitle files from OpenSubtitles, film titles, addresses of videos, names of devices or raw logs.

## Interface to the provider

The add-on learns of a download only from two window properties of the add-on OpenSubtitles.com, version 2: `os_com:last_loaded_subtitle` and `os_com:last_loaded_subtitle_for`. For files picked by hand it also relies on that add-on's folder and file names. **This interface is not documented**, and a release of that add-on can break it. When downloads are no longer noticed, look there first.

## Decisions of the owner

Do not change these without the owner:

- **No "Kodi" in the name of the repository or the add-on.** Kodi's trademark policy forbids it for add-ons and repositories outside the official one.
- **Two licences.** The add-on uses Kodi's libraries, so it has Kodi's licence. The AGPL makes everybody who hosts a changed server publish the changes.
- **No code from other people**, also not from issues or other projects. The owner keeps all rights and can offer another licence. Reports of problems are welcome.

## Documents

- Before you change how the add-on works with Kodi, subtitles, FFmpeg, the provider or the matching, read [docs/kodi-facts.md](docs/kodi-facts.md). It holds facts that the code does not show, and choices that look like mistakes.
- When you change a setting, a message, a log line, a limit or the server, update [docs/guide.md](docs/guide.md). It describes them for viewers.
- Before you test on a real device, read [docs/live-tests.md](docs/live-tests.md). It holds the steps, the safety rules and the bar for a release.
