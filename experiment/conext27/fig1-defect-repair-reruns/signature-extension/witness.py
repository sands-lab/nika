from pathlib import Path
import csv,importlib.util,json,sys

work=Path(__file__).resolve().parent
arm=sys.argv[1]
root=Path("audit-archive/model2")/("gpt61" if arm=="gpt" else "qwen-rerun/think")
spec=importlib.util.spec_from_file_location("archived_matrix",root/"scoring/replay_matrix.py")
matrix=importlib.util.module_from_spec(spec);spec.loader.exec_module(matrix)
from auditlib.detectors import run_trial
from auditlib.trace import load_trial
roots=json.loads((work/"roots.json").read_text())
mapping=list(csv.DictReader((work.parent/"mapping.csv").open()))
for stage in ("fresh","k10"):
 name=f"{arm}_{stage}"
 kb=matrix.load_kb(Path(roots[name]["path"]))
 rows=[r for r in mapping if r["kb_id"]==name and r["mapping_status"]!="none" and r["detector_kinds"]=="text"]
 cases=list(dict.fromkeys(r["case_key"] for r in rows))
 for config in ("codex","qwen","opus"):
  for side in ("pre","post"):
   output={}
   for case in cases:
    ids={r["card_id"] for r in rows if r["case_key"]==case}
    subset=kb.model_copy(update={"issues":[issue for issue in kb.issues if issue.id in ids]})
    for path in sorted((work/"inputs"/f"{config}-{side}"/"trials").glob(case+"__t*")):
     if path.name.startswith("sdn_l3_clos"):
      continue
     trial=load_trial(path)
     calls={s.call_id:s.tool for s in trial.steps if s.kind=="tool_call"}
     result=[]
     for hit in run_trial(subset,trial):
      step=trial.steps[hit.step]
      result.append(dict(id=hit.issue,line=hit.line,tool=step.tool or calls.get(step.call_id,""),kind=step.kind,
                         excerpt=hit.excerpt))
     output[path.name]=dict(hits=result,tools=list(calls.values()))
   (work/f"{name}-{config}-{side}-witness.json").write_text(json.dumps(output))
