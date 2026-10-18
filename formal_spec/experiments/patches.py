"""Normalize ReInFix method replacements to auditable unified production diffs."""
import difflib
from pathlib import Path


def replacement_diff(workspace: Path,entry: dict,patch,variant: str):
    if variant=='sf':edits=[(entry['loc'],entry['start'],entry['end'],patch)]
    else:edits=[(f['path'],f['start_loc'],f['end_loc'],patch[str(i)]) for i,f in enumerate(entry['functions'],1)]
    grouped={}
    for file,start,end,code in edits:grouped.setdefault(file,[]).append((start,end,code))
    output=[]
    for relative,changes in sorted(grouped.items()):
        path=workspace/relative
        if not path.resolve().is_relative_to(workspace.resolve()):raise ValueError('Source path escapes checkout')
        try:before=path.read_text(encoding='utf-8').splitlines(keepends=True)
        except UnicodeDecodeError:before=path.read_text(encoding='latin-1').splitlines(keepends=True)
        after=list(before);upper=len(before)+1
        for start,end,code in sorted(changes,reverse=True):
            if not 1<=start<=end<upper:raise ValueError('Invalid or overlapping replacement ranges')
            upper=start;after[start-1:end]=(code.rstrip('\n')+'\n').splitlines(keepends=True)
        output.extend(difflib.unified_diff(before,after,fromfile='a/'+relative,tofile='b/'+relative))
    return ''.join(output)
