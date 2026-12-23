# Magic Subtitles Sync guide

This guide explains the settings, the messages, the home server, the log and the tests. The [README](../README.md) shows how to install the add-on, how it works in short, and which platforms were tested.

- [Requirements](#requirements)
- [Settings](#settings)
- [While you watch](#while-you-watch)
- [Messages](#messages)
- [Limits](#limits)
- [Home server](#home-server)
- [Move from Audio Subtitle Sync](#move-from-audio-subtitle-sync)
- [Read the log](#read-the-log)
- [Turn it off or go back](#turn-it-off-or-go-back)
- [Run the tests and build the ZIP](#run-the-tests-and-build-the-zip)

## Requirements

- **Version 2 of the add-on OpenSubtitles.com**, which is a beta. Only this version tells other add-ons which file it has downloaded.
- **`script.module.requests`** 2.25.1+matrix.1 or later. Kodi normally installs it together with this add-on.
- **A film at a direct HTTP or HTTPS address.** The add-on does not work with files on a local disk or a network share.
- **Text subtitles:** SRT, WebVTT (`.vtt`), ASS or SSA, up to 2 MiB, with 10 to 5000 cues. A cue is one entry of the subtitle file with its start and end. Subtitles that are images do not work.

To read the sound, the add-on also needs:

- a film file of the type MKV, MP4, M4V, WebM or MOV, with this ending in its address, such as `.mkv`
- a source that answers requests for a part of the file (HTTP 206)
- no redirect, DRM, HLS playlist or special Kodi headers in the address
- an FFmpeg that it can use. On Android, Linux and macOS this is the one inside Kodi, major version 6 to 9. On Windows you install it.

### FFmpeg on Windows

Kodi for Windows does not offer its FFmpeg to add-ons, so the sound analysis needs a separate program. This is also true with a home server and with the cloud. Without the program, only the comparison with the MKV index works.

1. Install FFmpeg, for example with `winget install Gyan.FFmpeg.Essentials`. Then restart Kodi, because it sees a changed `PATH` only after a restart.
2. If the add-on still asks for FFmpeg, select `ffmpeg.exe` in the setting **FFmpeg program (Windows only)**.

The add-on tries this setting first, then the folders in `PATH`. When `ffmpeg.exe` needs more than 5 seconds to answer, for example during a virus scan, it counts as missing for this film. The next film checks again.

## Settings

Open **Add-ons → My add-ons → Services → Magic Subtitles Sync → Configure → Synchronization**.

| Setting | Default | What it does |
|---|---|---|
| **Allow 65-second audio uploads to OpenSubtitles** | off | Allows the cloud when there is no home server |
| **Server IPv4 address** | empty | Private address of the home server. Empty: the paired address |
| **Service port (default 9473)** | empty | Only for your own port forwarding inside the home network |
| **Pair or replace server** | | Starts the [pairing](#pair-kodi-with-the-server) |
| **Use the cloud when the home server fails** | off | Allows the cloud for a sample that the home server failed to analyze |
| **Show sync confirmation** | on | Shows the green badges and the panel after a large correction |
| **FFmpeg program (Windows only)** | empty | Path of `ffmpeg.exe` |

### Which way is used

1. **MKV index.** Many MKV files list the times of their embedded subtitles. Once your subtitles have matched these times, no more sound is uploaded for them. If the index cannot be read at first, samples can start before that, also in the cloud if you allow it. A paired home server can still refine the result.
2. **Home server**, when Kodi is paired or a server field is filled in. This is also true when the pairing file or a field is invalid. The add-on then asks you to pair again.
3. **Cloud** (OpenSubtitles Sync), only with the switch for your case.
4. **This device.** It compares the loudness of the sound with the subtitle times. Music and effects can disturb this.

**When the home server fails**, a message appears. With **Use the cloud when the home server fails** on, the cloud analyzes the same sample. If the switch is off or the cloud fails too, this device does it. There are two exceptions:

- A server that answers without a match has not failed. No upload follows.
- Subtitles that are timed from the MKV index stay as they are.

Only one of the two cloud switches counts at a time. With a pairing or a filled server field, only **Use the cloud when the home server fails** counts. Without them, only **Allow 65-second audio uploads to OpenSubtitles** counts. If Kodi cannot read a switch, it counts as off.

### What the cloud receives

The add-on sends these to `sync.opensubtitles.com`:

- a mono WAV clip of 65 seconds with the sound of the film, so the dialogue is audible
- the cue times of this clip, with the text `Dialogue.` in place of each line

The address of the film, its title and the real subtitle text stay on the device. According to the [specification of OpenSubtitles Sync](https://sync.opensubtitles.com/v1/spec), results are deleted one hour after a job ends. Turning a switch off stops further uploads. It cannot take back one that has started.

The service allows 30 jobs per hour for one internet address, so other devices in your home share this limit. The add-on keeps some jobs in reserve for the start of a film, for seeks and for the check of large changes. When the limit is used up or the service has problems, this device analyzes the samples. The file `sync-quota.json` in the add-on's data folder keeps only counters and times.

## While you watch

1. Select the soundtrack. Download subtitles with OpenSubtitles.com, by hand or automatically, and turn them on. Leave Kodi's subtitle delay at zero.
2. The add-on first tries the MKV index, up to four times. A usable index can give a different shift for each scene at once.
3. Without a usable index, it listens to samples of 65 seconds. At the start, or after a seek to an unchecked place, it can pause the film for at most 60 seconds. **Press Play to skip the pause.**
4. Later samples run in the background, normally every 155 seconds of film, or every 210 seconds in the cloud. They reach up to 330 seconds ahead.
5. A change of more than 2 seconds needs a second sample from another place that agrees. Until then the subtitles do not change. A smaller change also waits when it contradicts better evidence, such as the MKV index. Times from the index itself apply at once.

The add-on corrects a copy. The downloaded original stays in Kodi's subtitle menu.

**Your choice comes first.** When you select other subtitles, turn them off or set a delay, the corrections for this download end. When you change the soundtrack, the measurements start again.

### When there is no pause

The add-on first measures the speed of the source. It does not pause the film when:

- the size or the length of the film is unknown
- the sample would not arrive in time
- there is too little dialogue nearby, or the place is already checked
- too much time has passed since the start or the seek: 25 seconds of film, or 40 when no speed test was good enough
- an earlier pause for these subtitles measured nothing, or a failure message has appeared. When the film or its source was the cause, this holds for the whole film

If the sample turns out too slow during a pause, the film goes on at once.

### Another frame rate

The add-on corrects subtitles that were made for 23.976, 24 or 25 frames per second. With a usable MKV index it does so at once. Without one, two separate samples must show the same difference of about 4 %. Until two samples agree, the subtitles keep their speed. If none confirms the difference, a message can appear. The small difference between 23.976 and 24 is corrected in steps.

### Subtitles that Kodi did not load

Sometimes Kodi lists downloaded subtitles but shows nothing. The add-on then selects them again, and after that loads a copy, up to two times. When you turn the subtitles off, select others or set a delay, the repair ends.

## Messages

All texts follow the language of Kodi: English, Polish, German, Spanish, French, Italian, Portuguese (Brazil) or Dutch. With any other language they are in English. Videos shorter than two minutes show no badges and no messages.

### Signs of success

| On the screen | Meaning |
|---|---|
| Green badge **Subtitles in sync**, 3 s | The first reliable result needed no change. This is true for the checked place, not for the whole film |
| Green badge **Subtitles corrected by +0.4 s**, 3 s | The corrected copy is active. Plus means later subtitles |
| Green badge **Subtitles corrected**, 3 s | The same, when the shift at this place rounds to 0.0 s |
| Panel **Subtitles moved by +2.7 s**, 3 s | Replaces the badge when the subtitles moved by 2 seconds or more |

**Show sync confirmation** turns these off. The first success after a failure message always appears.

### The waiting panel

During a pause, a panel with the title **Subtitle synchronization** shows the stage and the time, for example **12 s  •  Press Play to skip**. The stages are:

- **Reading a piece of the audio**
- **Comparing speech with the subtitles**
- **Comparing in the OpenSubtitles cloud**
- **Checking the result once more**
- **Loading the corrected subtitles**

### Failure messages

A failure message stays for 12 seconds. It gives the reason, and then one of these:

| Second part | Meaning |
|---|---|
| **Alignment does not work right now. The add-on keeps trying in the background. A green badge at the top right will show when it succeeds.** | Nothing is corrected yet |
| **The subtitles keep their current timing for now. The add-on keeps trying in the background. A green badge at the top right will show when it succeeds.** | An earlier result stays active |
| **Alignment will not work for these subtitles.** | Other subtitles can work |
| **Alignment will not work for this video.** | Another source can work |
| **The subtitles keep their current timing. The add-on cannot check them any further.** | An earlier result stays active until the end |

| Reason | What happened | What you can do |
|---|---|---|
| **Kodi could not load the subtitles.** | The repair did not help, the subtitles were not active after 30 s of playback, or the file is empty or gone | Select the subtitles again, or download others |
| **The add-on cannot use this subtitle file.** | Wrong format, size or number of cues | Download other text subtitles |
| **Kodi could not load the corrected subtitles.** | Kodi refused the corrected copy three times | Keep the present subtitles, or download others |
| **The connection is too slow for this video.** | Samples do not arrive in time, or Kodi's buffer stays too low | Choose a source with a lower bitrate |
| **The connection to the video source was interrupted.** | Several readings broke off | Wait. If it comes again, change the source |
| **The video source does not let the add-on read the sound.** | The address, the format or the server rules it out. This also appears for local files | Choose another source |
| **The add-on does not support this version of Kodi yet.** | Kodi does not offer its FFmpeg, it is not version 6 to 9, or it failed the add-on's test. The MKV index still works | Update the add-on when a new version supports your Kodi |
| **Sound analysis on Windows needs FFmpeg. Install it or select ffmpeg.exe in the add-on settings.** | `ffmpeg.exe` was not found or did not answer. The MKV index still works | See [FFmpeg on Windows](#ffmpeg-on-windows) |
| **The home server cannot be reached.** | The server is off, or a firewall blocks it | Check the server, its address and port 9473 |
| **The home server did not return a result.** | The server ended the connection or answered wrongly or too late. A refused token looks like this too | Check the log of the server, then the pairing |
| **Pair the home server again in the add-on settings.** | The certificate has expired or does not match, or the pairing file or a server field is invalid | Check the clocks and the server fields, then pair again |
| **The OpenSubtitles cloud quota is used up, or nearly.** | Only the reserve is left | Nothing. This device analyzes the samples. The limit normally recovers within an hour |
| **No reliable match between speech and subtitles was found.** | A pause or three background samples in a row without a match, a frame rate that was not confirmed, subtitles with too few cues, or a film without sound | Check that the subtitles are complete and belong to this version of the film |
| **The subtitles may be from another version of the film. You can choose another file.** | Samples at four places did not match, and nothing matched before. In a short film two or three places are enough | Download subtitles for your version. If the present ones are right, do nothing |
| **The sound analysis took too long.** | The device was too slow, not the connection | Wait for the next attempts. With a TrueHD soundtrack, select another one |
| **Kodi did not continue playback after the pause. Press Play.** | Kodi did not react | Press Play |
| **The add-on ran into an unexpected problem.** | An error in the add-on or in the decoder | Look into the [log](#read-the-log), select another soundtrack or start the film again |

Each reason appears once for a subtitle file, or once for a film when the film or its source is the cause. Two reasons concern the whole device and come more rarely:

- The unsupported version of Kodi appears once for each version of the add-on and of Kodi.
- The missing FFmpeg on Windows appears once per start of Kodi.

### Messages about other add-ons

| Message | When | What to do |
|---|---|---|
| **The old add-on Audio Subtitle Sync is still on. Switch it off and restart Kodi. Until then, Magic Subtitles Sync does not correct any subtitles.** | Once per start of Kodi, during a film | See [Move from Audio Subtitle Sync](#move-from-audio-subtitle-sync) |
| **Magic Subtitles Sync needs version 2 of the add-on OpenSubtitles.com. Without it, this add-on does not notice downloaded subtitles. The README of Magic Subtitles Sync says where to get it.** | The provider is missing or older than 2.0.0. It appears about 30 s after the start of a film, once for each installed version | Install version 2. The [README](../README.md) says where to get it |

A version 2 that is installed but switched off gives no message. If nothing happens after a download, check that OpenSubtitles.com is enabled.

## Limits

- **Large shifts:** the add-on finds a shift of up to about 8 seconds, with the MKV index and with sound. For a larger one, choose other subtitles.
- **Data:** a sample reads 65 seconds of the film together with its picture. For one film with 18.7 Mbit/s this was 98 to 200 MiB in 15 to 31 seconds. Without a usable MKV index, samples go on through the whole film. For two hours at 19 Mbit/s this is about 6.7 GiB, some 40 % on top of the film (calculated, not measured).
- **High bitrates:** with a source that delivers about 10 MiB/s, a pause is long enough up to about 26 Mbit/s. At this bitrate only one sample fits, so a change of more than 2 seconds waits for a background sample.
- **Little dialogue:** a sample needs 10 to 512 cues. Silence, music or few lines can prevent a match.
- **TrueHD** is slow to decode. The add-on reads an AC-3 or E-AC-3 track of the same film instead when it surely has the same speech. What you hear does not change. On Windows the add-on always reads the selected track.
- **Between two shifts**, the exact place of the change is an estimate. It can be a little early or late.

## Home server

The server is optional. It finds speech with a small neural network. That is more reliable than comparing loudness, as the device does. It does not replace FFmpeg on the device.

The server receives a token, mono sound and the cue times over TLS. It never receives the address of the film or the subtitle text. It handles one sample at a time in memory, and stores and logs neither sound nor requests.

**Use it only in a home network that you trust.** Never forward its ports to the internet.

| Port | Use | Allow it |
|---|---|---|
| TCP 9473 | Analysis | From the player only |
| TCP 9474 | Pairing | From the player only, and only while you pair |

Give the server a fixed private IPv4 address, for example with a reservation in your router. Keep the clocks of the server and the player right, because the certificate has dates.

### With Docker

You need Python 3.10 or later and Docker Compose version 2 or later on the server. Get the files of this repository and run the commands in its folder. Replace the example with the address of the server in your home network:

```sh
python3 subsync-server/start.py 192.168.1.50
docker compose ps
```

`start.py` builds and starts one container. Check that both ports show your address. `docker compose up` alone does not work, because it does not know the address. Docker can bypass the firewall of the system, so use rules that also apply to Docker.

The volume `identity` holds the private key, the certificate and the token. Protect it like a password.

### Without Docker

You need a Debian 12 system with systemd, for example a small virtual machine or an unprivileged container. It must have exactly one private IPv4 address, so do not use a system that also runs Docker. It needs Python 3.11 with the `venv` module, OpenSSL 3, CA certificates and `unzip`.

Copy the folder `subsync-server/` to the server over an encrypted connection. Run these commands as root in the copied folder:

```sh
set -eu
useradd --system --user-group --no-create-home --shell /usr/sbin/nologin subsync
install -d -o root -g subsync -m 0750 /opt/subsync
install -o root -g subsync -m 0640 LICENSE server.py pair_server.py engine.py requirements.txt /opt/subsync/
install -o root -g root -m 0644 subsync.service /etc/systemd/system/
cd /opt/subsync
umask 022
python3.11 -m venv venv
venv/bin/python -m pip install -r requirements.txt
venv/bin/python -m pip download --only-binary=:all: --no-deps silero-vad==6.3
unzip -p silero_vad-6.3-*.whl '*/silero_vad_16k_op15.onnx' > vad.onnx
unzip -p silero_vad-6.3-*.whl '*/licenses/LICENSE' > vad-LICENSE.txt
echo '59892301a48e373121ff29ef512598b4e5ff7ebba1a461e05d490fb3c21b354b  vad.onnx' | sha256sum -c -
```

If the last command does not say `OK`, stop here. Otherwise create the key, the certificate and the token in the same folder. Replace the address in the third line:

```sh
set -eu
umask 077
IP='192.168.1.50'
openssl req -x509 -newkey rsa:3072 -noenc -days 365 -sha256 \
  -keyout server.key -out server.pem -subj '/CN=subsync.home.arpa' \
  -addext "subjectAltName=DNS:subsync.home.arpa,IP:$IP" \
  -addext 'basicConstraints=critical,CA:FALSE' -addext 'extendedKeyUsage=serverAuth'
openssl rand -hex 32 > token
chown root:subsync server.key server.pem token vad.onnx
chmod 0640 server.key server.pem token vad.onnx
systemctl daemon-reload
systemctl enable --now subsync.service
systemctl is-enabled subsync.service
systemctl is-active subsync.service
ss -ltn 'sport = :9473'
```

The last three commands should show `enabled`, `active` and one line with your address. Run them again after a restart of the system. If the service does not start, read `journalctl -u subsync.service -b`. Then check the address, the rights of the files and the Python environment.

### Pair Kodi with the server

1. Allow TCP 9474 from the player.
2. In the settings of the add-on, enter the **Server IPv4 address** and save with **OK**. Leave the port empty.
3. Start the pairing tool in a terminal of the server:
   - with Docker: `docker compose exec speech python pair_server.py`
   - without Docker, as root: `cd /opt/subsync && runuser -u subsync -- ./venv/bin/python pair_server.py`
4. Open the settings of the add-on again and select **Pair or replace server**. You have two minutes from the start of the tool for this and the next two steps.
5. The terminal now shows five digits. Type them in Kodi at **Enter the five digits on the server**, also zeros at the start.
6. **Only when Kodi says "Code matches. Press Enter on the server now."**, press Enter in the terminal. Otherwise press Ctrl+C.
7. Wait for **Home server paired.** Then close TCP 9474 again.

Each start of the pairing tool accepts one connection. To try again, start it again. After an error or a cancellation, the old pairing file stays as it was. If you changed the server fields, empty them to use the old pairing again. Each Kodi profile needs its own pairing.

| Message in Kodi | What to do |
|---|---|
| **Save a private IPv4 address and a port from 1 to 65535 or leave the port blank.** | Correct the fields, save them and try again |
| **Pairing failed. Check the address, ports, certificate and code. Restart pair_server.py to retry.** | Check these points. Do not try again and again when you see no reason for the failure |
| **The pairing tool on the server is out of date. Copy the current pair_server.py to the server, start it and try again.** | [Update the server](#update-the-server). The message also appears when the tool ends right after the connection |

When the add-on is the older part, the terminal says so after about 5 seconds, and the server sends no token.

**What the code protects.** The digits depend on this one connection and on random values that both sides fix before they show them. Somebody who relays the connection has one chance in 100,000 per attempt. This works only when you read the digits from your own terminal and press Enter only after Kodi reports a match. It does not help against a server or player that somebody else already controls.

Kodi stores the pairing in `lan.json` in the data folder of the add-on. **Protect this file like a password.** On Windows only your user account protects it.

### Update the server

A new pairing needs a `pair_server.py` from this repository, or from version 0.4.3 or later of the old add-on. An existing pairing goes on without an update.

- **With Docker:** update the files in the same folder and run `start.py` again with the same address. This keeps the volume `identity`. A file that you only copy into the running container is lost at the next build.
- **Without Docker:** as root, run `install -o root -g subsync -m 0640 pair_server.py /opt/subsync/` in the folder with the new file. The service needs no restart.

### Renew the certificate or change the address

The certificate is valid for one year and only for one address.

- **With Docker:** stop the old project with `docker compose down`, without `-v`, so that its volume stays. Copy the repository to a folder with another name and run `start.py` there. The new name gives a new volume with a new key.
- **Without Docker:** stop the service and keep a copy of `server.key`, `server.pem` and `token` in a protected folder. Create new ones as in the installation, with the same owner and rights. Then run `systemctl restart subsync.service`.

Afterwards pair again in each Kodi profile.

### The model and its licence

The server uses the speech model of [Silero VAD](https://github.com/snakers4/silero-vad) 6.3, which is under the MIT licence. The model is not part of this repository. Both installations download it from PyPI and check its SHA-256 sum. Its licence text stays next to it: in `/app/notices` with Docker, in `/opt/subsync/vad-LICENSE.txt` without. Keep this text when you pass on the server together with the model.

The server itself is under AGPL-3.0-or-later, see [its licence](../subsync-server/LICENSE).

## Move from Audio Subtitle Sync

Up to version 0.5.0 the add-on had the name Audio Subtitle Sync and the ID `service.audio.subsync`. Kodi treats Magic Subtitles Sync as another add-on, so it does not take over settings or the pairing.

1. Switch off Audio Subtitle Sync. While it is on, Magic Subtitles Sync changes nothing.
2. Install Magic Subtitles Sync and set its settings again.
3. If you have a home server, [pair it again](#pair-kodi-with-the-server). The server needs no new installation.
4. Restart Kodi. Remove the old add-on when the new one works.

## Read the log

The add-on writes lines with `OS-AUTO:` into `kodi.log`. These lines hold no addresses, titles or subtitle text. **Other lines of Kodi can hold them, so never publish the whole log.** A `?` means an unknown value.

| Line | Meaning |
|---|---|
| `started <version> build <hash>` | The running version, and a short hash of its files |
| `old add-on enabled`, `unknown` or `off` | State of Audio Subtitle Sync, when it changes. The add-on works only with `off` |
| `provider missing` or `provider <version>` | OpenSubtitles.com is missing or too old |
| `film …` | Size, length, bitrate, file type, sound and frame rate |
| `decoder ffmpeg <version> self-test passed <s> s` or `failed <step> <s> s` | Test of FFmpeg before the first use. On Windows the step is `not found`, `program start`, `program version` or `program silent` |
| `attached cues …` | The add-on has recognized the subtitles |
| `not attached <cause>` | It has not, or not yet. `waiting` and `paused` can still change. `empty file`: the provider wrote nothing. `earlier playback`: the download belongs to an earlier start |
| `download deleted` | The provider removed the file. The add-on goes on with the content that it has read |
| `recovery relist …`, `recovery copy attempt …`, `recovery ended <result>` | Repair of subtitles that Kodi did not load. `original` and `copy` are good results |
| `index segments …`, `index failed …`, `ratio search …` | Result of the MKV index and of the search for another frame rate |
| `index error ms …` | Remaining difference from the index at the start, the middle and the end |
| `speed test <n> MiB/s connect <s> s read <n> MiB in <s> s cache min <n> cpu <n> since start or seek <s> s`, `speed test failed …` | Speed of the source. `cache min` is the lowest buffer in % |
| `hold start …`, `hold skipped <cause>`, `hold ended <result> <s> s` | A pause, or why there is none |
| `sample at …`, `sample read …`, `sample failed …`, `sample skipped too slow` | Place, data and time of a sample, or the step and cause of its failure. `source` and `decoder` give the seconds of waiting for each |
| `second sample later …` | The second sample does not fit into the pause and follows in the background |
| `cloud paused <s> s` | A long break of the cloud. This device analyzes the samples meanwhile |
| `fallback after …` | A failure, after which another way or a second try took over |
| `matched ms <n> in force <n> paired`, `cloud` or `energy` | Result of the home server, the cloud or this device. A positive value means later subtitles |
| `no reliable match …` | The analysis worked but found nothing certain |
| `confirm waiting`, `confirm agreed`, `confirm dropped` | A result waits for a second sample, was confirmed, or was given up |
| `switch attempt …`, `verified track …`, `switch failed …` | Change to a corrected copy. Only `verified track` proves it |
| `seek covered`, `seek rescan` | After a seek: the place is checked already, or it needs a new sample |
| `failure <reason> <scope>`, `session ended <cause>` | A failure, and the end of the work on these subtitles |
| `shown …`, `draw failed …` | Kodi accepted a badge, panel or message, or refused it. `shown label ms 400` is a badge with +0.4 s |
| `error <class> <file>:<line>` | An unexpected error in the add-on |

Where to look first:

- **`not attached`:** check the provider, the selected subtitles, their language and the subtitle delay.
- **`server-unreachable`:** check that the server runs, and the firewall.
- **`server-error`:** check the log of the server.
- **`pairing-again`:** check the date of the certificate and the server fields.
- **`no reliable match`:** try another scene with dialogue.
- **`sample failed cache`:** wait until Kodi has filled its buffer.

## Turn it off or go back

- **For one film:** select the original subtitles in Kodi's menu. Before the first correction they are already selected. Then set a subtitle delay to stop the corrections.
- **Completely:** disable Magic Subtitles Sync in Kodi. This stops all samples. Stop the video first, because switching the add-on off during a sample can block Kodi's player.
- **The server:** run `docker compose stop`, or without Docker `systemctl disable --now subsync.service`.

**Do not delete the pairing file `lan.json` to turn the server off.** Without it and with empty server fields, the add-on works as if you had no server. Then the switch **Allow 65-second audio uploads to OpenSubtitles** decides about the cloud.

## Run the tests and build the ZIP

You need Python 3.9 or later and [uv](https://docs.astral.sh/uv/), which downloads what is missing. Run the commands in the folder of the repository:

```sh
uv run --no-project --with requests==2.32.4 python3 -B scripts/run_test_suites.py
python3 -B scripts/run_test_suites.py --python 3.8
python3 -B scripts/run_test_suites.py --python 3.14
```

The first command runs all offline suites. `uv` adds the package `requests` for it, which the add-on gets from Kodi. The other two run the suites that need only Python, on the oldest and the newest supported version. Two suites also read a generated film with a real FFmpeg. Without FFmpeg on the computer, they skip this part. To see whether they did, run `test_subsync_ffmpeg.py` or `test_subsync_program.py` alone, because the runner shows only the output of failed suites.

The tests use made-up data. They do not prove that the add-on works on your device. [live-tests.md](live-tests.md) describes the check on a real one.

Build the ZIP and check it:

```sh
python3 -B scripts/package_magic_subsync.py
python3 -B scripts/test_subsync_package.py --archive releases/service.magic.subsync-0.6.0.zip
```

The first command never replaces a ZIP. Move an old one away first.
