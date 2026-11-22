"""Defects4J ground truth (buggy lines, buggy methods, the fix patch): never given to the agent.

RepairAgent originally gave the agent perfect fault localization: the buggy
lines and methods in the bug report, a fix template keyed by the buggy files,
a "Missed lines" warning after each fix, a trial deletion of the buggy lines,
mutants targeting them, and the patch's files and line ranges. This project
does not use any of it: every reader of the ground-truth files checks hidden()
first and returns nothing, so the agent repairs from the failing tests, the
code and (in the spec configurations) the specifications alone.
"""


def hidden() -> bool:
    return True


# Fix template entry when the buggy files are not known.
UNKNOWN_FILE = "<path of the file you edit>"
