<img src="assets/icon.svg" width="96" alt="">

# Oriel Recorder

A small screen recorder for Hyprland, with a camera bubble you can drag around while you record. It works with virtual cameras as well as physical ones, and is built with [Oriel](https://github.com/highercomve/Oriel).

![Oriel Recorder](docs/screenshot.png)

- Records one full monitor, your microphone and your camera to an MP4 in `~/Videos/Oriel Recorder`.
- Accepts any V4L2 camera, including v4l2loopback devices such as a phone feed.
- Hides to the tray while recording. Choose **Stop recording** there to save.
- Boosts the microphone from -12 to +24 dB, with a limiter to prevent clipping.
- Removes background noise after recording with [DeepFilterNet3](https://github.com/Rikorose/DeepFilterNet), at three strengths.

## Install

You need x86_64 Linux, a wlroots-style compositor with layer-shell support (developed on Hyprland), and:

- Zig 0.16
- GTK 4 and WebKitGTK 6 (see [Oriel's requirements](https://github.com/highercomve/Oriel/blob/main/docs/getting-started.md))
- `gpu-screen-recorder`, `ffmpeg` and `v4l2-ctl`
- Python 3 with PyGObject and pycairo, `gtk4-layer-shell`, and GStreamer with its base and good plugins
- `curl`, ImageMagick and `desktop-file-utils` for the installer

```sh
./install-local
```

This builds the app and installs it under `~/.local` with a desktop entry and icons. It also downloads the DeepFilterNet binary (36 MB) and checks its SHA-256. Nothing is uploaded, and the app works offline afterwards.

To run it from the source folder instead, use `./run`. Noise reduction needs `./install-local` to have been run once.

## How it fits together

| File | Purpose |
|---|---|
| `main.zig` | App, tray, and the recorder, camera and audio processes |
| `web/` | The controls |
| `camera-overlay.py` | The draggable camera bubble |
| `audio-post.py` | Boost and noise reduction, run once recording stops |

Boost and noise reduction replace the audio in the saved file. The original audio is kept only if processing fails.

## Development

```sh
zig build test -Dheap_leak_check=true -Doptimize=ReleaseSafe
zig build atlas -- --check warn
```

## License

MIT. DeepFilterNet is downloaded separately and is licensed under MIT or Apache-2.0.
