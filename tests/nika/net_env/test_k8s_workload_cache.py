"""Unit tests for Kubernetes workload image caching."""

from __future__ import annotations

import hashlib
import json
import tarfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from nika.config import REPO_ROOT
from nika.net_env.utils import k8s_workload_cache as cache


@pytest.fixture(autouse=True)
def _isolate_cache_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache, "cache_root", lambda: tmp_path / "k8s-images")


def _image_directory(directory: Path, *, complete: bool = True) -> str:
    """Minimal OCI graph with real content hashes, suitable for dir transport."""
    directory.mkdir(parents=True, exist_ok=True)
    descriptors = []
    for content in (
        json.dumps({"os": "linux", "architecture": cache.host_machine_arch()}).encode(),
        b"layer",
    ):
        digest = hashlib.sha256(content).hexdigest()
        if complete or content != b"layer":
            (directory / digest).write_bytes(content)
        descriptors.append(
            {
                "digest": "sha256:" + digest,
                "size": len(content),
                "mediaType": "application/octet-stream",
            }
        )
    manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": descriptors[0],
            "layers": [descriptors[1]],
        }
    ).encode()
    (directory / "manifest.json").write_bytes(manifest)
    return "postgres:16@sha256:" + hashlib.sha256(manifest).hexdigest()


def _image_tar(tmp_path: Path, *, complete: bool = True) -> tuple[str, bytes]:
    directory = tmp_path / "source"
    image = _image_directory(directory, complete=complete)
    path = tmp_path / "test.tar"
    cache._write_oci_archive(directory, path, image)
    return image, path.read_bytes()


@pytest.mark.unit
def test_workload_images_for_supported_scenarios() -> None:
    from nika.net_env.k8s_lab.lab import K8sFatTreeBGP
    from nika.net_env.llmd_lab.lab import LLMDInferenceCluster

    k8s_images = K8sFatTreeBGP.K8S_WORKLOAD_IMAGES
    llmd_images = LLMDInferenceCluster.K8S_WORKLOAD_IMAGES
    assert k8s_images
    assert llmd_images
    assert cache.K3S_SYSTEM_IMAGES
    assert cache.workload_images_for_scenario("k8s_lab") == k8s_images
    assert cache.workload_images_for_scenario("llmd_lab") == llmd_images
    assert cache.workload_images_for_scenario("dc_clos") == ()
    assert all("@sha256:" in image for image in (*k8s_images, *llmd_images))
    for image in cache.K3S_SYSTEM_IMAGES:
        assert image in k8s_images
        assert image in llmd_images


