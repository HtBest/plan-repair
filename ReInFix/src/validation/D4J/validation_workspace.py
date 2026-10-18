"""Configure isolated validation directories for both original validators."""
import json
import os
from pathlib import Path
import shutil


def validation_root():
    return Path(os.environ.get('REINFIX_VALIDATION_ROOT',str(Path(__file__).resolve().parents[3]/'.runtime/validation'))).resolve()


def checked_child(path):
    child=Path(path).resolve();root=validation_root()
    if not child.is_relative_to(root) or child==root:raise ValueError('Validation path must be below configured root')
    return child


def clean_workspace(path):
    child=checked_child(path)
    if child.exists():shutil.rmtree(child)
    child.mkdir(parents=True)


def configure(dataset,output):
    root=validation_root();root.mkdir(parents=True,exist_ok=True)
    (root/'config.json').write_text(json.dumps({'dataset_path':str(Path(dataset).resolve()),'output_path':str(Path(output).resolve())}))
