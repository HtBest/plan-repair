"""Formal-contract acceptance diagnostic on prepared development/pilot defects.

  spec-diagnostic.py PREP_ROOT OUT CONFIG [--bugs A,B] [--workers N] [--steps N]
Uses existing preparation outputs (PREP_ROOT/<bug>/prep) and the shared CleanAI
campaign ledger through the budget gateway. Repair effectiveness is NOT measured.
"""
import argparse
import concurrent.futures
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path.home() / 'brief/project/plan-repair'
sys.path.insert(0, str(ROOT))
from formal_spec.experiments.campaign_budget import CampaignBudget
from formal_spec.experiments.freeze import source_snapshot, analysis_digest
from formal_spec.experiments.gateway import budget_gateway
from formal_spec.llm import OpenAIClient
from formal_spec.models import evidence_from_dict, DependencySlice
from formal_spec.pipeline import Pipeline, save
from formal_spec.validation.runtime import Defects4JRunner


def worker(bug, prep_root, out, config, steps, attempts):
    dest = out / bug;dest.mkdir(parents=True, exist_ok=False)
    prep = prep_root / bug / 'prep'
    bundle = evidence_from_dict(json.loads((prep / 'evidence.json').read_text()))
    dependency = DependencySlice(**json.loads((prep / 'dependencies.json').read_text()))
    campaign = CampaignBudget(Path(config['campaign_ledger']), config['campaign_budget_usd'], config['provider']['base_url'])
    started = time.monotonic()
    with budget_gateway(config['model'], 20_000_000, config['prices_per_million'], float('inf'), dest / 'api-usage.json', provider=config['provider'], campaign=campaign) as (base, ledger):
        os.environ['OPENAI_API_KEY'] = 'project-local-gateway'
        client = OpenAIClient(config['model'], max_tokens=16000, base_url=base)
        result = Pipeline(client, client, dest / 'spec', max_attempts=attempts, runner=Defects4JRunner(Path(bundle.workspace)), agent_steps=steps).run(bundle, dependency)
    blocking = []
    final = Path(result['artifact_dir']) / (str(result['attempts_used']) + '-validation.json')
    if final.exists():
        blocking = [{'check': c['check'], 'status': c['status'], 'clause': c['clause_id'], 'reason': c['reason'][:400]} for c in json.loads(final.read_text())['checks'] if c['status'] in ('FAIL', 'UNKNOWN')]
    row = {'bug_id': bug, 'success': result['success'], 'failure_reason': result['failure_reason'], 'attempts_used': result['attempts_used'],
           'agent_steps': sum(a.get('steps', 0) for a in result['attempts']), 'elapsed_seconds': round(time.monotonic() - started),
           'chat_requests': sum(r['kind'] == 'chat' and r['status'] == 200 for r in ledger.requests), 'accounted_cost_usd': round(ledger.cost, 4),
           'cost_exact': ledger.exact, 'artifact_dir': result['artifact_dir'], 'final_blocking': blocking}
    save(dest / 'summary.json', row)
    return row


def main():
    p = argparse.ArgumentParser()
    p.add_argument('prep_root', type=Path);p.add_argument('out', type=Path);p.add_argument('config', type=Path)
    p.add_argument('--bugs');p.add_argument('--workers', type=int, default=4);p.add_argument('--steps', type=int, default=40);p.add_argument('--attempts', type=int, default=2)
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=False)
    config = json.loads(a.config.read_text())
    manifest = json.loads((ROOT / 'experiments/manifests/defects4j-v1.json').read_text())
    bugs = a.bugs.split(',') if a.bugs else [r['bug_id'] for s in ('development', 'pilot') for r in manifest['datasets'][s]]
    bugs = [b for b in bugs if (a.prep_root / b / 'prep/evidence.json').exists()]
    snapshot = source_snapshot()
    save(a.out / 'provenance.json', {'source_digest': snapshot['sha256'], 'analysis_jar_sha256': analysis_digest(), 'config': config,
                                     'bugs': bugs, 'agent_steps': a.steps, 'attempts': a.attempts, 'scope': 'formal contract acceptance diagnostic; not repair effectiveness'})
    results = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=a.workers) as pool:
        tasks = {pool.submit(worker, b, a.prep_root, a.out, config, a.steps, a.attempts): b for b in bugs}
        for future in concurrent.futures.as_completed(tasks):
            try:row = future.result()
            except Exception as exc:row = {'bug_id': tasks[future], 'success': False, 'failure_reason': 'INFRASTRUCTURE_FAILURE', 'error': repr(exc)[:2000]}
            results.append(row)
            print(json.dumps({k: v for k, v in row.items() if k != 'final_blocking'}), flush=True)
            save(a.out / 'summary.json', {'planned': len(bugs), 'completed': len(results), 'accepted': sum(r['success'] for r in results), 'results': results})
    save(a.out / 'summary.json', {'planned': len(bugs), 'completed': len(results), 'accepted': sum(r['success'] for r in results),
                                  'source_digest': snapshot['sha256'], 'source_unchanged': source_snapshot()['sha256'] == snapshot['sha256'], 'results': results})


if __name__ == '__main__':main()