@pytest.mark.unit
def test_workload_cache_covers_scenario_manifests() -> None:
    def image_refs(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "image" and isinstance(item, str):
                    assert value.get("imagePullPolicy") == "Never", item
                    yield item
                else:
                    yield from image_refs(item)
        elif isinstance(value, list):
            for item in value:
                yield from image_refs(item)

    for scenario in ("k8s_lab", "llmd_lab"):
        root = REPO_ROOT / "src" / "nika" / "net_env" / scenario
        manifest_images = {
            image
            for path in root.rglob("*.yaml")
            for document in yaml.safe_load_all(path.read_text())
            for image in image_refs(document)
        }
        assert manifest_images <= set(cache.workload_images_for_scenario(scenario))


@pytest.mark.unit
def test_ensure_cached_skips_network_when_valid_archive_exists(tmp_path: Path) -> None:
    image, saved = _image_tar(tmp_path)
    tar_path = cache.cache_tar_path(image)
    tar_path.parent.mkdir(parents=True, exist_ok=True)
    tar_path.write_bytes(saved)
    with patch.object(cache, "_skopeo") as fetch:
        assert cache.ensure_cached(image) == tar_path
    fetch.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("replacement_valid", [False, True])
def test_cache_only_manages_its_content_addressed_target(
    tmp_path: Path, replacement_valid: bool
) -> None:
    image, saved = _image_tar(tmp_path)
    target = cache.cache_tar_path(image)
    target.parent.mkdir(parents=True, exist_ok=True)
    legacy = target.parent / "postgres__16.tar"
    legacy.write_bytes(b"legacy archive")
    unrelated = target.parent / "unrelated.tar"
    unrelated.write_bytes(b"unrelated archive")
    if replacement_valid:
        target.write_bytes(saved)
    with (
        patch.object(cache, "workload_images_for_scenario", return_value=(image,)),
        patch.object(cache, "ensure_nika_docker_images"),
        patch.object(cache, "_skopeo", side_effect=RuntimeError("denied")),
    ):
        if replacement_valid:
            assert cache.ensure_workload_cache("k8s_lab") == [target]
        else:
            with pytest.raises(RuntimeError, match="denied"):
                cache.ensure_workload_cache("k8s_lab")
    assert legacy.read_bytes() == b"legacy archive"
    assert unrelated.read_bytes() == b"unrelated archive"


@pytest.mark.unit
def test_ensure_cached_fetches_complete_graph_when_missing(tmp_path: Path) -> None:
    image, _ = _image_tar(tmp_path)

    def fetch(*args, mount, timeout):
        if args[0] == "inspect":
            return (tmp_path / "source" / "manifest.json").read_bytes()
        assert "--preserve-digests" in args
        _image_directory(Path(args[-1].removeprefix("dir:")))

    with (
        patch.object(cache, "_skopeo", side_effect=fetch),
        patch.object(cache, "ensure_nika_docker_images"),
    ):
        path = cache.ensure_cached(image)
    assert cache._tar_is_complete(path, image)
    with tarfile.open(path) as archive:
        index = json.load(archive.extractfile("index.json"))
        assert {
            root["annotations"]["io.containerd.image.name"]
            for root in index["manifests"]
        } == {
            "docker.io/library/postgres:16",
            image.replace("postgres:16", "docker.io/library/postgres"),
        }


@pytest.mark.unit
def test_ensure_cached_rejects_archives_missing_layers(tmp_path: Path) -> None:
    image, saved = _image_tar(tmp_path, complete=False)
    tar_path = cache.cache_tar_path(image)
    tar_path.parent.mkdir(parents=True, exist_ok=True)
    tar_path.write_bytes(saved)
    assert not cache._tar_is_complete(tar_path, image)

    def fetch(*args, mount, timeout):
        if args[0] == "inspect":
            return (tmp_path / "source" / "manifest.json").read_bytes()
        _image_directory(Path(args[-1].removeprefix("dir:")), complete=False)

    with (
        patch.object(cache, "_skopeo", side_effect=fetch),
        patch.object(cache, "ensure_nika_docker_images"),
        pytest.raises(RuntimeError, match="Incomplete or corrupt"),
    ):
        cache.ensure_cached(image)


@pytest.mark.unit
def test_archive_rejects_corrupt_content_and_wrong_pin(tmp_path: Path) -> None:
    image, saved = _image_tar(tmp_path)
    path = tmp_path / "corrupt.tar"
    path.write_bytes(saved.replace(b"layer", b"wrong"))
    assert not cache._tar_is_complete(path, image)
    path.write_bytes(saved)
    assert not cache._tar_is_complete(
        path, image.replace(image.split("@")[1], "sha256:" + "0" * 64)
    )


@pytest.mark.unit
def test_platform_archive_preserves_upstream_index_identity(tmp_path: Path) -> None:
    directory = tmp_path / "platform"
    image = _image_directory(directory)
    selected = directory / "manifest.json"
    manifest = selected.read_bytes()
    selected.rename(directory / (image.split("sha256:")[1] + ".manifest.json"))
    index = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": image.split("@")[1],
                    "size": len(manifest),
                    "platform": {
                        "os": "linux",
                        "architecture": cache.host_machine_arch(),
                    },
                },
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": "sha256:" + "0" * 64,
                    "size": 10,
                    "platform": {"os": "windows", "architecture": "amd64"},
                },
            ],
        }
    ).encode()
    selected.write_bytes(index)
    pinned = "postgres:16@sha256:" + hashlib.sha256(index).hexdigest()
    archive = tmp_path / "platform.tar"
    cache._write_oci_archive(directory, archive, pinned)
    assert cache._tar_is_complete(archive, pinned)
    with tarfile.open(archive) as tar:
        roots = json.load(tar.extractfile("index.json"))["manifests"]
        assert all(root["digest"] == pinned.split("@")[1] for root in roots)


