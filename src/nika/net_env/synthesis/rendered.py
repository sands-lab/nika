"""Deploy router configurations that netlab generated offline from the design.

``nika env render`` compiles each variant of an environment's routing design
with netlab and stores every router's configuration under the environment's
``rendered/<variant>`` directory, with a digest of the netlab input and
version. At startup the environment recomputes the digest without running
netlab and deploys the stored configurations; a changed design must be
rendered again.

Environments that build their lab from a :class:`RoutingDesign` use the
defaults here. Other environments provide the same hooks as methods:
``rendered_parts()``, ``netlab_renderable()``, ``netlab_render_input()``,
``render_netlab_configs(directory)`` and the class method
``rendered_variants(scenario)``.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, Field, model_validator

from nika.config import pkg_path
from nika.net_env.synthesis.configuration import RouterConfigs
from nika.utils.errors import NikaScenarioError

MANIFEST = "manifest.json"
_Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")]


class StaleRenderedConfigs(NikaScenarioError, ValueError):
    """The stored configurations are missing, incomplete or out of date."""

    http_status = 500


def _read(path: Path) -> str:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise OSError(f"Expected regular file: {path}")
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"Empty rendered file: {path}")
    return text


class _Manifest(BaseModel, extra="forbid"):
    digest: str
    netlab: str
    routers: list[_Name] = Field(min_length=1)
    scripts: dict[_Name, list[_Name]] = Field(default_factory=dict)

    @property
    def files(self) -> set[str]:
        return {f"{name}.conf" for name in self.routers} | {
            f"{name}.{module}.sh"
            for name, modules in self.scripts.items()
            for module in modules
        }

    @model_validator(mode="after")
    def check_inventory(self):
        if not self.scripts.keys() <= set(self.routers) or not all(
            self.scripts.values()
        ):
            raise ValueError("Scripts must belong to a declared router")
        if len(self.files) != len(self.routers) + sum(map(len, self.scripts.values())):
            raise ValueError("Duplicate rendered filename")
        return self

    def check_design(self, topology: dict) -> None:
        if "nodes" not in topology:
            return
        if set(self.routers) != set(topology["nodes"]):
            raise ValueError("Router inventory differs from the design")
        expected = {
            (endpoint["node"], f"tunnel.{mode}")
            for link in topology.get("links", ())
            if (mode := link.get("tunnel", {}).get("mode"))
            for endpoint in link["interfaces"]
        }
        if expected != {(r, m) for r, modules in self.scripts.items() for m in modules}:
            raise ValueError("Script inventory differs from the design")

    @classmethod
    def read(cls, directory: Path):
        return cls.model_validate_json(_read(directory / MANIFEST))


@contextmanager
def _bundle_lock(directory: Path, mode: int):
    # Lock the parent so a first publish and optional readers share the same
    # lock even before the variant exists. Readers never need write access.
    fd = os.open(directory.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, mode)
        if directory.is_symlink():
            raise OSError(f"Expected a rendered variant directory: {directory}")
        yield
    finally:
        os.close(fd)


def variant(env) -> str:
    """Name the deployment variant whose configurations are stored."""
    return store(env).name


def store(env) -> Path:
    if hasattr(env, "rendered_parts"):
        return pkg_path("net_env", *env.rendered_parts())
    profile = getattr(env, "device_profile", None) or "frr"
    name = env.topo_size + ("" if profile == "frr" else f"-{profile}")
    return pkg_path("net_env", env.LAB_NAME, "rendered", name)


def renderable(env) -> bool:
    """Whether netlab generates every router of this deployment."""
    if hasattr(env, "netlab_renderable"):
        return env.netlab_renderable()
    from nika.net_env.native_routers import native_validation

    return all(
        native_validation(profile).netlab_device is not None
        for profile in getattr(env, "native_routers", {}).values()
    )


def _design(env) -> tuple[str, dict]:
    """Hash exactly the input used for rendering and retain its node inventory."""
    from nika.net_env.synthesis.netlab import NETLAB_VERSION

    if hasattr(env, "netlab_render_input"):
        data = env.netlab_render_input()
        payload = json.dumps(data, sort_keys=True, default=str)
        topology = data.get("topology", data) if isinstance(data, dict) else {}
    else:
        from nika.net_env.synthesis.netlab_kathara import kathara_topology

        topology, _ = kathara_topology(env)
        payload = json.dumps(topology, sort_keys=True, default=str)
        payload += f"\n{sorted(env.routing_design.routers.items())!r}"
    digest = hashlib.sha256(f"{NETLAB_VERSION}\n{payload}".encode()).hexdigest()
    return digest, topology if isinstance(topology, dict) else {}


def _publish(directory: Path, files: dict[str, str], digest: str) -> None:
    """Stage every byte first, then replace only files owned by these manifests."""
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as work:
        staged = Path(work) / "new"
        staged.mkdir()
        for name, text in files.items():
            if not text.strip():
                raise ValueError(f"Empty rendered file: {name}")
            (staged / name).write_text(text, encoding="utf-8")

        with _bundle_lock(directory, fcntl.LOCK_EX):
            if not directory.exists():
                staged.rename(directory)
                return
            try:
                old = _Manifest.read(directory)
            except (FileNotFoundError, ValueError):
                old = None
            # Only a design change can retire files. Repair a damaged
            # inventory without deleting unrelated paths it claims to own.
            owned = (
                old.files | {MANIFEST} if old and old.digest != digest else set(files)
            )
            targets = owned | files.keys()
            existing = [p for p in directory.iterdir() if p.name in targets]
            for path in existing:
                if path.name not in owned or not stat.S_ISREG(path.lstat().st_mode):
                    raise FileExistsError(f"Refusing to overwrite {path}")

            # A failed restore must survive cleanup of the staging area.
            previous = Path(tempfile.mkdtemp(dir=directory.parent, prefix=".backup-"))
            try:
                for path in existing:
                    path.rename(previous / path.name)
                for name in files:
                    (staged / name).rename(directory / name)
            except BaseException as exc:
                for name in targets:
                    try:
                        if (previous / name).exists():
                            (previous / name).replace(directory / name)
                        elif name in files and not (staged / name).exists():
                            (directory / name).unlink(missing_ok=True)
                    except OSError as error:
                        exc.add_note(
                            f"Could not restore {name} from {previous}: {error}"
                        )
                try:
                    previous.rmdir()
                except OSError as error:
                    exc.add_note(f"Backup retained at {previous}: {error}")
                raise
            shutil.rmtree(previous)


def render(env) -> Path:
    """Generate the variant's configurations with netlab and store them."""
    from nika.net_env.synthesis.netlab import NETLAB_VERSION

    with tempfile.TemporaryDirectory() as work:
        if hasattr(env, "render_netlab_configs"):
            configs = env.render_netlab_configs(Path(work))
        else:
            from nika.net_env.synthesis.netlab_kathara import generate_kathara_configs

            configs = generate_kathara_configs(env, None, Path(work))
    scripts = getattr(configs, "scripts", {})
    digest, topology = _design(env)
    manifest = _Manifest(
        digest=digest,
        netlab=NETLAB_VERSION,
        routers=sorted(configs),
        scripts={name: sorted(m) for name, m in sorted(scripts.items())},
    )
    manifest.check_design(topology)
    files = {f"{name}.conf": text for name, text in configs.items()}
    for name, modules in scripts.items():
        for module, script in modules.items():
            files[f"{name}.{module}.sh"] = script
    files[MANIFEST] = (
        manifest.model_dump_json(indent=2, exclude_defaults=True, ensure_ascii=True)
        + "\n"
    )
    directory = store(env)
    _publish(directory, files, digest)
    return directory


