"""Check recorded headline results without altering the packaged data."""
import csv
import json
from collections import Counter
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]

def rows(name):
    with (BASE/name).open(newline='') as stream:
        return list(csv.DictReader(stream))

def funnel(name, case=None):
    return next(r for r in rows(name) if r['group']=='all' and (case is None or r.get('scenario')==case))

def fields(row,*keys):
    return tuple(int(row[k]) for k in keys)

def main():
    original=funnel('tables/funnel.csv')
    assert fields(original,'trials','fault_resource_rows','s2_yes','s2_no','s2_unclear','s2_failure')==(1260,1260,657,525,77,1)
    assert fields(original,'first_failure_s2','first_failure_denominator','s2_yes_s3_or_s4_no')==(293,1260,80)
    sensitivity=funnel('tables/opus_validation/sensitivity/funnel.csv','adjudication_80')
    assert fields(sensitivity,'first_failure_s2','first_failure_denominator','s2_yes','s2_yes_s3_or_s4_no')==(300,1260,695,97)
    historical=funnel('tables/opus_validation/historical_s2/funnel.csv','historical_witnesses')
    assert fields(historical,'first_failure_s2','first_failure_denominator','s2_yes','s2_yes_s3_or_s4_no')==(278,1260,692,102)
    adjudication=rows('labels/opus_validation/adjudication/adjudication.csv')
    assert Counter(r['final'] for r in adjudication)=={'yes':55,'no':25}
    assert len(rows('labels/opus_validation/labels.csv'))==377
    blind=json.loads((BASE/'tables/opus_validation/metrics.json').read_text())
    assert [(round(m['precision']['point']*100,1), round(m['recall']['point']*100,1),round(m['kappa_all_known'],3)) for m in blind]==[(97.8,91.4,.643),(98.7,80.4,.764)]
    assert len(rows('labels/opus_validation/window_review/final_result_index.csv'))==50
    window=json.loads((BASE/'tables/opus_validation/window_review/summary.json').read_text())['all']['confirmed_window_recovery']
    assert (window['sample_events'],window['sample_denominator'],round(window['point']*100,1))==(3,50,5.9)
    index=rows('labels/gpt_6_1_sol/wp5/result_index.csv')
    assert Counter(r['s2'] for r in index)=={'yes':48,'no':34,'unclear':17}
    assert sum(len(json.loads(r['evidence_rows'])) for r in index)==224
    intervals=rows('tables/harness/wp5/rca_summary.csv')
    assert len(intervals)==5
    assert [round(float(intervals[0][f])*100,2) for f in ('mean_delta','ci_low','ci_high')]==[-13.37,-22.61,-3.93]
    assert all(float(r['ci_low'])<0<float(r['ci_high']) for r in intervals if r['model']=='GPT-6.1-sol')
    f=rows('tables/harness/wp5/funnel.csv')
    assert len(f)==10 and all(r['s2_pending']=='0' for r in f)
    changes=rows('labels/conflict_check/revised_final_labels.csv')
    assert Counter(r['revised_final_s2'] for r in changes)=={'yes':12,'no':7}
    assert sum(r['prior_final_changed']=='true' for r in changes)==9
    c19=rows('tables/sensitivity/conflict_check/main_funnel.csv')
    revised=next(r for r in c19 if r['variant']=='primary_conflict19' and r['group']=='all')
    assert fields(revised,'first_failure_s2','first_failure_denominator','s2_yes','s2_yes_s3_or_s4_no')==(292,1260,666,84)
    paired=rows('tables/sensitivity/conflict_check/harness_delta.csv')
    assert all(r['delta_first_failure_s2']=='0' for r in paired)
    print('Conflict overlay first S2 loss and downstream miss:',revised['first_failure_s2'],revised['s2_yes_s3_or_s4_no'])
    print('Primary first S2 loss and downstream miss:', original['first_failure_s2'], original['s2_yes_s3_or_s4_no'])
    print('Historical first S2 loss and downstream miss:',historical['first_failure_s2'],historical['s2_yes_s3_or_s4_no'])
    print('Weighted window omission estimate:', round(window['point']*100,1),'percent')
    for item in intervals:
        print(item['model'],item['comparison'],item['paired_tasks'],*[round(float(item[k])*100,2) for k in ('mean_delta','ci_low','ci_high')])
    print('Verified the recorded counts and all headline table inputs.')

if __name__=='__main__':
    main()
