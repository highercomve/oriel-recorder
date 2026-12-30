"""Apply mic gain and optional neural noise removal to a finished MP4."""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile

# DeepFilterNet3, a speech enhancement model in one static binary. install-local fetches it.
DEEP_FILTER = Path.home() / ".local/lib/oriel-recorder/deep-filter"
# With -D it removes its own latency by dropping this many samples from the end.
DEEP_FILTER_DELAY = 1440
NOISE_REDUCTION_SKIPPED = 10


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                    *map(str, args)], check=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("recording", type=Path)
    parser.add_argument("--gain-db", type=int, default=0)
    parser.add_argument("--noise-limit-db", type=int, default=0,
                        help="most to cut from the background; 0 is off, 100 is no limit")
    args = parser.parse_args()
    if not -12 <= args.gain_db <= 24:
        parser.error("gain must be between -12 and +24 dB")
    if not 0 <= args.noise_limit_db <= 100:
        parser.error("noise limit must be between 0 and 100 dB")

    original = args.recording
    skipped = False
    with tempfile.TemporaryDirectory(prefix=".audio-", dir=original.parent) as temp:
        temp = Path(temp)
        output = temp / "finished.mp4"
        inputs = ["-i", original]
        audio = "0:a:0"
        if args.noise_limit_db:
            source, clean = temp / "voice.wav", temp / "clean" / "voice.wav"
            ffmpeg("-i", original, "-map", "0:a:0", "-af", f"apad=pad_len={DEEP_FILTER_DELAY}",
                   "-c:a", "pcm_s16le", "-ar", 48000, source)
            try:
                subprocess.run([DEEP_FILTER, "-D", "-a", str(args.noise_limit_db),
                                "-o", clean.parent, source], check=True)
                inputs += ["-i", clean]
                audio = "1:a:0"
            except (OSError, subprocess.CalledProcessError) as failure:
                print(f"Noise reduction skipped: {failure}", flush=True)
                skipped = True
        ffmpeg(*inputs, "-map", "0:v:0", "-map", audio, "-map_metadata", "0",
               "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
               "-af", f"volume={args.gain_db}dB,alimiter=limit=0.8414:level=0:latency=1",
               "-movflags", "+faststart", output)
        os.replace(output, original)
    return NOISE_REDUCTION_SKIPPED if skipped else 0


if __name__ == "__main__":
    raise SystemExit(main())
