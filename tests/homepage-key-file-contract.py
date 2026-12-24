#!/usr/bin/env python3
"""That the pinned Homepage opens a widget's key file at each request:
scripts/homepage-widgets-bootstrap.sh relies on it, and never restarts Homepage.

A stand-in plays both the Docker API, whose one container carries the widget in its
labels as the stack's do, and the service that widget asks. No network, no volume,
no published port. HOMEPAGE_CONTRACT_IMAGE=<ref> tries another image. Run with
`make test`.
"""

import secrets

from testlib import check, docker, ensure_image, finish, pinned_image, print_logs, wait_until

READY_S = 120
DOCKER_YAML = "stand-in:\n  host: 127.0.0.1\n  port: 2375\n"
WIDGET = "http://127.0.0.1:3000/api/services/proxy?group=Test&service=Widget&index=-1"
STAND_IN = """
const Labels = {
  "homepage.group": "Test",
  "homepage.name": "Widget",
  "homepage.widget.type": "customapi",
  "homepage.widget.url": "http://127.0.0.1:2375/asked-with/{{HOMEPAGE_FILE_KEY}}",
};
require("http").createServer((request, response) => {
  const containers = request.url.startsWith("/containers/json");
  response.setHeader("Content-Type", "application/json");
  response.end(JSON.stringify(containers ? [{ Names: ["/widget"], Labels }] : request.url));
}).listen(2375, "127.0.0.1");
"""


def write(container, file, content):
    docker("exec", container, "sh", "-c", 'printf %s "$1" >"/app/config/$2"', "sh", content, file)


def asked(container):
    """What Homepage asks the widget's service for."""
    return docker("exec", container, "wget", "-qO-", WIDGET, check=False).stdout.strip()


def main():
    image = pinned_image("homepage", "HOMEPAGE_CONTRACT_IMAGE")
    ensure_image(image)
    print(f"homepage-key-file-contract: {image}")
    name = f"homepage-contract-{secrets.token_hex(4)}"
    try:
        docker(
            "run", "-d", "--name", name, "--network", "none", "--tmpfs", "/app/config",
            "-e", "HOMEPAGE_ALLOWED_HOSTS=127.0.0.1:3000", "-e", "HOMEPAGE_FILE_KEY=/app/config/key",
            image,
        )  # fmt: skip
        write(name, "docker.yaml", DOCKER_YAML)
        write(name, "key", "first")
        docker("exec", "-d", name, "node", "-e", STAND_IN)
        if not wait_until(lambda: asked(name) == '"/asked-with/first"', READY_S):
            print_logs(name)
            check(False, f"a widget sends the key its file holds, within {READY_S} s: {asked(name)!r}")
            return
        write(name, "key", "second")
        answer = asked(name)
        check(answer == '"/asked-with/second"', f"the next request sends the file's new key: {answer!r}")
    finally:
        docker("rm", "-f", name, check=False)
        finish()


if __name__ == "__main__":
    main()
