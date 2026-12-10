"""Build and lightly probe locally buildable nika/* images on the host arch."""

from __future__ import annotations

import os
import json
import subprocess
from pathlib import Path

import docker
import pytest

from nika.net_env.utils.kathara.docker_files.docker_images import (
    build_nika_image,
    host_machine_arch,
    image_architecture,
    image_exists,
    image_repository,
    nika_image,
)
from nika.service.shell import curl_web_test_command
from tests.ci.constants import CI_NIKA_IMAGES
from tests.support.prerequisites import docker_available

pytestmark = [
    pytest.mark.integration,
    pytest.mark.ci_smoke,
    pytest.mark.skipif(not docker_available(), reason="Docker not available"),
]

# Images whose Dockerfiles FROM another locally built nika/* tag.
_NIKA_IMAGE_DEPS: dict[str, tuple[str, ...]] = {
    nika_image("fabric-controller"): (nika_image("base"),),
}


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


def _ensure_image(image: str) -> None:
    for dep in _NIKA_IMAGE_DEPS.get(image, ()):
        if not image_exists(dep):
            build_nika_image(dep)
    build_nika_image(image)


@pytest.mark.parametrize(
    "image", _selected_images(), ids=lambda i: i.replace("/", "_").replace(":", "_")
)
def test_nika_image_build_and_arch(image: str) -> None:
    """Build (or rebuild) one nika image and assert host-arch + creatable."""
    _ensure_image(image)
    assert image_exists(image), f"{image} missing after build"

    expected = host_machine_arch()
    actual = image_architecture(image)
    assert actual == expected, f"{image} Architecture={actual!r}, expected {expected!r}"

    if image == nika_image("frr"):
        _probe_frr_dscp(image)
    if image == nika_image("p4-gateway"):
        _probe_gateway_ecmp(image)

    client = docker.from_env()
    container = client.containers.create(image, command=["true"])
    try:
        assert container.id
        if image == nika_image("k3s"):
            script = """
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
assert ssl.create_default_context().get_ca_certs(), "HTTPS trust store is empty"
server = HTTPServer(("127.0.0.1", 8000), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
result = subprocess.run(sys.argv[1], shell=True, capture_output=True, text=True)
assert result.returncode == 0, result.stderr
assert "http_code:200" in result.stdout, result.stdout
"""
            client.containers.run(
                image,
                command=["-c", script, curl_web_test_command("http://127.0.0.1:8000/")],
                entrypoint="python3",
                network_mode="none",
                remove=True,
            )
    finally:
        container.remove(force=True)


def _probe_frr_dscp(image: str) -> None:
    from nika.problems.forwarding_encapsulation_policy.vrf_dscp import (
        _NFT_CHAIN,
        _NFT_TABLE,
    )

    client = docker.from_env()
    container = client.containers.create(
        image,
        entrypoint=[],
        command=["sleep", "60"],
        network_mode="none",
        privileged=True,
    )
    try:
        container.start()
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
    finally:
        container.remove(force=True)


def _probe_gateway_ecmp(image: str) -> None:
    source = (
        Path(__file__).resolve().parents[2]
        / "src/nika/net_env/p4_dc_gateway/gateway.p4"
    ).read_bytes()
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--entrypoint",
            "sh",
            image,
            "-c",
            "cat >/tmp/gateway.p4; "
            "p4c-bm2-ss --p4v 16 -o /tmp/gateway.json /tmp/gateway.p4 >&2 "
            "&& cat /tmp/gateway.json",
        ],
        input=source,
        capture_output=True,
        timeout=120,
        check=True,
    )
    compiled = json.loads(result.stdout)
    selectors = [
        profile["selector"]["input"]
        for pipeline in compiled["pipelines"]
        for profile in pipeline["action_profiles"]
        if profile.get("selector")
    ]
    expected = {
        ("ipv4", "srcAddr"),
        ("ipv4", "dstAddr"),
        ("ipv4", "protocol"),
        ("scalars", "metadata.srcPort"),
        ("scalars", "metadata.dstPort"),
    }
    assert len(selectors) == 1, selectors
    assert {tuple(field["value"]) for field in selectors[0]} == expected
