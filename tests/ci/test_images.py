"""Build and lightly probe locally buildable nika/* images on the host arch."""

from __future__ import annotations

import os

import docker
import pytest

from nika.net_env.utils.kathara.docker_files.docker_images import (
    ensure_nika_docker_images,
    host_machine_arch,
    image_architecture,
    image_exists,
    image_repository,
    nika_image,
)
from nika.runtime.shared.shell import curl_web_test_command
from tests.ci.constants import CI_NIKA_IMAGES

pytestmark = [
    pytest.mark.integration,
    pytest.mark.ci_smoke,
    pytest.mark.usefixtures("docker_daemon"),
]


def _selected_images() -> list[str]:
    # The CI matrix names repositories; the tag follows the benchmark version.
    selected = os.environ.get("NIKA_CI_IMAGE", "").strip()
    if selected:
        matches = [i for i in CI_NIKA_IMAGES if image_repository(i) == selected]
        if not matches:
            raise ValueError(
                f"Unknown NIKA_CI_IMAGE={selected!r}; expected one of {CI_NIKA_IMAGES}"
            )
        return matches
    return list(CI_NIKA_IMAGES)


@pytest.mark.parametrize(
    "image", _selected_images(), ids=lambda i: i.replace("/", "_").replace(":", "_")
)
def test_nika_image_build_and_arch(image: str) -> None:
    """Build (or rebuild) one nika image and assert host-arch + creatable."""
    ensure_nika_docker_images([image], force_rebuild=True)
    assert image_exists(image), f"{image} missing after build"

    expected = host_machine_arch()
    actual = image_architecture(image)
    assert actual == expected, f"{image} Architecture={actual!r}, expected {expected!r}"

    client = docker.from_env()
    if image == nika_image("frr"):
        container = client.containers.create(
            image,
            entrypoint=[],
            command=["sleep", "60"],
            network_mode="none",
            privileged=True,
        )
    elif image == nika_image("k3s"):
        container = client.containers.create(
            image,
            command=["-c", _K3S_PROBE, curl_web_test_command("http://127.0.0.1:8000/")],
            entrypoint="python3",
            network_mode="none",
        )
    else:
        container = client.containers.create(image, command=["true"])
    try:
        assert container.id
        if image == nika_image("frr"):
            container.start()
            _probe_frr_dscp(container)
        elif image == nika_image("k3s"):
            container.start()
            assert container.wait(timeout=60)["StatusCode"] == 0, container.logs()
    finally:
        container.remove(force=True, v=True)


_K3S_PROBE = """
import gzip
import ssl
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        assert "gzip" in self.headers.get("Accept-Encoding", "")
        body = gzip.compress(b"ready")
        self.send_response(200)
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

subprocess.run(["curl", "--version"], check=True)
subprocess.run(["prometheus-node-exporter", "--version"], check=True)
subprocess.run(["socat", "-V"], check=True, capture_output=True)
assert ssl.create_default_context().get_ca_certs(), "HTTPS trust store is empty"
server = HTTPServer(("127.0.0.1", 8000), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
result = subprocess.run(sys.argv[1], shell=True, capture_output=True, text=True)
assert result.returncode == 0, result.stderr
assert "http_code:200" in result.stdout, result.stdout
"""


def _probe_frr_dscp(container: docker.models.containers.Container) -> None:
    from nika.failures.forwarding_encapsulation_policy.vrf_dscp import (
        _NFT_CHAIN,
        _NFT_TABLE,
    )

    commands = [
        f"nft add table ip {_NFT_TABLE}",
        f"nft 'add chain ip {_NFT_TABLE} {_NFT_CHAIN} "
        "{ type filter hook postrouting priority mangle ; }'",
        f"nft add rule ip {_NFT_TABLE} {_NFT_CHAIN} "
        'oifname "lo" ip saddr 127.0.0.0/8 ip dscp 46 counter ip dscp set 0',
        "ping -Q 184 -c 1 127.0.0.1",
        "iptables -t mangle -S",
    ]
    for command in commands:
        result = container.exec_run(["/bin/sh", "-c", command])
        assert result.exit_code == 0, (command, result.output)
    rules = container.exec_run(["nft", "list", "ruleset"]).output.decode()
    assert "ip dscp set cs0" in rules, rules
    assert "counter packets 0" not in rules, rules