@pytest.mark.unit
def test_preload_raises_without_cached_tars() -> None:
    net_env = MagicMock()
    net_env.LAB_NAME = "llmd_lab"
    net_env.name = "llmd_lab__test"
    net_env.kubernetes_nodes = ["controller", "worker1"]
    runtime = MagicMock()
    net_env.get_runtime.return_value = runtime

    with (
        patch.object(cache, "cache_scenario"),
        patch.object(cache, "cached_tar_paths", return_value=[]),
        pytest.raises(RuntimeError, match="No workload images available"),
    ):
        cache.preload_workload_images(net_env)

    assert not any(
        "images-preloaded" in str(call) for call in runtime.exec.call_args_list
    )


@pytest.mark.unit
def test_ensure_cached_reports_registry_failure(tmp_path: Path) -> None:
    image, _ = _image_tar(tmp_path)
    with (
        patch.object(cache, "ensure_nika_docker_images"),
        patch.object(cache, "_skopeo", side_effect=RuntimeError("denied")),
        pytest.raises(RuntimeError, match="denied"),
    ):
        cache.ensure_cached(image)
    assert not cache.cache_tar_exists(image)


@pytest.mark.unit
@pytest.mark.parametrize(
    "error_message",
    [
        "fetching blob: invalid status code from registry 503 (Service Unavailable)",
        "reading manifest sha256:abc in docker.io/library/python: toomanyrequests: You have reached your unauthenticated pull rate limit.",
    ],
)
def test_ensure_cached_retries_transient_registry_errors(
    tmp_path: Path, error_message: str
) -> None:
    image, _ = _image_tar(tmp_path)
    attempts = []

    def fetch(*args, mount, timeout):
        if args[0] == "inspect":
            return (tmp_path / "source" / "manifest.json").read_bytes()
        attempts.append(args[0])
        if len(attempts) == 1:
            raise RuntimeError(error_message)
        _image_directory(Path(args[-1].removeprefix("dir:")))

    with (
        patch.object(cache, "_skopeo", side_effect=fetch),
        patch.object(cache, "ensure_nika_docker_images"),
        patch.object(cache.time, "sleep") as sleep,
    ):
        path = cache.ensure_cached(image)
    assert attempts == ["copy", "copy"]
    sleep.assert_called_once_with(cache._FETCH_BACKOFF_SEC[0])
    assert cache._tar_is_complete(path, image)


@pytest.mark.unit
def test_render_registries_conf_formats_and_deduplicates_mirrors() -> None:
    assert cache._render_registries_conf([]) == ""
    rendered = cache._render_registries_conf(
        [
            "https://mirror.gcr.io/",
            "https://mirror.gcr.io",
            "http://127.0.0.1:5000/dockerhub/",
        ]
    )
    assert rendered == (
        "[[registry]]\n"
        'prefix = "docker.io"\n'
        'location = "docker.io"\n'
        "\n"
        "[[registry.mirror]]\n"
        'location = "mirror.gcr.io"\n'
        "\n"
        "[[registry.mirror]]\n"
        'location = "127.0.0.1:5000/dockerhub"\n'
        "insecure = true\n"
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("mirrors", "expect_mount"),
    [
        (["https://mirror.gcr.io/"], True),
        ([], False),
        (None, False),
    ],
)
def test_skopeo_mounts_docker_daemon_mirrors_when_configured(
    tmp_path: Path, mirrors: list[str] | None, expect_mount: bool
) -> None:
    client = MagicMock()
    client.info.return_value = {"RegistryConfig": {"Mirrors": mirrors}}
    container = MagicMock()
    container.wait.return_value = {"StatusCode": 0}
    container.logs.return_value = b"{}"
    client.containers.create.return_value = container

    with (
        patch.object(cache, "docker_client", return_value=client),
        patch.object(cache, "_registry_auth", return_value={}),
    ):
        out = cache._skopeo(
            "inspect", "--raw", "docker://python@sha256:0", mount=tmp_path, timeout=30
        )

    assert out == b"{}"
    volumes = client.containers.create.call_args.kwargs["volumes"]
    registries_file = tmp_path / "registries.conf"
    if expect_mount:
        assert volumes[str(registries_file)] == {
            "bind": cache._SKOPEO_MIRROR_CONF_PATH,
            "mode": "ro",
        }
        assert 'location = "mirror.gcr.io"' in registries_file.read_text(
            encoding="utf-8"
        )
    else:
        assert str(registries_file) not in volumes
        assert not registries_file.exists()


