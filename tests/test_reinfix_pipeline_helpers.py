import json
import ast
import builtins
from pathlib import Path


def test_single_function_reinfix_dataset_loader_uses_open_handle():
    root=Path(__file__).resolve().parents[1]
    source=(root/'ReInFix/src/reinfix_pipeline.py').read_text()
    tree=ast.parse(source)
    function=next(node for node in tree.body if isinstance(node,ast.FunctionDef) and node.name=='_load_dataset')
    module=ast.Module(body=[ast.parse('from __future__ import annotations').body[0],function],type_ignores=[])
    namespace={'json':json,'Path':Path,'open':builtins.open}
    exec(compile(ast.fix_missing_locations(module),'reinfix_pipeline_helper.py','exec'),namespace)
    path=root/'../tmp/reinfix-loader-fixture.json'
    try:
        path.write_text(json.dumps({'Csv-11': {'functions': []}}))
        assert namespace['_load_dataset'](path)['Csv-11']['functions']==[]
    finally:
        path.unlink(missing_ok=True)


def test_reinfix_validators_save_plausible_files_from_absolute_paths():
    root=Path(__file__).resolve().parents[1]
    sf=(root/'ReInFix/src/validation/D4J/sf_val_d4j.py').read_text()
    mf=(root/'ReInFix/src/validation/D4J/mf_val_d4j.py').read_text()
    assert 'Path(__file__).resolve().parent / "sf-plausible"' in sf
    assert 'Path(__file__).resolve().parent / "mf-plausible"' in mf
