# Intent: Work with every subtitle add-on for Kodi

## Problem
Magic Subtitles Sync works only with version 2 of the add-on OpenSubtitles.com, which is a beta. Viewers who use its stable version or another subtitle add-on get no correction.

Today the add-on learns of a download in only two ways, and both belong to this one provider:

- It reads the window properties `os_com:last_loaded_subtitle` and `os_com:last_loaded_subtitle_for`. Only version 2 of OpenSubtitles.com sets them. The stable version and all other subtitle add-ons set nothing.
- For files that the viewer picks by hand, it also knows the provider's own folder and file names.

## Goal
The add-on corrects downloaded subtitles whichever subtitle add-on loaded them. It notices a download in a way that does not depend on the provider.

### Success means
- Subtitles from the stable version of OpenSubtitles.com are corrected.
- Subtitles from at least one other subtitle add-on are corrected, without a change in that add-on.
- Version 2 of OpenSubtitles.com works as before, with automatic downloads and with files picked by hand.

## Affected users and systems
- Viewers with any subtitle add-on for Kodi.
- The message that asks for version 2 of OpenSubtitles.com. It is no longer needed then.

## Constraints
- The add-on never corrects subtitles of an earlier video or a file that belongs to another film.
- A failure leaves the original subtitles and the playback as they are.
- The viewer's choice of subtitles comes first.

## Open questions
- What does Kodi itself show about a newly loaded subtitle file, for example its track list or its copies in the temporary folder? Is that enough to find the file and to prove that it belongs to the running video?
