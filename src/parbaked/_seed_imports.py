"""Scoped project imports for repeatable seed runs."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec, PathFinder, SourceFileLoader
from pathlib import Path
from types import CodeType, ModuleType

from sqlmodel import SQLModel

from parbaked._path_utils import ensure_project_root_importable


class _FreshSourceLoader(SourceFileLoader):
    def get_code(self, fullname: str) -> CodeType:
        path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(path), path)


class _ProjectSourceFinder(MetaPathFinder):
    def __init__(self, root: Path) -> None:
        self.root = root
        self.venv = root / ".venv"

    def is_project_source(self, filename: str | None) -> bool:
        if not filename:
            return False
        with suppress(OSError, ValueError, RuntimeError):
            path = Path(filename).resolve()
            return path.is_relative_to(self.root) and not path.is_relative_to(self.venv)
        return False

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None = None,
        target: ModuleType | None = None,  # noqa: ARG002 — importlib API
    ) -> ModuleSpec | None:
        spec = PathFinder.find_spec(fullname, path)
        if (
            spec is not None
            and isinstance(spec.loader, SourceFileLoader)
            and self.is_project_source(spec.origin)
        ):
            spec.loader = _FreshSourceLoader(fullname, spec.loader.path)
            return spec
        return None


def _mapped_modules() -> set[str]:
    return {mapper.class_.__module__ for mapper in SQLModel._sa_registry.mappers}


def _keep_module(name: str, mapped: set[str]) -> bool:
    return name in mapped or name.split(".", 1)[0] in {"models", "parbaked"}


@contextmanager
def project_seed_imports(root: Path) -> Iterator[None]:
    """Make the project and its dependencies importable without stale helper bytecode."""
    finder = _ProjectSourceFinder(root)
    added = [str(root)] if ensure_project_root_importable(root) else []
    displaced: dict[str, ModuleType] = {}
    before = set(sys.modules)
    try:
        for path in (
            *sorted(finder.venv.glob("lib/python*/site-packages")),
            finder.venv / "Lib" / "site-packages",
        ):
            if path.is_dir() and str(path) not in sys.path:
                sys.path.append(str(path))
                added.append(str(path))

        mapped = _mapped_modules()
        for name, module in tuple(sys.modules.items()):
            if not _keep_module(name, mapped) and finder.is_project_source(
                getattr(module, "__file__", None)
            ):
                displaced[name] = sys.modules.pop(name)

        importlib.invalidate_caches()
        sys.meta_path.insert(0, finder)
        yield
    finally:
        with suppress(ValueError):
            sys.meta_path.remove(finder)
        mapped = _mapped_modules()
        for name, module in tuple(sys.modules.items()):
            if (
                (name not in before or name in displaced)
                and not _keep_module(name, mapped)
                and finder.is_project_source(getattr(module, "__file__", None))
            ):
                sys.modules.pop(name, None)
        for name, module in displaced.items():
            sys.modules.setdefault(name, module)
        for path in reversed(added):
            with suppress(ValueError):
                sys.path.remove(path)
