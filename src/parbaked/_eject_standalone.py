"""Generate the independent runtime and its dependency manifests."""

import ast
import json
import re
import tokenize
import tomllib
from datetime import date, time
from itertools import groupby
from pathlib import Path

from parbaked.exceptions import EjectError

_DEPENDENCIES = (
    "fastapi>=0.110,<0.137",
    "uvicorn[standard]>=0.30",
    "sqlmodel>=0.0.16",
    "bcrypt>=4.1",
    "pyjwt>=2.15.1",
    "slowapi>=0.1.9",
    "pydantic>=2.5",
    "python-multipart>=0.0.37",
    "email-validator>=2.1",
)
_HELPERS = {
    "BackgroundTasks",
    "RealtimeBroker",
    "RealtimeEvent",
    "current_user",
    "get_session",
    "publish_event",
    "ratelimit",
    "require_admin",
    "require_scopes",
    "sse_response",
}
_FTS_HELPERS = {"FTSError", "FTSHit", "FTSIndex"}
_UPLOAD_HELPERS = {
    "UploadError",
    "delete_upload",
    "resolve_uploads_root",
    "save_upload",
    "sign_upload_url",
    "verify_upload_signature",
}
_PORTED_IMPORTS = {
    "parbaked": ("main", _HELPERS),
    "parbaked.fts": ("_standalone_fts", None),
    "parbaked.realtime": ("_standalone_realtime", None),
    "parbaked.seed": ("_standalone_seed", {"ensure_user", "get_or_create"}),
    "parbaked.uploads": ("main", _UPLOAD_HELPERS),
}
_DOCKERFILE = """\
FROM python:3.12-slim
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends gosu \\
    && rm -rf /var/lib/apt/lists/* && mkdir -p /data

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=1000:1000 . .
RUN chown 1000:1000 /app

EXPOSE 8080
ENTRYPOINT ["sh", "-c", "chown -R 1000:1000 /data && exec gosu 1000:1000 \\"$@\\"", "--"]
CMD ["uvicorn", "main:app", "--no-proxy-headers", "--host", "0.0.0.0", "--port", "8080", \\
     "--timeout-graceful-shutdown", "5"]
"""


def _dependency_name(requirement: str) -> str:
    name = re.match(r"\s*([A-Za-z0-9_.-]+)", requirement)
    return re.sub(r"[-_.]+", "-", name[1]).lower() if name else ""


def _remove_kernel(dependencies: list) -> list:
    return [
        entry
        for entry in dependencies
        if not isinstance(entry, str) or _dependency_name(entry) != "parbaked"
    ]


def _toml_value(value: object) -> str:
    if isinstance(value, dict):
        fields = (f"{json.dumps(key)} = {_toml_value(item)}" for key, item in value.items())
        return "{ " + ", ".join(fields) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(map(_toml_value, value)) + "]"
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")
    if isinstance(value, bool):
        return str(value).lower()
    return repr(value)


def _toml_document(data: dict, path: tuple[str, ...] = ()) -> str:
    fields = [
        f"{_toml_value(k)} = {_toml_value(v)}" for k, v in data.items() if not isinstance(v, dict)
    ]
    heading = ["[" + ".".join(map(_toml_value, path)) + "]"] if path else []
    sections = [_toml_document(v, (*path, k)) for k, v in data.items() if isinstance(v, dict)]
    return "\n\n".join(filter(None, ["\n".join(heading + fields), *sections]))