@pytest.mark.unit
def test_preload_reports_each_finished_node_before_the_signal() -> None:
    net_env = MagicMock()
    net_env.LAB_NAME = "k8s_lab"
    net_env.kubernetes_nodes = ["controller", "worker1", "worker2"]
    runtime = net_env.get_runtime.return_value
    runtime.exec.return_value = ""
    runtime.get_container.return_value.status = "running"
    tars = [cache.cache_tar_path(cache.workload_images_for_scenario("k8s_lab")[0])]

    with (
        patch.object(cache, "cache_scenario"),
        patch.object(cache, "cached_tar_paths", return_value=tars),
        patch.object(cache, "workload_images_for_scenario", return_value=["image"]),
        patch.object(cache, "_wait_k3s_api"),
        patch.object(cache, "import_tar_to_node"),
    ):
        cache.preload_workload_images(net_env)

    commands = [
        call.args[1]
        for call in runtime.exec.call_args_list
        if call.args[0] == "controller" and "images-preload" in call.args[1]
    ]
    assert commands == [
        "mkdir -p /var/run && echo controller > /var/run/images-preload-progress",
        "mkdir -p /var/run && echo worker1 > /var/run/images-preload-progress",
        "mkdir -p /var/run && echo worker2 > /var/run/images-preload-progress",
        "mkdir -p /var/run && touch /var/run/images-preloaded",
    ]


@pytest.mark.unit
def test_preload_records_stopped_node_before_failure_cleanup() -> None:
    net_env = MagicMock()
    net_env.LAB_NAME = "k8s_lab"
    net_env.name = "k8s_lab__test"
    net_env.kubernetes_nodes = ["controller", "worker3"]
    runtime = net_env.get_runtime.return_value
    container = runtime.get_container.return_value
    container.id = "worker3-container-id"
    container.attrs = {
        "State": {"Status": "exited", "ExitCode": 137, "OOMKilled": True}
    }
    container.logs.return_value = b"k3s agent exited\n"
    runtime.exec.return_value = ""
    container.status = "running"
    tars = [
        cache.cache_tar_path(image)
        for image in cache.workload_images_for_scenario("k8s_lab")
    ]

    def import_image(_runtime, node, _tar):
        if node == "worker3":
            container.status = "exited"
            raise RuntimeError("container is not running")

    with (
        patch.object(cache, "cache_scenario"),
        patch.object(cache, "cached_tar_paths", return_value=tars),
        patch.object(cache, "_wait_k3s_api"),
        patch.object(cache, "import_tar_to_node", side_effect=import_image),
        patch("nika.utils.logger.log_error_event") as log_error,
        pytest.raises(RuntimeError, match="worker3 while importing "),
    ):
        cache.preload_workload_images(net_env)

    event = log_error.call_args
    assert event.args[0] == "env_preload_node_failed"
    assert event.kwargs["node"] == "worker3"
    assert event.kwargs["image_tar"] == tars[0].name
    assert event.kwargs["container_id"] == "worker3-container-id"
    assert event.kwargs["container_state"]["ExitCode"] == 137
    assert event.kwargs["container_state"]["OOMKilled"] is True
    assert "k3s agent exited" in event.kwargs["container_logs_tail"]
    assert not any(
        "images-preloaded" in str(call) for call in runtime.exec.call_args_list
    )


@pytest.mark.unit
def test_import_tar_to_node_requires_exit_marker() -> None:
    runtime = MagicMock()
    runtime.exec.return_value = "some docker noise without marker"
    with pytest.raises(RuntimeError, match="Failed to import"):
        cache.import_tar_to_node(runtime, "controller", Path("/tmp/x.tar"))


