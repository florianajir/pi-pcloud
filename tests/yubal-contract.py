#!/usr/bin/env python3
"""The yt-dlp plugin that paces yubal's downloads, loaded by the pinned image.

yt-dlp only prints a line when a plugin no longer loads, so without this a bump
would bring back the unpaced downloads that get the address flagged.

Runs without network, YouTube's answers replaced by stand-ins. Touches nothing
of the running stack. Run with `make yubal-check`.
"""

import json
import subprocess

from testlib import ROOT, check, container_options, ensure_image, finish, pinned_image, rendered_compose

# yt-dlp puts a guest's limit at about 300 videos an hour.
GUEST_LIMIT_PER_HOUR = 300
# As the pinned yt-dlp words them (yt_dlp/extractor/youtube/_video.py).
REFUSALS = [
    "Sign in to confirm you\u2019re not a bot",
    "This content isn't available, try again later. The current session has been rate-limited by YouTube",
    "Video unavailable. YouTube is requiring a captcha challenge before playback",
]
# Run in the container, where nothing is imported from this file.
PROBE = """
import json, time
import yt_dlp
from yt_dlp.extractor.youtube import YoutubeIE as upstream
from yt_dlp.utils import ExtractorError

sleeps, requests, refusal = [], [], ""

def answer(self, url):
    requests.append(url)
    if refusal:
        raise ExtractorError(refusal, expected=True)
    return {"id": "x", "title": "x", "url": "http://localhost/x", "ext": "webm"}

upstream._real_extract = answer
time.sleep = sleeps.append
now = time.monotonic()
time.monotonic = lambda: now

def ask():
    try:
        with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
            ydl.extract_info("https://music.youtube.com/watch?v=MMfpp0-lnw4", download=False, process=False)
    except Exception as error:
        return str(error)
    return ""

served = ask()
rounds = []
for refusal in json.loads(REFUSALS):
    before = len(requests)
    errors = [ask() for _ in range(10)]
    sent = len(requests) - before
    now += 24 * 3600
    refusal_seen, refusal = refusal, ""
    rounds.append({"refusal": refusal_seen, "sent": sent, "last": errors[-1], "resumed": ask()})
print(json.dumps({"served": served, "sleeps": sleeps, "rounds": rounds}))
"""


def main():
    image = pinned_image("yubal", "YUBAL_CONTRACT_IMAGE")
    ensure_image(image)
    service = rendered_compose("yubal")["services"]["yubal"]
    mounts = [
        f"--volume={volume['source']}:{volume['target']}:ro"
        for volume in service["volumes"]
        if volume["source"].startswith(f"{ROOT}/config/")
    ]
    run = subprocess.run(
        ["docker", "run", "-i", "--rm", "--network=none", "--user=1000:1000", "--entrypoint=python",
         *container_options(service), *mounts, image, "-"],
        input=f"REFUSALS = {json.dumps(REFUSALS)!r}\n{PROBE}", capture_output=True, text=True,
    )  # fmt: skip
    check(run.returncode == 0, f"the probe runs in the image: {run.stderr[-1500:]}")
    if run.returncode == 0:
        seen = json.loads(run.stdout.splitlines()[-1])
        check(seen["served"] == "", f"a song YouTube serves goes through: {seen['served']}")
        check(
            bool(seen["sleeps"]) and min(seen["sleeps"]) >= 3600 / GUEST_LIMIT_PER_HOUR,
            f"each request waits long enough to stay under the guest limit: {seen['sleeps']}",
        )
        for refusal in seen["rounds"]:
            name = refusal["refusal"]
            check(refusal["sent"] == 3, f"requests stop at the third refusal in a row: {refusal['sent']} sent [{name}]")
            check("Sign in" in refusal["last"], f"a skipped song fails as yubal expects: {refusal['last']} [{name}]")
            check(refusal["resumed"] == "", f"requests resume a day later: {refusal['resumed']} [{name}]")
    finish()


if __name__ == "__main__":
    main()
