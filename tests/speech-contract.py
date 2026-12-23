#!/usr/bin/env python3
"""The Piper and Parakeet images, built from their Dockerfiles, one listening to
what the other says.

The CI boot leaves both out, and Dependabot bumps their base image on its own: a
Python onnxruntime has no wheel for, or a library that breaks an openai_api.py,
would surface at the next `make update`, which stops on a failed build.

Sends the requests Open WebUI and OpenClaw send, with the settings compose gives
both services, on an internal network as there: a download at run time fails.
Synthesis varies from one run to the next, so only a sentence's longer words are
expected back.

Touches nothing of the running stack. Run with `make speech-check`, which CI runs
on arm64 when either image, its settings or this test changes.
"""

import http.client
import json
import re
import secrets
import subprocess
import sys
import urllib.request

from testlib import (
    ROOT,
    SUITE,
    check,
    container_address,
    docker,
    finish,
    print_logs,
    rendered_compose,
    wait_until,
)

READY_S = 120
REQUEST_S = 120
ENGLISH = "The train to London leaves tomorrow morning."
FRENCH = "Le train pour Marseille part demain matin."


def build(service, image):
    print(f"building {service}", flush=True)
    if subprocess.run(["docker", "build", "--tag", image, str(ROOT / "config" / service)]).returncode != 0:
        sys.exit(f"{SUITE}: could not build {service}")


def start(image, network, environment):
    """The service's base URL, once its health endpoint answers."""
    settings = [f"--env={name}={value}" for name, value in environment.items()]
    docker("run", "-d", "--name", image, "--network", network, *settings, image)
    base = f"http://{container_address(image)}:8000"
    if not wait_until(lambda: healthy(base), READY_S):
        print_logs(image)
        sys.exit(f"{SUITE}: {image} never answered /health within {READY_S} s")
    return base


def healthy(base):
    try:
        with urllib.request.urlopen(f"{base}/health", timeout=5):
            return True
    except (OSError, http.client.HTTPException):
        # The second one too: Docker gives no valid address for a container that exited.
        return False


def speak(piper, text, **options):
    body = json.dumps({"model": "tts-1", "input": text, **options}).encode()
    request = urllib.request.Request(f"{piper}/v1/audio/speech", body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=REQUEST_S) as response:
        return response.read()


def transcribe(parakeet, audio, *options):
    """With curl, as OpenClaw does (scripts/openclaw-pre-start.py)."""
    return subprocess.run(
        ["curl", "-sS", "--fail", "--max-time", str(REQUEST_S), "--form", "file=@-;filename=speech",
         *options, f"{parakeet}/v1/audio/transcriptions"],
        input=audio, stdout=subprocess.PIPE, check=True,
    ).stdout.decode()  # fmt: skip


def check_heard(sentence, transcript, message):
    missing = set(re.findall(r"\w{5,}", sentence.lower())) - set(re.findall(r"\w+", transcript.lower()))
    check(not missing, f"{message}: {sorted(missing)} missing from {transcript!r}")


def check_speech(piper, parakeet):
    wav = speak(piper, ENGLISH, voice="en_US-lessac-medium")
    check(wav[:4] == b"RIFF" and wav[8:12] == b"WAVE", f"Piper answers in WAV (found {wav[:12]!r})")
    transcript = json.loads(transcribe(parakeet, wav))["text"]
    check_heard(ENGLISH, transcript, "Parakeet hears the voice asked for, in WAV")

    # An OpenAI voice name: the default voice answers, French here, and an
    # English one would not be understood.
    opus = speak(piper, FRENCH, voice="alloy", response_format="opus")
    check(opus[:4] == b"OggS" and b"OpusHead" in opus[:64], f"Piper answers in Ogg Opus (found {opus[:64]!r})")
    transcript = transcribe(parakeet, opus, "--form", "response_format=text")
    check_heard(FRENCH, transcript, "Parakeet hears the default voice, in Opus")


def main():
    services = rendered_compose("piper,parakeet")["services"]
    network = f"speech-contract-{secrets.token_hex(4)}"
    piper, parakeet = f"{network}-piper", f"{network}-parakeet"
    try:
        build("piper", piper)
        build("parakeet", parakeet)
        docker("network", "create", "--internal", network)
        # Not Piper's own default, so that the setting is what picks the voice.
        french = {**services["piper"]["environment"], "PIPER_DEFAULT_LANGUAGE": "fr-FR"}
        check_speech(start(piper, network, french), start(parakeet, network, services["parakeet"]["environment"]))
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