def standalone_project(project_root: Path, app_name: str) -> tuple[str, list[str]]:
    """Replace kernel dependencies while retaining consumer project metadata."""
    path = project_root / "pyproject.toml"
    try:
        data = {}
        if not path.is_symlink() and path.is_file():
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        project = data.setdefault("project", {"name": app_name, "version": "0.1.0"})
        project.setdefault("requires-python", ">=3.11")
        project["dynamic"] = [
            field for field in project.get("dynamic", []) if field != "dependencies"
        ]
        if not project["dynamic"]:
            del project["dynamic"]
        dependencies = _remove_kernel(project.get("dependencies", []))
        supplied = {_dependency_name(dep) for dep in dependencies if ";" not in dep}
        dependencies.extend(
            dep
            for dep in _DEPENDENCIES
            if dep not in dependencies
            and (
                _dependency_name(dep) in {"fastapi", "pyjwt"}
                or _dependency_name(dep) not in supplied
            )
        )
        project["dependencies"] = dependencies
        for groups in (project.get("optional-dependencies", {}), data.get("dependency-groups", {})):
            for name, group in groups.items():
                groups[name] = _remove_kernel(group)
        uv = data.get("tool", {}).get("uv", {})
        for name in list(uv.get("sources", {})):
            if _dependency_name(name) == "parbaked":
                del uv["sources"][name]
        for key in ("constraint-dependencies", "override-dependencies", "dev-dependencies"):
            if key in uv:
                uv[key] = _remove_kernel(uv[key])
        return _toml_document(data) + "\n", dependencies
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise EjectError(f"Cannot convert {path.name} for standalone export: {exc}") from exc


def _fts_import_target(alias: ast.alias) -> str:
    if alias.name in _FTS_HELPERS:
        return "_standalone_fts"
    if alias.name in _HELPERS:
        return "main"
    return "parbaked"


def _port_helpers(source_file: Path) -> None:
    with source_file.open("rb") as source:
        encoding, _ = tokenize.detect_encoding(source.readline)
    source = source_file.read_text(encoding=encoding)
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return
    contents = source.encode("utf-8")
    offsets = [0]
    for line in contents.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    changed = False
    for node in sorted(
        (node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)),
        key=lambda node: (node.lineno, node.col_offset),
        reverse=True,
    ):
        if node.level or node.module not in _PORTED_IMPORTS:
            continue
        target, allowed = _PORTED_IMPORTS[node.module]
        line_start = offsets[node.lineno - 1]
        start = line_start + node.col_offset
        end = offsets[node.end_lineno - 1] + node.end_col_offset
        if node.module == "parbaked" and any(alias.name in _FTS_HELPERS for alias in node.names):
            if all(alias.name in _FTS_HELPERS for alias in node.names):
                target, allowed = "_standalone_fts", None
            else:
                prefix = contents[line_start:start]
                separator = b"; " if prefix.strip() else b"\n" + prefix
                replacement = separator.join(
                    ast.unparse(ast.ImportFrom(module=module, names=list(aliases), level=0)).encode(
                        "utf-8"
                    )
                    for module, aliases in groupby(node.names, key=_fts_import_target)
                )
                contents = contents[:start] + replacement + contents[end:]
                changed = True
                continue
        if allowed is not None and any(alias.name not in allowed for alias in node.names):
            continue
        module_pattern = rb"[\s\\]*\.[\s\\]*".join(
            re.escape(part.encode("ascii")) for part in node.module.split(".")
        )
        replacement = re.sub(
            rb"^(from[\s\\]+)" + module_pattern + rb"\b",
            rb"\g<1>" + target.encode("ascii"),
            contents[start:end],
        )
        if replacement == contents[start:end]:
            continue
        contents = contents[:start] + replacement + contents[end:]
        changed = True
    if changed:
        source_file.write_text(contents.decode("utf-8"), encoding=encoding)


def write_standalone(
    output_dir: Path,
    project_toml: str,
    dependencies: list[str],
    copied: list[str],
    *,
    project_root: Path | None = None,
) -> None:
    """Write the standalone artifacts and port supported consumer imports."""
    try:
        _write_standalone_files(
            output_dir, project_toml, dependencies, copied, project_root=project_root
        )
    except OSError as exc:
        raise EjectError(f"Cannot write standalone export: {exc}") from exc


