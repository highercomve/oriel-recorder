"""Apply mic gain and optional neural noise removal to a finished MP4."""
import argparse
from array import array
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import tempfile
import wave

# DeepFilterNet3, a speech enhancement model in one static binary. install-local fetches it.
DEEP_FILTER = Path.home() / ".local/lib/oriel-recorder/deep-filter"
# With -D it removes its own latency by dropping this many samples from the end.
DEEP_FILTER_DELAY = 1440
NOISE_REDUCTION_SKIPPED = 10
RATE = 48000
# The model uses one core, so a long recording is split and cleaned in parallel.
WORKERS = min(4, os.cpu_count() or 1)
MIN_PART = 20 * RATE
# Each part starts early so the model has settled by the audio that is kept.
LEAD_IN = 5 * RATE
# Neighbouring parts overlap and blend, so the joins do not click.
FADE = RATE // 50


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                    *map(str, args)], check=True)


def write_wave(path, frames):
    with wave.open(str(path), "wb") as writer:
        writer.setparams((1, 2, RATE, 0, "NONE", ""))
        writer.writeframes(frames)


def denoise(source, target, limit_db):
    with wave.open(str(source), "rb") as reader:
        count = reader.getnframes()
    size = max(MIN_PART, -(-count // WORKERS))
    folder = target.parent / "parts"
    folder.mkdir()

    def clean(start):
        first, end = max(0, start - LEAD_IN), min(count, start + size + FADE)
        with wave.open(str(source), "rb") as reader:
            reader.setpos(first)
            frames = reader.readframes(end - first)
        part = folder / f"{start}.wav"
        write_wave(part, frames + bytes(2 * DEEP_FILTER_DELAY))
        subprocess.run([DEEP_FILTER, "-D", "-a", str(limit_db), "-o", folder / "clean", part],
                       check=True)
        with wave.open(str(folder / "clean" / part.name), "rb") as reader:
            if reader.getnframes() < end - first:
                raise OSError("the noise filter returned incomplete audio")
            reader.setpos(start - first)
            return array("h", reader.readframes(end - start))

    with ThreadPoolExecutor(WORKERS) as pool:
        joined = array("h")
        for part in pool.map(clean, range(0, count, size)):
            overlap = min(FADE, len(joined), len(part))
            offset = len(joined) - overlap
            for index in range(overlap):
                mix = index / overlap
                part[index] = round(joined[offset + index] * (1 - mix) + part[index] * mix)
            del joined[offset:]
            joined.extend(part)
    write_wave(target, joined.tobytes())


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
            source, clean = temp / "voice.wav", temp / "clean.wav"
            # One voice needs one channel. It plays from both sides again in the MP4.
            ffmpeg("-i", original, "-map", "0:a:0", "-ac", 1,
                   "-c:a", "pcm_s16le", "-ar", RATE, source)
            try:
                denoise(source, clean, args.noise_limit_db)
                inputs += ["-i", clean]
                audio = "1:a:0"
            except (OSError, wave.Error, subprocess.CalledProcessError) as failure:
                print(f"Noise reduction skipped: {failure}", flush=True)
                skipped = True
        ffmpeg(*inputs, "-map", "0:v:0", "-map", audio, "-map_metadata", "0",
               "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ac", 2,
               "-af", f"volume={args.gain_db}dB,alimiter=limit=0.8414:level=0:latency=1",
               "-movflags", "+faststart", output)
        os.replace(output, original)
    return NOISE_REDUCTION_SKIPPED if skipped else 0


if __name__ == "__main__":
    raise SystemExit(main())
