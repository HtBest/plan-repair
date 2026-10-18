"""Runtime-check one stored contract against a prepared real defect.

  runtime-real.py PREP_DIR CONTRACT_JSON OUT_DIR
PREP_DIR is a `formal_spec.cli prepare` output (evidence.json); no model calls.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path.home() / 'brief/project/plan-repair'))
from formal_spec.models import evidence_from_dict, FormalSpecBundle
from formal_spec.source import SourceIndex
from formal_spec.validation.runtime import runtime_check, old_type_resolver, Defects4JRunner

prep, contract, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
out.mkdir(parents=True, exist_ok=False)
bundle = evidence_from_dict(json.loads((prep / 'evidence.json').read_text()))
bundle.metadata['triggers'] = [p['trigger'] for p in bundle.metadata.get('per_test', [])]
spec = FormalSpecBundle.from_dict(json.loads(contract.read_text()))
index = SourceIndex(bundle.source_roots)
resolve = old_type_resolver(bundle)
checks = runtime_check(spec, bundle, index, Defects4JRunner(Path(bundle.workspace)), out, lambda m, ex: resolve(m, ex, out / 'types'))
for c in checks:print(c.clause_id, c.check, c.status.value, c.reason[:300])