@pytest.mark.unit
def test_import_tar_to_node_accepts_success_marker() -> None:
    runtime = MagicMock()
    runtime.exec.return_value = "imported\nIMPORT_EXIT:0\n"
    cache.import_tar_to_node(runtime, "controller", Path("/tmp/x.tar"))


@pytest.mark.unit
def test_ensure_cached_retries_transient_quay_tls_internal_error(
    tmp_path: Path,
) -> None:
    image, _ = _image_tar(tmp_path)
    attempts = 0

    def fetch(*args, mount, timeout):
        nonlocal attempts
        if args[0] == "copy":
            attempts += 1
            if attempts == 1:
                raise RuntimeError(
                    'Get "https://cdn01.quay.io/...": remote error: tls: internal error'
                )
            _image_directory(Path(args[-1].removeprefix("dir:")))
            return b""
        return (tmp_path / "source" / "manifest.json").read_bytes()

    with (
        patch.object(cache, "_skopeo", side_effect=fetch),
        patch.object(cache, "ensure_nika_docker_images"),
        patch.object(cache, "_FETCH_BACKOFF_SEC", (0,)),
    ):
        path = cache.ensure_cached(image)
    assert attempts == 2
    assert cache._tar_is_complete(path, image)


@pytest.mark.unit
def test_helm_concurrent_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import Mock

    from nika.net_env.llmd_lab import lab

    data = io.BytesIO()
    arch = lab._HELM_ARCHITECTURE
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        entry = tarfile.TarInfo(f"linux-{arch}/helm")
        entry.size = 4
        archive.addfile(entry, io.BytesIO(b"helm"))
    payload = data.getvalue()
    monkeypatch.setattr(lab, "cache_dir", lambda: tmp_path)
    monkeypatch.setitem(
        lab._HELM_ARCHIVE_SHA256, arch, hashlib.sha256(payload).hexdigest()
    )
    download = Mock(side_effect=lambda *a, **kw: io.BytesIO(payload))
    monkeypatch.setattr(lab.urllib.request, "urlopen", download)
    with ThreadPoolExecutor(max_workers=4) as pool:
        paths = list(pool.map(lambda _: lab._ensure_helm_binary(), range(4)))
    download.assert_called_once()
    assert len(set(paths)) == 1
    assert paths[0].read_bytes() == b"helm"
    assert paths[0].stat().st_mode & 0o777 == 0o755


@pytest.mark.unit
def test_k3s_node_args_run_k3s_after_the_node_setup() -> None:
    import shlex
    import subprocess

    server = cache.k3s_server_args("--disable servicelb")
    agent = cache.k3s_agent_args("10.0.0.1")
    for args in (server, agent):
        flag, script = shlex.split(args)
        assert flag == "-c"
        assert script.startswith(cache.K3S_ENTRYPOINT_PREFIX)
        assert "mount --make-rshared /" in script
        assert "mountpoint -q /var/lib/kubelet" in script
        assert "mount --make-rshared /var/lib/kubelet" in script
        assert "/var/lib/kubelet/pod-resources" in script
        assert "/var/lib/kubelet/device-plugins" in script
        subprocess.run(["sh", "-n", "-c", script], check=True)
    assert server.endswith('exec /bin/k3s server --disable servicelb"')
    assert "https://10.0.0.1:6443/cacerts" in agent
    assert agent.endswith('exec /bin/k3s agent --disable-default-registry-endpoint"')


