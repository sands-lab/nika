"""Environments deploy the netlab configurations rendered from their design."""

import json
from pathlib import Path

import pytest

from nika.config import BENCHMARK_DIR
from nika.net_env.isp.rendered import benchmark_variants
from nika.net_env.net_env_pool import get_net_env_instance
from nika.net_env.synthesis import rendered

pytestmark = pytest.mark.contract


@pytest.mark.parametrize("scenario", ["dc_clos", "campus_lan", "enterprise_branch"])
@pytest.mark.parametrize("size", ["s", "m", "l"])
def test_scenarios_deploy_current_rendered_configs(scenario, size):
    env = get_net_env_instance(scenario, topo_size=size)
    for name, config in rendered.stored_configs(env).items():
        assert env.lab.machines[name].fs.readtext("etc/frr/frr.conf") == config


def test_changed_design_rejects_stale_rendered_configs():
    env = get_net_env_instance("dc_clos", topo_size="s", rendered=False)
    env.routing_design.routers[env.model.leaves[0]].bgp_multipath = 8
    with pytest.raises(rendered.StaleRenderedConfigs, match="stale"):
        rendered.stored_configs(env)


@pytest.fixture
def stored_variant(tmp_path, monkeypatch):
    env = get_net_env_instance("enterprise_branch", topo_size="s", rendered=False)
    configs = rendered.stored_configs(env)
    directory = tmp_path / "s"
    monkeypatch.setattr(rendered, "store", lambda _: directory)
    monkeypatch.setattr(env, "render_netlab_configs", lambda _: configs, raising=False)
    assert rendered.current_configs(env) is None
    rendered.render(env)
    return env, configs, directory


def test_optional_variant_must_be_complete_once_published(stored_variant):
    env, _, directory = stored_variant
    manifest = directory / rendered.MANIFEST
    data = json.loads(manifest.read_text())
    routers = data["routers"]
    extra = directory / f"{routers[0]}.extra.sh"
    extra.write_text("echo extra")
    for change in (
        {"netlab": "other"},
        {"routers": routers[:-1]},
        {"routers": [*routers, routers[0]]},
        {"routers": ["../outside", *routers[1:]]},
        {"scripts": {}},
        {
            "scripts": {
                **data["scripts"],
                routers[0]: [*data["scripts"].get(routers[0], []), "extra"],
            }
        },
        {"scripts": {routers[0]: ["../../outside"]}},
    ):
        manifest.write_text(json.dumps({**data, **change}))
        with pytest.raises(rendered.StaleRenderedConfigs, match="nika env render"):
            rendered.current_configs(env)
        rendered.render(env)
        assert extra.read_text() == "echo extra"
    manifest.unlink()
    with pytest.raises(rendered.StaleRenderedConfigs, match="nika env render"):
        rendered.current_configs(env)


@pytest.mark.parametrize("restore_error", [False, True], ids=["rollback", "backup"])
def test_interrupted_publication_preserves_previous_variant(
    stored_variant, monkeypatch, restore_error
):
    env, configs, directory = stored_variant
    notes = directory / "notes.conf"
    notes.write_text("unmanaged")
    original = {p.name: p.read_bytes() for p in directory.iterdir()}
    configs[next(iter(configs))] = "updated"
    rename = Path.rename

    def interrupt(path, target):
        if target == directory / rendered.MANIFEST:
            raise KeyboardInterrupt
        return rename(path, target)

    def restore(path, target):
        if target == directory / rendered.MANIFEST:
            raise OSError("restore failed")
        return rename(path, target)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "rename", interrupt)
        if restore_error:
            fault.setattr(Path, "replace", restore)
        with pytest.raises(KeyboardInterrupt) as failure:
            rendered.render(env)
    if restore_error:
        (backup,) = directory.parent.glob("*/manifest.json")
        assert str(backup.parent) in " ".join(failure.value.__notes__)
        backup.replace(directory / rendered.MANIFEST)
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == original
    rendered.render(env)
    published = rendered.stored_configs(env)
    assert published == configs and published.scripts == configs.scripts
    assert notes.read_text() == "unmanaged"


