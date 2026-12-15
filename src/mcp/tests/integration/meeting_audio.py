# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Synthesize meeting-capture test audio with macOS ``say`` and ``afconvert``.

Nothing is committed: callers pass an output directory (pytest's
``tmp_path`` or a session factory dir) and get 16 kHz mono 16-bit WAVs of
invented, neutral sentences.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path

SAMPLE_RATE = 16000

SINGLE_NAME = "single_speaker_30s.wav"
MULTI_NAME = "multi_speaker_short.wav"

_SINGLE_SENTENCES = (
    "The weekly planning session starts with a short review of the open items.",
    "Each owner gives a brief status and names the next step they will take.",
    "The schedule for the quarterly workshop moves from Tuesday to Thursday.",
    "Please send the draft agenda to the group before the end of the week.",
    "The team agrees to keep the follow up notes in the shared folder.",
    "We will check the numbers again after the next round of updates arrives.",
)

_MULTI_TURNS = (
    "Good morning everyone, thanks for joining the call today.",
    "Thanks for having me, I have a few updates about the garden project.",
    "Great, please start with the schedule for the new planting beds.",
    "The soil delivery arrives on Monday and the volunteers begin on Tuesday.",
    "That sounds reasonable, do we have enough tools for all the volunteers?",
    "We borrowed ten shovels from the community center, so we are covered.",
)

# Clearly different voices first (male British, female American), then others.
_PREFERRED_VOICES = ("Daniel", "Samantha", "Fred", "Karen", "Moira", "Alex")


def tools_available() -> bool:
    return shutil.which("say") is not None and shutil.which("afconvert") is not None


def _installed_english_voices() -> list[str]:
    out = subprocess.run(
        ["say", "-v", "?"], capture_output=True, text=True, check=True, timeout=30,
    ).stdout
    voices: list[str] = []
    for line in out.splitlines():
        m = re.match(r"^(.*?)\s+([a-z]{2}_[A-Z]{2})\s+#", line)
        if m and m.group(2).startswith("en_"):
            voices.append(m.group(1).strip())
    return voices


def pick_two_voices() -> tuple[str, str]:
    """Return two different installed English voices, preferring distinct ones."""
    installed = _installed_english_voices()
    bare = {v.split(" (")[0]: v for v in installed}
    chosen = [bare[n] for n in _PREFERRED_VOICES if n in bare]
    chosen += [v for v in installed if v not in chosen]
    if len(chosen) < 2:
        raise RuntimeError("fewer than two English `say` voices are installed")
    return chosen[0], chosen[1]


def _synth_turn(voice: str, text: str, work: Path, index: int) -> Path:
    aiff = work / f"turn{index}.aiff"
    wav = work / f"turn{index}.wav"
    subprocess.run(
        ["say", "-v", voice, "-o", str(aiff), text], check=True, timeout=120,
    )
    subprocess.run(
        ["afconvert", "-f", "WAVE", "-d", f"LEI16@{SAMPLE_RATE}", "-c", "1",
         str(aiff), str(wav)],
        check=True, timeout=120,
    )
    return wav


def _concat(parts: list[Path], dest: Path, gap_s: float = 0.3) -> float:
    """Concatenate frames of ``parts`` into ``dest``; return duration in seconds."""
    gap = b"\x00\x00" * int(SAMPLE_RATE * gap_s)
    frames = 0
    with wave.open(str(dest), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SAMPLE_RATE)
        for part in parts:
            with wave.open(str(part), "rb") as src:
                assert src.getframerate() == SAMPLE_RATE
                assert src.getnchannels() == 1
                assert src.getsampwidth() == 2
                data = src.readframes(src.getnframes())
            out.writeframes(data + gap)
            frames += len(data) // 2 + len(gap) // 2
    return frames / SAMPLE_RATE


def _duration(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / w.getframerate()


def _build(dest: Path, turns: list[tuple[str, str]], min_s: float, work: Path) -> None:
    """Synthesize turns in order, repeating the cycle until ``min_s`` is reached."""
    parts: list[Path] = []
    total = 0.0
    i = 0
    while total < min_s:
        voice, text = turns[i % len(turns)]
        part = _synth_turn(voice, text, work, i)
        parts.append(part)
        total += _duration(part) + 0.3
        i += 1
        if i > 4 * len(turns):
            raise RuntimeError("synthesized audio did not reach the target length")
    _concat(parts, dest)


def synthesize_meeting_audio(out_dir: Path | str) -> dict[str, Path]:
    """Write both fixture WAVs into ``out_dir``; return name -> path.

    ``single_speaker_30s.wav`` reads neutral sentences in one voice until it
    passes ~22 s. ``multi_speaker_short.wav`` alternates two voices turn by
    turn until it passes ~22 s. Raises ``RuntimeError`` when ``say`` or
    ``afconvert`` is missing.
    """
    if not tools_available():
        raise RuntimeError("macOS say/afconvert not available")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    voice_a, voice_b = pick_two_voices()

    single = out / SINGLE_NAME
    multi = out / MULTI_NAME
    with tempfile.TemporaryDirectory(prefix="meeting_audio_") as tmp:
        work = Path(tmp)
        _build(single, [(voice_a, s) for s in _SINGLE_SENTENCES], 22.0, work)
        turns = [
            (voice_a if i % 2 == 0 else voice_b, text)
            for i, text in enumerate(_MULTI_TURNS)
        ]
        _build(multi, turns, 22.0, work)
    return {SINGLE_NAME: single, MULTI_NAME: multi}
