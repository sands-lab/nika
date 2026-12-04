from collections import Counter
from pathlib import Path
import json

from experiment.llm_config_comparison.specs import environment
from nika.workflows.validation.scenario_spec import ScenarioExperiment

root = Path(__file__).resolve().parents[1]
for key in ("campus-iosxr", "enterprise-iosxr", "clos2-frr"):
    spec = ScenarioExperiment.model_validate_json((root / "full" / key / "spec.json").read_text())
    env = environment(spec)
    print(key, len(env.lab.machines), env.router_roles(), dict(env.native_routers))
    print("segments", Counter(Counter(i.link.name for m in env.lab.machines.values() for i in m.interfaces.values()).values()))
    print("incident", [s.model_dump(exclude={"requirements","runtime_requirements"}) for s in spec.incidents])
    for state in (spec.healthy,spec.runtime_requirements,*[i.requirements for i in spec.incidents],*[i.runtime_requirements for i in spec.incidents]):
        if not state: continue
        print("checks",len(state.intents),Counter(next(x for x in ("route_next_hops", "adjacency", "reachability", "export_policy","as_path") if getattr(i,x,None)) if any(getattr(i,x,None) for x in ("route_next_hops", "adjacency", "reachability","export_policy","as_path")) else i.model_dump(exclude_none=True).keys().__repr__() for i in state.intents))
    for n in env.native_routers:
        print(n,env.native_sources[n][0][:280], env.native_sources[n][1][:500])