def test_render_check_reports_incomplete_variants_together(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from nika.cli.commands.env import env_app

    store = rendered.store
    source = store(get_net_env_instance("dc_clos", topo_size="s", rendered=False))
    (tmp_path / "s").mkdir()
    (tmp_path / "m").mkdir()
    (tmp_path / "s" / rendered.MANIFEST).write_bytes(
        (source / rendered.MANIFEST).read_bytes()
    )
    (tmp_path / "m" / rendered.MANIFEST).write_text("{")
    monkeypatch.setattr(rendered, "store", lambda env: tmp_path / store(env).name)

    result = CliRunner().invoke(env_app, ["render", "--scenario", "dc_clos", "--check"])
    assert result.exit_code == 1
    assert ".conf for dc_clos s" in result.output
    assert "Invalid manifest for dc_clos m" in result.output
    assert "uv run nika env render --scenario dc_clos" in result.output


@pytest.mark.parametrize(
    "scenario",
    sorted(
        path.name
        for path in (BENCHMARK_DIR / "working/pool").glob("isp_*")
        if path.is_dir()
    ),
)
def test_isp_benchmark_variants_deploy_current_rendered_configs(scenario, subtests):
    # Read the candidate files only for selected scenarios, after collection.
    variants = benchmark_variants(scenario)
    assert variants, f"No ISP deployment profiles for {scenario}"
    for options in variants:
        with subtests.test(**options):
            _check_isp_deployment(scenario, options)


def _check_isp_deployment(scenario, options):
    env = get_net_env_instance(scenario, **options)
    if (options.get("device_profile"), options.get("igp")) == ("routeros", "isis"):
        # netlab's RouterOS templates have no IS-IS module; NIKA renders these.
        assert not rendered.renderable(env)
        return
    assert rendered.renderable(env), "netlab must generate every stored ISP variant"
    stored = rendered.stored_configs(env)
    if env.backend == "containerlab":
        from nika.net_env.synthesis.srl_updates import srl_config_document

        stored = {name: srl_config_document(text) for name, text in stored.items()}
        assert env.routing_documents == stored
    else:
        assert env.deployment_configs == stored


_SMALL = {"topo_size": "s"}
_SRL = {"backend": "containerlab", "device_profile": "nokia_srlinux"}


@pytest.mark.parametrize(
    ("scenario", "options"),
    [
        ("dc_clos", _SMALL),
        ("dc_clos", {**_SMALL, **_SRL}),
        ("dc_clos", {**_SMALL, "backend": "containerlab", "device_profile": "sonic"}),
        ("campus_lan", {**_SMALL, "device_profile": "iosxr"}),
        ("enterprise_branch", _SMALL),
        ("isp_abilene_ebgp_rpki", {}),
        ("isp_pdh", {**_SRL, "igp": "isis", "bgp_mode": "ibgp_rr"}),
    ],
)
def test_stored_configs_equal_a_fresh_netlab_generation(
    scenario, options, tmp_path, monkeypatch
):
    """Generator changes outside the design digest also require a new render."""
    pytest.importorskip("netsim")
    env = get_net_env_instance(scenario, rendered=False, **options)
    stored = rendered.stored_configs(env)
    manifest = rendered.store(env) / rendered.MANIFEST
    monkeypatch.setattr(rendered, "store", lambda env: tmp_path)
    generated = rendered.render(env)
    assert (generated / rendered.MANIFEST).read_bytes() == manifest.read_bytes()
    for router, config in stored.items():
        assert (generated / f"{router}.conf").read_bytes() == config.encode()
    for router, scripts in stored.scripts.items():
        for module, script in scripts.items():
            assert (generated / f"{router}.{module}.sh").read_bytes() == script.encode()
