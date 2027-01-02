"""Unit tests for Docker image ensure (build vs pull) and platform pinning."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, get_ident
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from nika.net_env.utils.kathara.docker_files import docker_images as di

pytestmark = pytest.mark.unit

BASE = di.nika_image("base")
ONOS = di.nika_image("onos")
FABRIC = di.nika_image("fabric-controller")
_tag_pinned_image = di._tag_pinned_image


@pytest.fixture(autouse=True)
def _isolate_image_operations(tmp_path, monkeypatch):
    monkeypatch.setattr(di, "cache_dir", lambda: tmp_path)
    monkeypatch.setattr(di, "_IMAGE_LOCK_DIR", tmp_path / "host")
    with (
        patch.object(di, "_local_image_id", side_effect=lambda ref: f"id-{ref}"),
        patch.object(di, "docker_client", return_value=MagicMock()),
        patch.object(di, "_tag_pinned_image"),
    ):
        yield


def test_ensure_builds_local_nika_images_and_pulls_upstream() -> None:
    existing: set[str] = set()

    def fake_exists(image: str) -> bool:
        return image in existing

    def fake_build(image: str, expected_hash: str | None = None) -> None:
        existing.add(image)

    def fake_pull(image: str) -> None:
        existing.add(image)

    with (
        patch.object(di, "image_exists", side_effect=fake_exists),
        patch.object(di, "build_nika_image", side_effect=fake_build) as build,
        patch.object(di, "pull_image", side_effect=fake_pull) as pull,
    ):
        di.ensure_nika_docker_images(
            [BASE, ONOS, di.KATHARA_P4_IMAGE, di.KATHARA_SDN_IMAGE]
        )

    assert sorted(c.args[0] for c in build.call_args_list) == [BASE, ONOS]
    # Digest-pinned build parents are pulled by docker build itself.
    assert sorted(c.args[0] for c in pull.call_args_list) == [
        di.KATHARA_P4_IMAGE,
        di.KATHARA_SDN_IMAGE,
    ]


def test_ensure_builds_local_parent_before_child() -> None:
    existing: set[str] = set()
    order: list[str] = []

    def fake_build(image: str, expected_hash: str | None = None) -> None:
        order.append(image)
        existing.add(image)

    with (
        patch.object(di, "image_exists", side_effect=lambda i: i in existing),
        patch.object(di, "build_nika_image", side_effect=fake_build),
        patch.object(di, "pull_image", side_effect=existing.add),
    ):
        di.ensure_nika_docker_images([FABRIC])

    assert order == [BASE, FABRIC]


@pytest.mark.parametrize("shared_state", [True, False])
def test_parallel_workers_refresh_a_stale_image_once(
    shared_state, monkeypatch, tmp_path
):
    if not shared_state:
        cache = MagicMock()
        cache.__truediv__.side_effect = lambda part: tmp_path / str(get_ident()) / part
        monkeypatch.setattr(di, "cache_dir", lambda cache=cache: cache)

    both_read = Event()
    gate = Barrier(2, action=both_read.set, timeout=10)
    current = "stale"

    def read_hash(image):
        observed = current
        if not both_read.is_set():
            gate.wait()
        return observed

    def build(image, *, expected_hash):
        nonlocal current
        current = expected_hash

    with (
        patch.object(di, "image_exists", return_value=True),
        patch.object(di, "image_build_hash", side_effect=read_hash),
        patch.object(di, "build_nika_image", side_effect=build) as rebuild,
        patch.object(di, "pull_image") as pull,
        ThreadPoolExecutor(2) as workers,
    ):
        futures = [
            workers.submit(di.ensure_nika_docker_images, [BASE]) for _ in range(2)
        ]
        for future in futures:
            future.result()
        rebuild.assert_called_once_with(BASE, expected_hash=di.build_hash(BASE))
        di.ensure_nika_docker_images([BASE], force_rebuild=True)
        assert rebuild.call_count == 2
        pull.assert_not_called()


def test_build_hash_tracks_local_parent_image_id() -> None:
    before = di.build_hash(FABRIC)
    with patch.object(di, "_local_image_id", return_value="newer-nika-base"):
        assert di.build_hash(FABRIC) != before


def test_canonical_image_digest_is_independent_of_docker_store() -> None:
    layers = ["sha256:" + "a" * 64, "sha256:" + "b" * 64]
    classic = SimpleNamespace(
        id="sha256:" + "1" * 64, attrs={"RootFS": {"Layers": layers}}
    )
    containerd = SimpleNamespace(
        id="sha256:" + "2" * 64, attrs={"RootFS": {"Layers": list(layers)}}
    )
    different = SimpleNamespace(
        id="sha256:" + "2" * 64, attrs={"RootFS": {"Layers": layers[:1]}}
    )
    stub = SimpleNamespace(id="sha256:" + "3" * 64, attrs={})

    assert di.canonical_image_digest(classic) == di.canonical_image_digest(containerd)
    assert di.canonical_image_digest(classic).startswith("sha256:")
    assert di.canonical_image_digest(classic) != di.canonical_image_digest(different)
    assert di.canonical_image_digest(stub) == stub.id


def test_build_hash_ignores_nika_tag() -> None:
    # A retag keeps the parent image ID; only the tag differs.
    with patch.object(di, "_local_image_id", return_value="same-nika-base"):
        before = di.build_hash(FABRIC)
    with (
        patch.dict(di._BUILD_ARGS, {di.NIKA_IMAGE_TAG_ARG: "9.9.9"}),
        patch.object(di, "_local_image_id", return_value="same-nika-base"),
    ):
        assert di.dockerfile_parents(FABRIC) == ["nika/base:9.9.9"]
        assert di.build_hash(FABRIC) == before


def test_dockerfile_parents_resolve_args_and_skip_stages() -> None:
    parents = di.dockerfile_parents(ONOS)
    assert parents[0].startswith("onosproject/onos:2.7-latest@sha256:")
    assert parents[1].startswith("eclipse-temurin:11-jre-jammy@sha256:")
    assert parents[2] == di.KATHARA_BASE_IMAGE


def test_nika_onos_dockerfile_disables_zip64_extra_field_validation() -> None:
    text = di._dockerfile_for_image(ONOS).read_text(encoding="utf-8")
    assert "jdk.util.zip.disableZip64ExtraFieldValidation" in text


def test_build_nika_image_uses_docker_cli_for_onos() -> None:
    with (
        patch.object(di.subprocess, "run") as run_cli,
        patch.object(di, "docker_client") as get_client,
    ):
        di.build_nika_image(ONOS)

    run_cli.assert_called_once()
    cmd = run_cli.call_args.args[0]
    assert cmd[0:2] == ["docker", "build"]
    assert "-f" in cmd and "Dockerfile.onos" in cmd
    assert ONOS in cmd
    assert f"--build-arg=NIKA_IMAGE_TAG={di.NIKA_IMAGE_TAG}" in cmd
    assert f"--label={di.IMAGE_LABEL}={ONOS}" in cmd
    assert run_cli.call_args.kwargs["env"]["DOCKER_BUILDKIT"] == "1"
    get_client.assert_not_called()


def test_build_nika_image_omits_platform_for_multiarch_base() -> None:
    fake_client = MagicMock()
    fake_client.images.build.return_value = (MagicMock(), iter([]))

    with patch.object(di, "docker_client", return_value=fake_client):
        di.build_nika_image(BASE)

    kwargs = fake_client.images.build.call_args.kwargs
    assert "platform" not in kwargs
    assert kwargs["buildargs"] == {"NIKA_IMAGE_TAG": di.NIKA_IMAGE_TAG}
    assert kwargs["labels"] == {
        di.IMAGE_LABEL: BASE,
        di.BUILD_HASH_LABEL: di.build_hash(BASE),
    }


def test_build_nika_image_passes_platform_when_configured() -> None:
    fake_client = MagicMock()
    fake_client.images.build.return_value = (MagicMock(), iter([]))
    fake_client.images.get.return_value = SimpleNamespace(
        attrs={"Architecture": "amd64"}
    )

    with (
        patch.object(di, "NIKA_IMAGE_PLATFORMS", {BASE: "linux/amd64"}),
        patch.object(di, "docker_client", return_value=fake_client),
        patch.object(di, "host_can_run_amd64", return_value=True),
    ):
        di.build_nika_image(BASE)

    assert fake_client.images.build.call_args.kwargs["platform"] == "linux/amd64"


def test_ensure_skips_when_all_present_and_current() -> None:
    with (
        patch.object(di, "image_exists", return_value=True),
        patch.object(di, "image_build_hash", side_effect=di.build_hash),
        patch.object(di, "build_nika_image") as build,
        patch.object(di, "pull_image") as pull,
    ):
        di.ensure_nika_docker_images([BASE, di.KATHARA_P4_IMAGE])

    build.assert_not_called()
    pull.assert_not_called()


@pytest.mark.parametrize("same_build", [True, False])
def test_reuse_keeps_other_docker_tags(same_build: bool) -> None:
    client = MagicMock()
    existing = {"nika/base:custom"}
    candidate = MagicMock(
        tags=list(existing),
        labels={
            di.BUILD_HASH_LABEL: di.build_hash(BASE) if same_build else "different",
        },
    )
    client.images.list.return_value = [candidate]

    def add_tag(repo, tag):
        existing.add(f"{repo}:{tag}")
        return True

    candidate.tag.side_effect = add_tag
    with (
        patch.object(di, "docker_client", return_value=client),
        patch.object(di, "image_exists", side_effect=existing.__contains__),
        patch.object(
            di,
            "image_build_hash",
            side_effect=lambda ref: di.build_hash(ref) if ref in existing else None,
        ),
        patch.object(
            di, "build_nika_image", side_effect=lambda name, **kw: existing.add(name)
        ) as build,
    ):
        di.ensure_nika_docker_images([BASE])
    assert existing == {BASE, "nika/base:custom"}
    client.images.remove.assert_not_called()
    assert candidate.tag.called == same_build
    assert build.called != same_build


def test_ensure_raises_if_still_missing() -> None:
    with (
        patch.object(di, "image_exists", return_value=False),
        patch.object(di, "build_nika_image"),
        patch.object(di, "pull_image"),
    ):
        with pytest.raises(RuntimeError, match="Failed to ensure"):
            di.ensure_nika_docker_images([BASE])


@pytest.fixture(scope="module")
def deployed_images():
    """Discover the static inventory once for the three read-only checks."""
    from nika.workflows.setup.images import runtime_images

    return frozenset(runtime_images())


def test_every_deployed_image_is_pinned(deployed_images) -> None:
    """Benchmark reproducibility: no floating upstream tag, nika/* on the release tag."""
    from nika.agents.sandbox.templates import TEMPLATE_IMAGES
    from nika.workflows.setup.images import build_parent_images

    images = {
        *deployed_images,
        *build_parent_images(),
        *TEMPLATE_IMAGES.values(),
    }
    for image in sorted(images):
        if image.startswith(di.NIKA_IMAGE_PREFIX):
            assert image == f"{di.image_repository(image)}:{di.NIKA_IMAGE_TAG}"
        else:
            assert "@sha256:" in image, f"{image} is not pinned by digest"


def test_static_lab_confs_use_deployed_images(deployed_images) -> None:
    """Kathara lab.conf files cannot be templated; keep them on the deployed refs."""
    import re

    from nika.config import REPO_ROOT

    for conf in sorted((REPO_ROOT / "src/nika/net_env").rglob("lab.conf")):
        text = conf.read_text(encoding="utf-8")
        for image in re.findall(r'\[image\]="([^"]+)"', text):
            assert image in deployed_images, f"{conf.relative_to(REPO_ROOT)}: {image}"


def test_tag_pinned_image_names_the_pinned_version() -> None:
    """Kathara reads a machine's image tag; a digest pull leaves none."""
    fake_client = MagicMock()
    ids = {di.KATHARA_P4_IMAGE: "pinned", "kathara/p4:latest": None}
    with (
        patch.object(di, "docker_client", return_value=fake_client),
        patch.object(di, "_local_image_id", side_effect=ids.get),
    ):
        _tag_pinned_image(di.KATHARA_P4_IMAGE)
        ids["kathara/p4:latest"] = "pinned"
        _tag_pinned_image(di.KATHARA_P4_IMAGE)

    fake_client.images.get.assert_called_once_with(
        "kathara/p4@" + di.KATHARA_P4_IMAGE.split("@", 1)[1]
    )
    fake_client.images.get.return_value.tag.assert_called_once_with(
        "kathara/p4", tag="latest"
    )


@pytest.mark.parametrize(
    ("image", "reference"),
    [
        (
            "docker/sandbox-templates:shell-docker@sha256:abc",
            "docker/sandbox-templates@sha256:abc",
        ),
        (
            "registry.example:5000/image:tag@sha256:abc",
            "registry.example:5000/image@sha256:abc",
        ),
        ("alpine:3.22", "alpine:3.22"),
    ],
)
def test_docker_api_uses_digest_without_tag(image, reference):
    client = MagicMock()
    with patch.object(di, "docker_client", return_value=client):
        assert di.image_exists(image)
        di.image_architecture(image)
        di.pull_image(image)
    assert [call.args for call in client.images.get.call_args_list] == [
        (reference,),
        (reference,),
    ]
    client.images.pull.assert_called_once_with(reference)


def test_prepare_and_prune_cover_all_local_builds(deployed_images) -> None:
    from nika.net_env.isp.identity import ISP_NAMED_SPECIALS
    from nika.net_env.net_env_pool import get_net_env_instance
    from nika.workflows.setup.images import owned_images

    for name in ("isp_abilene", *sorted(ISP_NAMED_SPECIALS)):
        env = get_net_env_instance(name, backend="kathara")
        assert (
            set(env.DEFAULT_HOST_IMAGES) == env._collect_lab_images() <= deployed_images
        ), name

    assert (
        set(di.all_image_dockerfiles())
        <= deployed_images
        <= set(owned_images(deployed_images))
    )


def test_prune_preserves_pinned_images_listed_as_tags(monkeypatch) -> None:
    from nika.workflows.setup import images

    repo = "ghcr.io/nokia/srlinux"
    pinned = f"{repo}:24.10@sha256:{'a' * 64}"
    digest = di.docker_image_ref(pinned)
    parent = f"rancher/k3s:v1@sha256:{'b' * 64}"
    client = MagicMock()
    client.images.list.side_effect = [
        [
            SimpleNamespace(
                id="srl",
                tags=[f"{repo}:24.10", digest, f"{repo}:old"],
                attrs={"RepoDigests": [digest]},
            ),
            SimpleNamespace(id="parent", tags=[parent], attrs={}),
        ],
        [],
    ]
    monkeypatch.setattr(images, "docker_client", lambda: client)
    images._prune_stale_images([pinned, parent])

    client.images.remove.assert_called_once_with(f"{repo}:old")


def test_install_keeps_tagged_engines_and_local_builds(monkeypatch):
    from nika.workflows.setup import images

    docker = MagicMock()
    tags = ["nika/benchmark-engine:abcdef123456", "nika/base:custom"]
    built = [MagicMock(tags=[ref], attrs={}) for ref in tags]
    docker.images.list.side_effect = [built, []]
    monkeypatch.setattr(images, "docker_client", lambda: docker)
    assert images._prune_stale_images([BASE]) == []
    docker.images.remove.assert_not_called()


def test_cold_import_resolves_scenario_routinator_dockerfile() -> None:
    """Importing docker_images without net_env_pool must still find nika/routinator."""
    import subprocess
    import sys

    probe = (
        "import sys; "
        "from nika.net_env.utils.kathara.docker_files import docker_images as di; "
        "assert 'nika.net_env.net_env_pool' not in sys.modules; "
        "img = di.nika_image('routinator'); "
        "assert img in di.all_image_dockerfiles(), di.all_image_dockerfiles(); "
        "assert di._dockerfile_for_image(img).is_file()"
    )
    subprocess.run([sys.executable, "-c", probe], check=True)


def test_pull_image_uses_sonic_mirror_and_tags_local_name() -> None:
    from nika.platforms.sonic.common import IMAGE as SONIC_IMAGE
    from nika.platforms.sonic.common import SOURCE_IMAGE as SONIC_SOURCE_IMAGE

    client = MagicMock()
    client.images.get.return_value.attrs = {"Architecture": "amd64"}
    client.images.get.return_value.tag.return_value = True
    with (
        patch.object(di, "docker_client", return_value=client),
        patch.object(di, "_require_platform_support"),
    ):
        di.pull_image(SONIC_IMAGE)

    client.images.pull.assert_called_once_with(
        di.docker_image_ref(SONIC_SOURCE_IMAGE), platform="linux/amd64"
    )
    repo, tag = SONIC_IMAGE.split(":", 1)
    client.images.get.return_value.tag.assert_called_once_with(repo, tag=tag)
