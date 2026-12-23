# Facts about Kodi, the provider and FFmpeg

These facts cost time to find, and the code relies on them. Read the section for the part that you change. "The provider" is the Kodi add-on OpenSubtitles.com.

Most facts name their evidence. Without a mark, the code of this repository shows it:

- **[device]** seen on a 32-bit Chromecast with Android and Kodi 22 beta, unless the line names another system
- **[source]** read in the code of Kodi, the provider or FFmpeg, not tried on a device
- **[test]** seen in tests on a computer with made-up data

A fact holds for the version where it was found. Check it again before you build something new on it.

## The provider

- **It tells about a download only through two properties of Kodi's window 10000:** `os_com:last_loaded_subtitle` (the file) and `os_com:last_loaded_subtitle_for` (the address of the video). Only version 2 sets them. The stable versions 1.0.90 and 1.0.91 do not. [source] No documentation describes these properties, so any release can change them.
- **The properties stay until Kodi ends.** They can name a download for an earlier video. [source]
- **Automatic downloads** are files `os_auto_<number>….srt` in `special://temp/`. **Downloads by hand** are named `TempSubtitle.<8 hex digits>.<language>.srt` and lie in the provider's own data folder. The language is often a full name, such as `english`, not a code. [device]
- **`auto_download` stays in memory.** A value that another add-on saves works only after a restart of Kodi. [device]
- **`account_details` can show an old number of downloads left.** Only the connection test in the provider's settings updates it. [device]
- **Version 2 loads one file for each preferred subtitle language** at each start of a video. [device]

## Loading and selecting subtitles

- **Python can read a file that Kodi cannot see.** Kodi's file functions returned 0 bytes for a complete download in `special://temp/`, and the track stayed empty. [device] The likely reason: a file from Python's `open()` stays invisible in a folder that Kodi has already listed, until Kodi lists it again. [source] So write files for Kodi with `xbmcvfs.File(path, "w")`.
- **A new track in the list proves nothing.** `Player.setSubtitles` with a temporary file made a track that Kodi could not open. This order worked: write the file into the add-on's data folder, read it back through `xbmcvfs`, call `Player.AddSubtitle`, and `Player.SetSubtitle` only if Kodi has not selected the new track by itself, then check the active index. [device] A later `SetSubtitle` could undo a choice of the viewer. An index of -1 is never a success.
- **Kodi keeps the reported subtitle index for 1 second.** [source] A track that Kodi could not open first reads as selected, then as `{}`. Trust only a reading that was asked for more than 1 second after the selection. The fake Kodi in the tests does the same. Without that, code passes the tests and fails on a device.
- **Kodi takes track names apart.** It drops the last part of a file name that it knows as a language: `x.pt-br.srt` becomes the track `x pt` in Breton. [source] Kodi 22 showed a manual download only as `TempSubtitle (External)`. [device]
- **A second manual download in the same language uses the same track again**, so the track list does not change. [source]
- **An embedded MKV subtitle track can hold images.** Its index then also has times at which a picture disappears, not only starts of lines. [device]
- **A skin can hide dialogs over a full-screen video.** Controls that the add-on adds to the video window 12005 do appear. [device]

## Python inside Kodi

- **Kodi on Android runs Python with `-O`**, which removes every `assert`. Work inside an `assert` never happens. [device]
- **Kodi 21 for Windows has Python 3.8, and Kodi 22 has 3.14.** [source]
- **`player.getTime()` and similar calls can raise an error** while a video closes, also right after `isPlayingVideo()` was true. Kodi logs an `EXCEPTION` line even when the code catches the error. [device]
- **Switching the add-on off during a sample** once ended in a blocked player. [device]
- **A thread that goes on keeps Kodi from quitting**, sometimes for minutes. [device]
- **Kodi can starve Python threads** right after the start of a video. A speed test then showed 0.6 to 5 MiB/s, where the source gave 8 to 10. [device] One low value is therefore no proof of a slow source.
- **Old bytecode can survive an update by hand.** All files in the ZIP are dated 1980, and Python compares only date and size. `device.py install` deletes the bytecode.
- **`xbmc.Player().play(address)` crashed Kodi 22 beta** 20 seconds after a stop. [device] Kodi read an entry of an empty playlist. [source] The test probe therefore plays a playlist with one entry.

## FFmpeg

- **Kodi offers its own FFmpeg to `ctypes`** on Android in `libkodi.so`, and on macOS and Linux in the running program (`CDLL(None)`). The self-test of the add-on passed with 8.1.2 on the Chromecast and with 6.0.1 in Kodi 21.3 on a Mac. [device] Linux was not tried.
- **Kodi for Windows offers none of these functions.** The export tables of 21.3 and 22 RC2 were read. The library of `inputstream.ffmpegdirect` exports only its own functions. [source]
- **Android does not let an app run a program from its data folder.** [source]
- **The memory layout differs between major versions.** `audio_reader.py` has one layout for each version from 6 to 9. The self-test compares it with the real library before the first use, because a wrong layout can crash Kodi.
- **FFmpeg reads everything before the first cluster of an MKV file for each sample**, also embedded fonts. [test] So the data limit needs extra room, or small films with a large header stop.
- **TrueHD has 1,200 frames per second.** Each one costs the device about as much Python work as one frame of AC-3, which is 38 times longer. [test]

## Source and network

- **An address can work only for the player.** The same signed address gave HTTP 403 on another computer. [device] An address also gives access to the film, so it never leaves the device and never goes into the log.
- **Reading at full speed beside the playback can disturb it.** The first version caused several interruptions of the sound. [device] Background samples therefore have a pace and stop when Kodi's buffer falls.
- **Measured with one film of 18.7 Mbit/s:** a sample of 65 seconds took 98 to 200 MiB and 15 to 31 seconds. The analysis on a home server took 2.8 seconds. [device]
- **A TLS connection that the other side closes** can look like an end of file, a reset or a broken pipe, depending on the timing. Code and tests must accept all of them. [test]

## Matching

- **One sample can match under a wrong frame rate.** This happened to 1 to 1.6 % of the samples. No two samples agreed on the same wrong rate. [test]
- **Shows with a laughing audience often give no match**, also with the model of the home server. This is no fault of the reader. [device]
- **OpenSubtitles Sync refuses clips shorter than one minute.** A clip of 28 seconds failed, 65 seconds worked, with the text `Dialogue.` in place of each line. Its public specification is a draft. [device]
- **The home server closes the connection without an answer when it refuses a token.** The add-on can only say that the server gave no result. It cannot say that the pairing is wrong.

## Choices that look like mistakes

Each of these looks easy to improve. Read the reason first.

- **The add-on downloads the picture although it needs only the sound.** Telling FFmpeg to skip the video saved almost no data and made the seek much slower in MKV files whose index lists only the video. [test] An own MKV reader would need about 1,600 requests per sample.
- **Without a usable MKV index, another frame rate needs two samples that agree.** The index gives enough proof alone. One wrong rate damages the timing of the whole film, not only of one scene. More rates to try would also mean more wrong matches.
- **A failed home server never starts an upload by itself.** A fault must not change who receives the sound. Only the viewer's own switch for this case allows it. A server that answers without a match has not failed.
- **There are two ways to read sound**, Kodi's FFmpeg and a program on Windows. Neither works on all platforms, see [FFmpeg](#ffmpeg). The add-on does not bring `ffmpeg.exe`, because that would need own builds, licence texts and security updates.
- **An unknown state of the old add-on counts as "on".** Two add-ons that both change the subtitles are worse than original subtitles.