def _load(env, *, required: bool) -> RouterConfigs | None:
    from nika.net_env.synthesis.netlab import NETLAB_VERSION

    directory = store(env)
    scenario = getattr(env, "scenario_id", None) or env.LAB_NAME
    label = f"{scenario} {directory.name}"
    command = f"run `uv run nika env render --scenario {scenario}`"

    try:
        with _bundle_lock(directory, fcntl.LOCK_SH):
            if not required and not directory.exists():
                return None
            manifest = _Manifest.read(directory)
            digest, topology = _design(env)
            if manifest.netlab == NETLAB_VERSION and manifest.digest == digest:
                manifest.check_design(topology)
                return RouterConfigs(
                    {
                        name: _read(directory / f"{name}.conf")
                        for name in manifest.routers
                    },
                    scripts={
                        name: {m: _read(directory / f"{name}.{m}.sh") for m in modules}
                        for name, modules in manifest.scripts.items()
                    },
                )
    except FileNotFoundError as exc:
        if exc.filename == str(directory.parent) and not required:
            return None
        name = Path(exc.filename).name
        problem = (
            "No rendered configurations" if name == MANIFEST else f"Missing {name}"
        )
        raise StaleRenderedConfigs(f"{problem} for {label}; {command}") from exc
    except (OSError, UnicodeError) as exc:
        raise StaleRenderedConfigs(
            f"Unreadable configurations for {label}; {command}"
        ) from exc
    except ValueError as exc:
        raise StaleRenderedConfigs(f"Invalid manifest for {label}; {command}") from exc
    raise StaleRenderedConfigs(
        f"Rendered configurations for {label} are stale; {command}"
    )


