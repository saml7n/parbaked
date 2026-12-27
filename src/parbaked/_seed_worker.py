"""Private subprocess entry point for running one fixture hook."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec, PathFinder, SourceFileLoader
from pathlib import Path
from types import CodeType, ModuleType

from parbaked.seed import SeedError, _run_seed_in_process


class _SourceLoader(SourceFileLoader):
    def get_code(self, fullname: str) -> CodeType:
        path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(path), path)


class _ProjectSourceFinder(MetaPathFinder):
    """Load editable project sources even if a same-size edit left a valid .pyc."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.venv = (root / ".venv").resolve()

    def find_spec(
        self, fullname: str, path: Sequence[str] | None = None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        spec = PathFinder.find_spec(fullname, path, target)
        if spec is not None and isinstance(spec.loader, SourceFileLoader) and spec.origin:
            source = Path(spec.origin).resolve()
            if source.is_relative_to(self.root) and not source.is_relative_to(self.venv):
                spec.loader = _SourceLoader(fullname, spec.loader.path)
                return spec
        return None


def run_request(request_path: str) -> int:
    request = json.loads(Path(request_path).read_text(encoding="utf-8"))
    root = Path.cwd().resolve()
    sys.path.insert(0, str(root))
    if request["use_launcher"]:
        version = f"python{sys.version_info.major}.{sys.version_info.minor}"
        venv = root / ".venv"
        for directory in (venv / "lib" / version / "site-packages", venv / "Lib/site-packages"):
            if directory.is_dir() and str(directory) not in sys.path:
                sys.path.append(str(directory))
    sys.meta_path.insert(0, _ProjectSourceFinder(root))
    try:
        result = _run_seed_in_process(
            root,
            database=request["database"],
            auto_migrate=request["auto_migrate"],
            target=Path(request["target"]),
        )
        response = {"ok": True, "payload": result}
    except SeedError as exc:
        response = {"ok": False, "error": str(exc)}
    Path(request["result_path"]).write_text(json.dumps(response), encoding="utf-8")
    return 0 if response["ok"] else 1