def _write_standalone_files(
    output_dir: Path,
    project_toml: str,
    dependencies: list[str],
    copied: list[str],
    *,
    project_root: Path | None = None,
) -> None:
    source_dir = Path(__file__).parent
    main_source = (source_dir / "_eject_runtime.py").read_text(encoding="utf-8")
    pb_toml = (
        (project_root / "parbaked.toml")
        if project_root is not None
        else (output_dir / "parbaked.toml")
    )
    if pb_toml.is_file() and not pb_toml.is_symlink():
        try:
            pb_data = tomllib.loads(pb_toml.read_text(encoding="utf-8"))
            uploads_cfg = pb_data.get("uploads", {})
            if isinstance(uploads_cfg, dict):
                max_b = uploads_cfg.get("max_size_bytes")
                if isinstance(max_b, int) and max_b > 0:
                    main_source = main_source.replace(
                        "_DEFAULT_MAX_UPLOAD_BYTES = 10 * 1024 * 1024",
                        f"_DEFAULT_MAX_UPLOAD_BYTES = {max_b}",
                    )
                mimes = uploads_cfg.get("allowed_mime_types")
                if isinstance(mimes, list) and all(isinstance(m, str) for m in mimes):
                    main_source = main_source.replace(
                        "_DEFAULT_ALLOWED_MIME_TYPES: tuple[str, ...] = ()",
                        f"_DEFAULT_ALLOWED_MIME_TYPES: tuple[str, ...] = {tuple(mimes)!r}",
                    )
        except Exception:
            pass
    paths = {
        "main.py": main_source,
        "_standalone_fts.py": (source_dir / "fts.py")
        .read_text(encoding="utf-8")
        .replace("from parbaked.exceptions import ParbakedError\n\n", "")
        .replace("class FTSError(ParbakedError):", "class FTSError(RuntimeError):"),
        "_standalone_realtime.py": (source_dir / "realtime.py").read_text(encoding="utf-8"),
        "_standalone_seed.py": (source_dir / "_seed_helpers.py")
        .read_text(encoding="utf-8")
        .replace(
            "from typing import Any, TypeVar", "from typing import TYPE_CHECKING, Any, TypeVar"
        )
        .replace(
            "from parbaked.auth.models import User\n",
            "if TYPE_CHECKING:\n    from main import User\nelse:\n    User = SQLModel\n",
        )
        .replace(
            "from parbaked.auth.models import User, UserStatus\n"
            "    from parbaked.auth.passwords import hash_password",
            "from main import User, UserStatus, _hash_password as hash_password",
        ),
        "requirements.txt": "\n".join(dependencies) + "\n",
        "pyproject.toml": project_toml,
        "Dockerfile": _DOCKERFILE,
        ".dockerignore": "data/\nuploads/\n.env\n.env.*\n*.db*\n*.sqlite*\n.venv/\n.git/\n",
    }
    for name, content in paths.items():
        path = output_dir / name
        if path.is_symlink():
            raise EjectError(f"Refusing to overwrite symlink {path}")
        path.write_text(content, encoding="utf-8")
    fly = output_dir / "fly.toml"
    fly.write_text(fly.read_text().replace("internal_port = 8000", "internal_port = 8080"))
    for name in copied:
        relative = Path(name)
        is_consumer_python = name in {"models.py", "hooks.py", "seed.py"} or (
            relative.parts[0] in {"routes", "models"} and relative.suffix == ".py"
        )
        source_file = output_dir / relative
        if is_consumer_python and not source_file.is_symlink():
            _port_helpers(source_file)
        if relative.parts == ("web", "index.html") and not source_file.is_symlink():
            _port_starter_reset_form(source_file)


def _port_starter_reset_form(source_file: Path) -> None:
    contents = source_file.read_bytes()
    marker = b"    // ForgotPasswordResponse.email_enabled (#74)"
    if b"await fetch('/auth/forgot-password'" not in contents or marker not in contents:
        return
    guard = (
        b"    if (!r.ok) {\n"
        b"      $('forgot-err').textContent = (await r.json()).detail "
        b"|| 'Password reset failed.';\n"
        b"      return;\n"
        b"    }\n"
    )
    if b"\r\n" in contents:
        guard = guard.replace(b"\n", b"\r\n")
    if guard + marker not in contents:
        source_file.write_bytes(contents.replace(marker, guard + marker, 1))
