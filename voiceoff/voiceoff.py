#!/usr/bin/env python3
"""Render a directed voiceover or master an existing recording."""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.sax.saxutils import escape

CUES = {
    "curieux": ("[curious, lightly emphasise the question]", "+3%", "+4%"),
    "calme": ("[calm, measured documentary narration]", "-5%", "+0%"),
    "energie": ("[energetic, clear and controlled]", "+7%", "+3%"),
    "neutre": ("", "+0%", "+0%"),
}
MAX_AUDIO_BYTES = 50 * 1024 * 1024


def load_plan(path):
    plan = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(plan, list) or not 1 <= len(plan) <= 50:
        raise ValueError("Le plan doit contenir 1 à 50 phrases.")
    total = 0
    for beat in plan:
        if not isinstance(beat, dict):
            raise ValueError("Une phrase doit être un objet JSON.")
        line = beat.get("texte")
        cue = beat.get("ton", "neutre")
        pause = beat.get("pause_ms", 0)
        if not isinstance(line, str) or not line.strip():
            raise ValueError("Chaque phrase a besoin d'un texte.")
        if not isinstance(cue, str) or cue not in CUES:
            raise ValueError("Ton inconnu : curieux, calme, energie ou neutre.")
        if type(pause) is not int or not 0 <= pause <= 3000:
            raise ValueError("pause_ms doit être entre 0 et 3000.")
        total += len(line)
    if total > 5000:
        raise ValueError("Le plan dépasse 5000 caractères.")
    return plan


def fish_script(plan):
    parts = []
    for beat in plan:
        cue = CUES[beat.get("ton", "neutre")][0]
        parts.append(" ".join(x for x in (cue, beat["texte"].strip()) if x))
        if beat.get("pause_ms", 0):
            parts.append("[short pause]" if beat["pause_ms"] < 600 else "[pause]")
    return " ".join(parts)


def azure_script(plan):
    parts = []
    for beat in plan:
        _, rate, pitch = CUES[beat.get("ton", "neutre")]
        parts.append(f'<prosody rate="{rate}" pitch="{pitch}">{escape(beat["texte"].strip())}</prosody>')
        if beat.get("pause_ms", 0):
            parts.append(f'<break time="{beat["pause_ms"]}ms"/>')
    return (
        '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="fr-FR">'
        '<voice name="fr-FR-HenriNeural">' + " ".join(parts) + "</voice></speak>"
    )


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_audio(url, payload, headers):
    req = Request(url, data=payload, headers=headers, method="POST")
    try:
        with build_opener(NoRedirects).open(req, timeout=120) as response:
            data = response.read(MAX_AUDIO_BYTES + 1)
    except HTTPError as exc:
        raise ValueError(f"Le service vocal a répondu HTTP {exc.code}.") from None
    except (URLError, TimeoutError):
        raise ValueError("Connexion au service vocal impossible ou délai dépassé.") from None
    if len(data) > MAX_AUDIO_BYTES or len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("Le service n'a pas renvoyé de WAV valide (maximum : 50 Mio).")
    return data


def synthesize(plan, engine):
    if engine == "fish":
        import msgpack
        base = os.environ.get("FISH_SPEECH_URL", "http://127.0.0.1:8080").rstrip("/")
        target = urlsplit(base)
        local = target.hostname in {"localhost", "127.0.0.1", "::1"}
        if not target.hostname or target.username or target.password or target.query or target.fragment:
            raise ValueError("FISH_SPEECH_URL doit être une URL de serveur simple.")
        if target.scheme != "https" and not (local and target.scheme == "http"):
            raise ValueError("Utiliser HTTPS pour un serveur Fish Audio distant.")
        headers = {"Content-Type": "application/msgpack", "Accept": "audio/wav"}
        if key := os.environ.get("FISH_SPEECH_KEY"):
            headers["Authorization"] = f"Bearer {key}"
        payload = {"text": fish_script(plan), "format": "wav", "streaming": False}
        if reference := os.environ.get("FISH_REFERENCE_ID"):
            payload["reference_id"] = reference
        return request_audio(base + "/v1/tts", msgpack.packb(payload, use_bin_type=True), headers)

    key, region = os.environ.get("AZURE_SPEECH_KEY"), os.environ.get("AZURE_SPEECH_REGION", "")
    if not key or not re.fullmatch(r"[a-z0-9]+", region):
        raise ValueError("Renseigner AZURE_SPEECH_KEY et AZURE_SPEECH_REGION.")
    return request_audio(
        f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1",
        azure_script(plan).encode("utf-8"),
        {"Ocp-Apim-Subscription-Key": key, "Content-Type": "application/ssml+xml",
         "X-Microsoft-OutputFormat": "riff-24khz-16bit-mono-pcm", "User-Agent": "VICEscope-voiceoff"},
    )


def master(source, dest):
    if shutil.which("ffmpeg") is None:
        raise ValueError("FFmpeg doit être installé.")
    source, dest = Path(source), Path(dest)
    if not source.is_file() or source.resolve() == dest.resolve():
        raise ValueError("Il faut un fichier source lisible et une sortie différente.")
    if dest.suffix.lower() not in {".mp3", ".wav"}:
        raise ValueError("La sortie doit être un fichier .mp3 ou .wav.")
    if dest.exists():
        raise ValueError("Le fichier de sortie existe déjà.")
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / dest.name
        codec = ["-c:a", "libmp3lame", "-q:a", "3"] if dest.suffix.lower() == ".mp3" else ["-c:a", "pcm_s16le"]
        p = subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(source),
             "-map", "0:a:0", "-vn", "-map_metadata", "-1", "-ac", "1", "-af",
             "highpass=f=70,loudnorm=I=-16:TP=-2:LRA=7", "-ar", "48000",
             *codec, str(stage)], capture_output=True, text=True, timeout=180,
        )
        if p.returncode:
            raise ValueError("FFmpeg n'a pas pu lire ou traiter l'audio.")
        with stage.open("rb") as ready, dest.open("xb") as out:
            shutil.copyfileobj(ready, out)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="action", required=True)
    p = sub.add_parser("plan", help="Afficher ce que recevra le moteur, sans appel réseau.")
    r = sub.add_parser("render", help="Générer puis égaliser la voix.")
    for command in (p, r):
        command.add_argument("script", type=Path)
        command.add_argument("--engine", choices=("fish", "azure"), required=True)
    r.add_argument("output", type=Path)
    m = sub.add_parser("master", help="Égaliser un MP3, WAV ou autre enregistrement existant.")
    m.add_argument("input", type=Path)
    m.add_argument("output", type=Path)
    a = cli.parse_args()
    try:
        if a.action == "plan":
            beats = load_plan(a.script)
            print(fish_script(beats) if a.engine == "fish" else azure_script(beats))
        elif a.action == "master":
            master(a.input, a.output)
        else:
            if a.output.exists() or a.output.suffix.lower() not in {".mp3", ".wav"} or not a.output.parent.is_dir():
                raise ValueError("Choisir une sortie .mp3 ou .wav qui n'existe pas, dans un dossier existant.")
            if shutil.which("ffmpeg") is None:
                raise ValueError("FFmpeg doit être installé avant d'appeler le moteur vocal.")
            with tempfile.TemporaryDirectory() as tmp:
                voice = Path(tmp) / "raw.wav"
                voice.write_bytes(synthesize(load_plan(a.script), a.engine))
                master(voice, a.output)
    except ImportError:
        cli.exit(2, "Installer msgpack pour le moteur Fish : python -m pip install msgpack\n")
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        cli.exit(2, f"Erreur : {exc}\n")


if __name__ == "__main__":
    main()
