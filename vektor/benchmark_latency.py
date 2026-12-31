"""Opt-in live A/B for an explicitly authorized synthetic meeting; no CRM or history.

Run only with --synthetic to confirm that all input text is synthetic and may
be submitted to the configured Disputa gateway. Output must be a new path.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import tempfile
from pathlib import Path

from .live import LiveFactory
from .pdf_import import read_pdf
from .pipeline import Pipeline


def compare_reference(report, reference, transcript, by_id):
    """Prior live results are a regression reference, not human gold labels."""
    found={(x['utterance_id'],x['quote']):x for x in report['items']}
    expected={(x['utterance_id'],x['quote']):x for x in reference.get('items',[])}
    overlap=found.keys() & expected.keys()
    exact=all(x['quote'] in transcript and all(e['id'] in by_id and e['quote'] in by_id[e['id']].text
              for e in x.get('evidence',[])) for x in report['items'])
    return {'reference_count':len(expected),'reference_quotes_found':len(overlap),
            'same_status':sum(expected[k]['status']==found[k]['status'] for k in overlap),
            'same_kind':sum(expected[k]['kind']==found[k]['kind'] for k in overlap),
            'exact_citations':exact,
            'missing':[expected[k]['quote'] for k in sorted(expected.keys()-found.keys())],
            'added':[found[k]['quote'] for k in sorted(found.keys()-expected.keys())],
            'changes':[{'quote':k[1],'status_reference':expected[k]['status'],'status_actual':found[k]['status'],
                        'kind_reference':expected[k]['kind'],'kind_actual':found[k]['kind']}
                       for k in sorted(overlap) if expected[k]['status']!=found[k]['status'] or expected[k]['kind']!=found[k]['kind']]}


def summarize(rows):
    summary={}
    for profile in ('baseline','optimized'):
        attempts=[r for r in rows if r['profile']==profile]
        completed=[r for r in attempts if r.get('report',{}).get('complete')]
        durations=sorted(r['report']['duration_ms']/1000 for r in completed)
        costs=[r['report']['usage']['cost_usd'] for r in attempts if r.get('report') and r['report']['usage']['cost_usd'] is not None]
        summary[profile]={"attempts":len(attempts),"complete":len(completed),
            "median_s":round(statistics.median(durations),3) if durations else None,
            "p95_nearest_rank_s":round(durations[math.ceil(.95*len(durations))-1],3) if durations else None,
            "range_s":[round(durations[0],3),round(durations[-1],3)] if durations else None,
            "median_calls":statistics.median(r['report']['usage']['call_count'] for r in completed) if completed else None,
            "known_total_cost_usd":round(sum(costs),9),"cost_known_attempts":len(costs),
            "all_completed_citations_exact":bool(completed and all(r['comparison']['exact_citations'] for r in completed)),
            "min_reference_quotes_found":min((r['comparison']['reference_quotes_found'] for r in completed),default=None)}
    return summary


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pdf',type=Path,required=True)
    parser.add_argument('--reference',type=Path,required=True,help='Prior saved report or object containing meeting report')
    parser.add_argument('--output',type=Path,required=True,help='New results JSON, never overwritten if already present')
    parser.add_argument('--runs',type=int,choices=range(1,6),default=5,help='Number of runs per profile')
    parser.add_argument('--synthetic',action='store_true')
    args=parser.parse_args()
    if not args.synthetic:
        parser.error('Explicit --synthetic confirmation is required for live testing.')
    if args.output.exists():
        parser.error('Choose a new output file; existing evaluation data is never overwritten.')
    text=read_pdf(args.pdf.read_bytes())
    reference=json.loads(args.reference.read_text(encoding='utf-8-sig'))
    reference=reference.get('meeting',reference)
    if not isinstance(reference.get('items'),list):
        parser.error('Reference must contain a saved meeting report.')
    pipe=Pipeline();rows=[]
    # The output is exclusively created before any network request. Subsequent
    # updates affect only the new experiment file; no account or CRM is used.
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with args.output.open('x',encoding='utf-8') as f:
        f.write('{}')
    def persist():
        args.output.write_text(json.dumps({'transcript_sha256':hashlib.sha256(text.encode()).hexdigest(),
            'runs':rows,'summary':summarize(rows)},ensure_ascii=False,indent=2),encoding='utf-8')
    with tempfile.TemporaryDirectory() as runtime:
        cache=Path(runtime)/'rule_index.json'; shared=None; factories={}
        def new_factory(profile):
            nonlocal shared
            f=LiveFactory(pipe.fragments,limit_process=False,parallel_workers=3,fast_pipeline=True,
                          optimized_pipeline=profile=='optimized',index_cache_path=cache if profile=='optimized' else None)
            if shared is None: shared=f.shared
            else: f.shared=shared  # maintain pacing/circuit-breaker across both A/B profiles
            return f
        for i in range(args.runs):
            # Alternate order to reduce systematic bias from gateway variability.
            for profile in (('baseline','optimized') if i%2==0 else ('optimized','baseline')):
                if i<2: factories[profile]=new_factory(profile)
                factory=factories[profile]
                row={'profile':profile,'number':i+1,'condition':'cold' if i==0 else 'restart' if i==1 else 'warm'}
                try:
                    report=pipe.analyze(text,mode='live',live=factory.create())
                    row['report']=report;row['comparison']=compare_reference(report,reference,text,pipe.by_id)
                    c=row['comparison']
                    print(f"{profile} #{i+1} {row['condition']}: {report['duration_ms']/1000:.2f}s, "
                          f"calls={report['usage']['call_count']}, complete={report['complete']}, "
                          f"reference={c['reference_quotes_found']}/{c['reference_count']}, exact={c['exact_citations']}",flush=True)
                except Exception as exc:
                    # Do not print credential-bearing requests or provider raw errors.
                    row['error']=type(exc).__name__
                    print(f"{profile} #{i+1}: {type(exc).__name__}",flush=True)
                rows.append(row);persist()
                # No repeated attempts if shared gateway has refused or blocked calls.
                if shared.stopped.is_set() or getattr(shared,'rate_blocked_until',0)>0 or 'error' in row:
                    print('Stopped: gateway/budget/errors require review.',flush=True)
                    return
    print(json.dumps(summarize(rows),ensure_ascii=False,indent=2),flush=True)


if __name__=='__main__': main()
