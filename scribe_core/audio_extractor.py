"""
scribe_core/audio_extractor.py
In-memory audio extraction utility using FFmpeg pipes.
Converts any input video or audio format (MP4, MOV, MKV, MP3, WAV, M4A)
to standardized 16 kHz, 16-bit mono PCM WAV strictly in memory.
Zero unencrypted audio is ever written to disk.
"""

from __future__ import annotations

import io
import os
import subprocess
import threading
import time
from typing import Optional, Tuple

from scribe_core.subprocess_utils import popen_hidden, run_hidden


class AudioExtractionError(Exception):
    """Raised when FFmpeg fails to decode or extract audio."""
    pass


def extract_audio_in_memory(
    source_path: str,
    time_range: Optional[Tuple[float, float]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> bytes:
    """
    Extracts audio from an audio or video file as 16 kHz, 16-bit mono PCM WAV bytes.
    Operates strictly in memory via standard input/output pipes without writing
    intermediate plaintext audio to the filesystem.

    Parameters:
    - source_path: Path to source audio/video file.
    - time_range: Optional tuple of (start_seconds, end_seconds).

    Returns:
    - bytes: Standard 16 kHz mono WAV binary data.
    """
    if not os.path.isfile(source_path):
        raise FileNotFoundError(f"Source media file not found: {source_path}")

    cmd = ["ffmpeg", "-v", "error", "-y"]

    if time_range:
        start_s, end_s = time_range
        if start_s < 0 or end_s <= start_s:
            raise ValueError(f"Invalid time range: ({start_s}, {end_s}). End must be greater than start.")
        cmd.extend(["-ss", f"{start_s:.3f}", "-to", f"{end_s:.3f}"])

    cmd.extend([
        "-i", os.path.abspath(source_path),
        "-vn",                   # Disable video stream
        "-acodec", "pcm_s16le",  # Standard 16-bit signed PCM
        "-ac", "1",              # Mono channel
        "-ar", "16000",          # 16 kHz sampling rate
        "-f", "wav",             # Standard WAV container
        "pipe:1",                # Stream output to stdout pipe
    ])

    try:
        if cancel_event is not None:
            proc_p = popen_hidden(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            stdout_chunks = []
            stderr_chunks = []

            def _read_out():
                if proc_p.stdout:
                    stdout_chunks.append(proc_p.stdout.read())

            def _read_err():
                if proc_p.stderr:
                    stderr_chunks.append(proc_p.stderr.read())

            t_out = threading.Thread(target=_read_out, daemon=True)
            t_err = threading.Thread(target=_read_err, daemon=True)
            t_out.start()
            t_err.start()
            while proc_p.poll() is None:
                if cancel_event.is_set():
                    try:
                        proc_p.terminate()
                        proc_p.wait(timeout=2.0)
                    except Exception:
                        try:
                            proc_p.kill()
                        except Exception:
                            pass
                    raise AudioExtractionError("Audio extraction cancelled.")
                time.sleep(0.03)
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            returncode = proc_p.returncode
            stdout_data = b"".join(stdout_chunks)
            stderr_data = b"".join(stderr_chunks)
        else:
            proc = run_hidden(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            returncode = proc.returncode
            stdout_data = proc.stdout
            stderr_data = proc.stderr
    except AudioExtractionError:
        raise
    except FileNotFoundError:
        raise AudioExtractionError("FFmpeg executable not found on system PATH.")
    except Exception as e:
        raise AudioExtractionError(f"Subprocess failure running FFmpeg: {e}")

    if returncode != 0:
        err_msg = stderr_data.decode("utf-8", errors="replace").strip()
        raise AudioExtractionError(f"FFmpeg extraction failed (code {returncode}): {err_msg}")

    wav_bytes = stdout_data
    if len(wav_bytes) < 44:  # 44 bytes is minimum standard RIFF WAV header
        raise AudioExtractionError("FFmpeg extracted 0 bytes of audio data.")

    return wav_bytes