def stored_configs(env) -> RouterConfigs:
    """Read a single complete generation or raise if it is missing or stale."""
    configs = _load(env, required=True)
    assert configs is not None
    return configs


def stores_configs(scenario: str) -> bool:
    """Whether the scenario's environment can deploy stored configurations."""
    from importlib import import_module

    from nika.net_env.net_env_pool import list_all_net_envs

    spec = list_all_net_envs()[scenario]
    env_cls = getattr(import_module(spec.module), spec.class_name)
    return getattr(env_cls, "STORES_RENDERED_CONFIGS", False)


def rendered_variants(env_cls, scenario: str) -> list[dict]:
    """Deployment options of every variant whose configurations are stored."""
    if hasattr(env_cls, "rendered_variants"):
        return env_cls.rendered_variants(scenario)
    from nika.net_env.native_routers import native_validation

    variants = [{"topo_size": size} for size in ("s", "m", "l")]
    for profile in getattr(env_cls, "NATIVE_PROFILE_ROLES", {}):
        if native_validation(profile).netlab_device is None:
            continue
        sizes = getattr(env_cls, "NATIVE_PROFILE_SIZES", {}).get(
            profile, ("s", "m", "l")
        )
        variants += [{"topo_size": size, "device_profile": profile} for size in sizes]
    from nika.net_env.net_env_pool import (
        list_all_net_envs,
        scenario_containerlab_device_profiles,
    )

    sizes = list_all_net_envs()[scenario].topo_size
    for profile in scenario_containerlab_device_profiles(scenario):
        variants += [
            {"backend": "containerlab", "topo_size": size, "device_profile": profile}
            for size in (sizes if isinstance(sizes, list) else (None,))
        ]
    return variants


def current_configs(env, *, required: bool = False) -> RouterConfigs | None:
    """Load renderable variants, allowing absent bundles unless required."""
    return _load(env, required=required) if renderable(env) else None


def use_rendered_configs(env, *, required: bool = True) -> bool:
    """Deploy the stored netlab configurations instead of NIKA's rendering.

    With ``required=False``, a variant without stored configurations keeps
    NIKA's rendering; stale configurations still raise. Returns whether the
    stored configurations were deployed.
    """
    configs = current_configs(env, required=required)
    if configs is None:
        return False
    from nika.net_env.synthesis.configuration import apply_routing_configs

    apply_routing_configs(env, configs)
    return True


def deploy_netlab_scripts(env, parameters=None) -> None:
    """Install netlab's Linux scripts on routers whose configuration NIKA renders.

    Routers that netlab configures partly in Linux, such as WireGuard tunnel
    endpoints, need these scripts whichever generator renders the routing.
    """
    from nika.net_env.synthesis.configuration import NETLAB_SCRIPT_DIR
    from nika.net_env.synthesis.netlab_kathara import generate_kathara_configs

    native = getattr(env, "native_routers", {})
    if not any(
        interface.wireguard
        for router in env.routing_design.routers.values()
        if router.name not in native
        for interface in router.interfaces
    ):
        return
    with tempfile.TemporaryDirectory() as work:
        scripts = generate_kathara_configs(env, parameters, Path(work)).scripts
    for name, modules in scripts.items():
        for module, script in modules.items():
            env.lab.machines[name].create_file_from_string(
                script, f"{NETLAB_SCRIPT_DIR}/{module}.sh"
            )
