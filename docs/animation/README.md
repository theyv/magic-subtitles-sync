# Source of the animation

`scene.py` draws `docs/images/subtitle-sync.gif`: 960x540, 25 frames per second, 12.6 seconds, no sound. The film, its characters and its lines are invented. The panel and the badge take their texts and icons from the add-on; their layout is a copy of `hud.py`, larger so that it stays readable. After a change there, make the animation again.

| Used | Version | Licence |
|---|---|---|
| [Cinetic Studio](https://github.com/Leonxlnx/cinetic) (`stage.py`, `lettering.py`) | commit `3f7836b6b7b49f09c4b9768d8930b1ca8004164b` | MIT |
| [Inter](https://github.com/rsms/inter/releases/tag/v4.1) (`InterVariable.ttf`) | 4.1 | SIL OFL 1.1 |
| numpy, skia-python, uharfbuzz | 2.5.5, 144.1, 0.57.0 | not in this repository |
| FFmpeg with libx264 | 9.1 | not in this repository |

The tool and the font are not in this repository. Put both into a temporary folder, here `$WORK`, and run this in the root of the repository:

```sh
git clone https://github.com/Leonxlnx/cinetic "$WORK/cinetic"
git -C "$WORK/cinetic" checkout 3f7836b6b7b49f09c4b9768d8930b1ca8004164b
python3 -m venv "$WORK/venv"
"$WORK/venv/bin/pip" install --only-binary=:all: numpy==2.5.5 skia-python==144.1 uharfbuzz==0.57.0
# Unpack InterVariable.ttf from Inter-4.1.zip into $WORK.

"$WORK/venv/bin/python" -B docs/animation/scene.py \
  --studio "$WORK/cinetic/skills/cinetic-studio/scripts" \
  --font "$WORK/InterVariable.ttf" --movie "$WORK/scene.mp4"

ffmpeg -i "$WORK/scene.mp4" -map_metadata -1 -loop 0 -filter_complex \
  "split[a][b];[a]palettegen=max_colors=128:stats_mode=full[p];[b][p]paletteuse=dither=none:diff_mode=rectangle" \
  "$WORK/subtitle-sync.gif"
```

`--still 3 5.6 9.5 --stills "$WORK"` draws single frames as PNG files. No command opens a window.
