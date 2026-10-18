"""Compatibility alias for the shared specification implementation."""
from pathlib import Path
import sys

_root = str(Path(__file__).resolve().parents[3])
if _root not in sys.path:
    sys.path.insert(0, _root)
from formal_spec import legacy_generator as _shared
sys.modules[__name__] = _shared
