"""Shared ``sys.path`` scaffolding for consumer autoload (#428).

Both ``runtime._autoload_consumer_models`` (#181) and
``runtime._autoload_consumer_hooks`` (#409) need the consumer's project
root on ``sys.path`` so a freshly imported ``models.py`` / ``hooks.py``
can resolve sibling-module imports the way an installed package
would. The duplication is what made #356 possible in the first place —
the #332 CLI-side fix didn't touch the parallel MCP code path because
the two helpers grew the same machinery independently.

Internal. No public re-export.
"""

from __future__ import annotations

import sys
from pathlib import Path


def ensure_project_root_importable(project_root: Path) -> bool:
    """Insert ``project_root`` (resolved) at ``sys.path[0]`` if absent.

    Returns ``True`` if the entry was added by this call (caller may
    want to remove it again — see the ``_autoload_consumer_models``
    finally block), ``False`` if it was already on ``sys.path`` and we
    didn't touch anything. Idempotent: calling twice in a row is safe.

    The path is resolved before the membership check so a relative
    ``Path(".")`` doesn't shadow an existing absolute entry — the same
    cwd would otherwise read as "missing" and get inserted a second
    time on every reload.
    """
    root_str = str(project_root.resolve())
    if root_str in sys.path:
        return False
    sys.path.insert(0, root_str)
    return True