@pytest.mark.unit
def test_llmd_helm_downloads_retry_transient_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import subprocess
    import urllib.error
    from unittest.mock import Mock

    from nika.net_env.llmd_lab import lab

    data = io.BytesIO()
    arch = lab._HELM_ARCHITECTURE
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        entry = tarfile.TarInfo(f"linux-{arch}/helm")
        entry.size = 4
        archive.addfile(entry, io.BytesIO(b"helm"))
    payload = data.getvalue()
    monkeypatch.setattr(lab, "cache_dir", lambda: tmp_path)
    monkeypatch.setattr(lab, "_DOWNLOAD_RETRY_BASE_SEC", 0.0)
    monkeypatch.setitem(
        lab._HELM_ARCHIVE_SHA256, arch, hashlib.sha256(payload).hexdigest()
    )
    calls = {"n": 0}

    def flaky_open(*_a, **_kw):
        calls["n"] += 1
        if calls["n"] < 3:
            raise urllib.error.URLError("Network is unreachable")
        return io.BytesIO(payload)

    monkeypatch.setattr(lab.urllib.request, "urlopen", flaky_open)
    helm_path = lab._ensure_helm_binary()
    assert calls["n"] == 3
    assert helm_path.read_bytes() == b"helm"

    chart_bytes = b"chart-archive"
    chart_digest = hashlib.sha256(chart_bytes).hexdigest()
    for name, _ in lab.HELM_CHART_SPECS:
        monkeypatch.setitem(lab._HELM_CHART_SHA256, name, chart_digest)
    pull_calls = {"n": 0}

    def flaky_pull(cmd, **_kw):
        pull_calls["n"] += 1
        if pull_calls["n"] == 1:
            raise subprocess.CalledProcessError(1, cmd)
        out_dir = Path(cmd[-1])
        chart_name = cmd[2].rsplit("/", 1)[-1]
        (out_dir / f"{chart_name}-{lab.AGENTGATEWAY_VERSION}.tgz").write_bytes(
            chart_bytes
        )
        return Mock(returncode=0)

    monkeypatch.setattr(subprocess, "run", flaky_pull)
    charts = lab.ensure_helm_charts()
    assert len(charts) == len(lab.HELM_CHART_SPECS)
    assert pull_calls["n"] == len(lab.HELM_CHART_SPECS) + 1


@pytest.mark.unit
def test_uptime_agent_manifests_write_timestamps_atomically() -> None:
    import yaml

    from nika.config import pkg_path
    from nika.failures.endpoint_application.transport_helpers import (
        _CPU_HTTP_SERVER_SRC,
    )

    compile(_CPU_HTTP_SERVER_SRC, "static-httpd.py", "exec")
    assert "MSG_PEEK" in _CPU_HTTP_SERVER_SRC

    for rel in (
        "net_env/k8s_lab/shared/uptime-agent.yaml",
        "net_env/llmd_lab/controller/k8s/uptime-agent.yaml",
    ):
        docs = list(yaml.safe_load_all(pkg_path(rel).read_text()))
        container = docs[1]["spec"]["template"]["spec"]["containers"][0]
        script = container["args"][0]
        assert "/tmp/last-ok.new && mv /tmp/last-ok.new /tmp/last-ok" in script
        assert "> /tmp/last-ok\n" not in script
        probe = container["readinessProbe"]
        assert probe["timeoutSeconds"] >= 10
        assert probe["initialDelaySeconds"] >= 30
        assert "read -r last < /tmp/last-ok" in probe["exec"]["command"][2]


@pytest.mark.unit
def test_static_httpd_serves_small_objects_ahead_of_bulk_transfers(tmp_path) -> None:
    import threading
    import time
    import urllib.request

    from nika.failures.endpoint_application.transport_helpers import (
        _CPU_HTTP_SERVER_SRC,
    )

    ns: dict[str, object] = {}
    exec(compile(_CPU_HTTP_SERVER_SRC, "static-httpd.py", "exec"), ns)
    (tmp_path / "small.bin").write_bytes(b"s" * (16 * 1024))
    (tmp_path / "large.bin").write_bytes(b"l" * (1024 * 1024))
    ns["DOCROOT"] = str(tmp_path)

    server_cls = ns["_Server"]
    handler_cls = ns["Handler"]
    server = server_cls(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        bulk_resp = urllib.request.urlopen(
            f"http://127.0.0.1:{port}/large.bin", timeout=10
        )
        t0 = time.monotonic()
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/small.bin", timeout=5
        ) as small_resp:
            body = small_resp.read()
        elapsed = time.monotonic() - t0
        bulk_resp.close()
        assert len(body) == 16 * 1024
        assert elapsed < 2.0
    finally:
        server.shutdown()
        server.server_close()
