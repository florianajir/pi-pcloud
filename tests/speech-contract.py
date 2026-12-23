#!/usr/bin/env python3
"""The Piper and Parakeet images, built from their Dockerfiles, one listening to
what the other says.

The CI boot leaves both out, and Dependabot bumps their base image on its own: a
Python onnxruntime has no wheel for, or a library that breaks an openai_api.py,
would surface at the next `make update`, which stops on a failed build.

Sends the requests Open WebUI and OpenClaw send, on an internal network as in
compose, where a download at run time fails. Synthesis varies from one run to the
next, so only a sentence's main words are expected back.

Touches nothing of the running stack. Run with `make speech-check`, which CI runs
when either directory or this test changes, on an arm64 runner: a wheel missing
for the Pi's architecture alone fails there too.
"""

import json
import re
import secrets
import subprocess
import sys
import urllib.request

from testlib import ROOT, SUITE, check, docker, finish, print_logs, wait_until

READY_S = 120
REQUEST_S = 120
ENGLISH = "The train to London leaves tomorrow morning."
ENGLISH_WORDS = {"train", "london", "leaves", "tomorrow", "morning"}
FRENCH = "Le train pour Marseille part demain matin."
FRENCH_WORDS = {"train", "marseille", "demain", "matin"}


def build(service, image):
    print(f"building {service}", flush=True)
    if subprocess.run(["docker", "build", "--tag", image, str(ROOT / "config" / service)]).returncode != 0:
        sys.exit(f"{SUITE}: could not build {service}")


def start(image, network, *options):
    """The service's base URL, once its health endpoint answers."""
    docker("run", "-d", "--name", image, "--network", network, *options, image)
    template = "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"
    base = f"http://{docker('inspect', '-f', template, image).stdout.strip()}:8000"
    if not wait_until(lambda: healthy(base), READY_S):
        print_logs(image)
        sys.exit(f"{SUITE}: {image} never answered /health within {READY_S} s")
    return base


def healthy(base):
    try:
        with urllib.request.urlopen(f"{base}/health", timeout=5):
            return True
    except OSError:
        return False


def speak(piper, text, **options):
    body = json.dumps({"model": "tts-1", "input": text, **options}).encode()
    request = urllib.request.Request(f"{piper}/v1/audio/speech", body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=REQUEST_S) as response:
        return response.read()


def transcribe(parakeet, audio, *form):
    """With curl, as OpenClaw does (scripts/openclaw-pre-start.py)."""
    command = ["curl", "-sS", "--fail", "--max-time", str(REQUEST_S), "--form", "file=@-;filename=speech"]
    for field in form:
        command += ["--form", field]
    command.append(f"{parakeet}/v1/audio/transcriptions")
    return subprocess.run(command, input=audio, stdout=subprocess.PIPE, check=True).stdout.decode()


def check_words(expected, transcript, message):
    missing = expected - set(re.findall(r"\w+", transcript.lower()))
    check(not missing, f"{message}: {sorted(missing)} missing from {transcript!r}")


def check_speech(piper, parakeet):
    wav = speak(piper, ENGLISH, voice="en_US-lessac-medium")
    check(wav[:4] == b"RIFF" and wav[8:12] == b"WAVE", f"Piper answers in WAV (found {wav[:12]!r})")
    transcript = json.loads(transcribe(parakeet, wav))["text"]
    check_words(ENGLISH_WORDS, transcript, "Parakeet hears the voice asked for, in WAV")

    # An OpenAI voice name: the default voice answers, French here, and an
    # English one would not be understood.
    opus = speak(piper, FRENCH, voice="alloy", response_format="opus")
    check(opus[:4] == b"OggS" and b"OpusHead" in opus[:64], f"Piper answers in Ogg Opus (found {opus[:64]!r})")
    transcript = transcribe(parakeet, opus, "response_format=text")
    check_words(FRENCH_WORDS, transcript, "Parakeet hears the default voice, in Opus")


def main():
    network = f"speech-contract-{secrets.token_hex(4)}"
    piper, parakeet = f"{network}-piper", f"{network}-parakeet"
    try:
        build("piper", piper)
        build("parakeet", parakeet)
        docker("network", "create", "--internal", network)
        # Not Piper's own default, so that the setting is what picks the voice.
        piper_url = start(piper, network, "--env", "PIPER_DEFAULT_LANGUAGE=fr-FR")
        parakeet_url = start(parakeet, network)
        try:
            check_speech(piper_url, parakeet_url)
        except (OSError, subprocess.CalledProcessError):
            print_logs(piper)
            print_logs(parakeet)
            raise
    finally:
        docker("rm", "-f", piper, parakeet, check=False)
        docker("network", "rm", network, check=False)
        docker("image", "rm", piper, parakeet, check=False)
    finish()


if __name__ == "__main__":
    main()
