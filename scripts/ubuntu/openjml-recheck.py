"""Re-run only the OpenJML check for a stored contract: openjml-recheck.py PREP CONTRACT OUT"""
import json,sys
from pathlib import Path
sys.path.insert(0,str(Path.home()/'brief/project/plan-repair'))
from formal_spec.models import evidence_from_dict,FormalSpecBundle
from formal_spec.source import SourceIndex
from formal_spec.validation.checker import openjml_check
b=evidence_from_dict(json.loads((Path(sys.argv[1])/'evidence.json').read_text()))
s=FormalSpecBundle.from_dict(json.loads(Path(sys.argv[2]).read_text()))
st,r=openjml_check(s,b,SourceIndex(b.source_roots),Path(sys.argv[3]))
print(st.value,r[-1500:])
