"""``tool_add_model`` — append a SQLModel class to ``models.py`` (#760 split).

Pre-#760 this lived inside ``parbaked.mcp.server``; the split moves the
definition and its helpers here. ``server.py`` re-exports the function
AND the reservation constants (``_RESERVED_MODEL_NAMES``,
``_PYDANTIC_RESERVED_FIELD_NAMES``, ``_SQLALCHEMY_RESERVED_FIELD_NAMES``)
so existing tests that ``mcp.tool_add_model`` / inspect
``mcp._RESERVED_MODEL_NAMES`` keep resolving via the legacy module path.
"""

from __future__ import annotations

import ast
import keyword
import re
import textwrap
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from parbaked.cli._paths import validate_path_arg
from parbaked.mcp._shared import load_config, with_config_error_envelope

_SAFE_ANNOTATION_NODES: tuple[type[ast.AST], ...] = (
    ast.Name,
    ast.Subscript,
    ast.Attribute,
    ast.Constant,
    ast.BinOp,
    ast.BitOr,  # the operator inside `X | Y`
    ast.Tuple,
    ast.Load,
)


def _is_safe_annotation(value: str) -> bool:
    """Return True iff ``value`` parses as a pure type annotation.

    Anything that could execute code at import time — function calls,
    imports, decorators, multi-statement payloads — is rejected. This
    is the gate that blocks #149's RCE (a field value of ``"str; import
    os; os.system('...')"`` would otherwise be written verbatim into
    ``models.py`` and run on next boot).
    """
    try:
        tree = ast.parse(f"x: {value}", mode="exec")
    except SyntaxError:
        return False
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.AnnAssign):
        return False
    annotation = tree.body[0].annotation
    return all(isinstance(node, _SAFE_ANNOTATION_NODES) for node in ast.walk(annotation))


# Field names ``tool_add_model`` auto-generates on every per-user class:
# ``id`` is the primary key for both per_user=True and per_user=False
# tables; ``user_id`` is the foreign-key column added on per_user=True
# only. A consumer-supplied field with the same name slips past the
# isidentifier check, gets written verbatim into ``models.py``, and
# Python's class-body "last definition wins" silently overrides the
# auto-generated primary-key / foreign-key column (#522). Same family
# as the #484 reserved-class-name guard — except this fires on the
# *column* axis.
_RESERVED_AUTO_FIELD_NAMES_PER_USER = frozenset({"id", "user_id"})
_RESERVED_AUTO_FIELD_NAMES_GLOBAL = frozenset({"id"})


# Names Pydantic v2 / SQLModel reserve on the BaseModel surface. Using
# any of these as a SQLModel column name makes ``import models`` crash
# at the class-construction step with ``PydanticUserError`` — the
# isidentifier check let them through pre-#523. Stay narrow: only the
# ``model_*`` attributes Pydantic v2 ships on every BaseModel subclass.
# A consumer who wants a literal ``config`` column is fine — only the
# specific ``model_config`` / ``model_fields`` / etc. set collides.
# Derived dynamically from ``dir(BaseModel)`` so the set auto-tracks
# future Pydantic releases that add new ``model_*`` attributes (#558).
_PYDANTIC_RESERVED_FIELD_NAMES = frozenset(
    name for name in dir(BaseModel) if name.startswith("model_")
)

# #599: SQLAlchemy / SQLModel reserve their own class-level attributes
# on every ``DeclarativeBase`` subclass — ``metadata`` is the registry
# the ORM walks to discover tables; ``__tablename__`` / ``__table__`` /
# ``__mapper__`` / ``__table_args__`` are the SQLAlchemy mapping hooks;
# ``registry`` is the central type registry. A consumer-supplied field
# with any of these names shadows the class-level attribute and crashes
# ``import models`` with ``sqlalchemy.exc.InvalidRequestError`` (or
# silently breaks the mapper). Same family as the #523/#558
# Pydantic-reserved guard — except the source of the collision is the
# *SQLAlchemy* half of SQLModel's parentage rather than the Pydantic
# half. Hand-pinned because these attributes are stable across SQLModel
# / SQLAlchemy minor versions, unlike Pydantic's ``model_*`` prefix.
_SQLALCHEMY_RESERVED_FIELD_NAMES = frozenset(
    {
        "metadata",
        "registry",
        "__tablename__",
        "__table__",
        "__mapper__",
        "__table_args__",
        "__abstract__",
        # #612: SQLAlchemy private state names that the metaclass silently
        # swallows at class construction. Worse than #599's crash: the field
        # vanishes from the class body, ``CREATE TABLE`` runs without the
        # column, and any consumer write to ``obj._sa_instance_state`` then
        # corrupts the ORM's session-tracking machinery.
        "_sa_instance_state",
        "_sa_class_manager",
        "_sa_registry",
    }
)

# #612: Python dunder names (``__init__`` / ``__init_subclass__`` /
# ``__class_getitem__`` / ``__set_name__`` / etc.) are class-protocol
# hooks the metaclass silently absorbs at class construction — they
# never become columns. Reject the whole ``__*__`` pattern with a regex
# so any future dunder is caught without enumerating each one.
_DUNDER_FIELD_NAME_RE = re.compile(r"^__\w+__$")

# #617: single-leading-underscore names (``_internal`` / ``_cache`` /
# ``_state`` / etc.) are the conventional Python "private" idiom and
# Pydantic v2 treats them as ``PrivateAttr`` — the metaclass silently
# swallows them at class construction so they never become SQLModel
# columns. Same byte-identical failure mode as #612's dunder case but
# with a broader trigger surface (single-underscore is the more common
# Python idiom). Trailing-underscore (``foo_`` / ``class_`` / ``type_``)
# is a legitimate idiom for sidestepping keyword/builtin collisions and
# stays accepted — this regex only matches a LEADING single underscore.
_PRIVATE_FIELD_NAME_RE = re.compile(r"^_[^_]")

# Combined reserved set used by ``tool_add_model``'s field-name check.
_RESERVED_FIELD_NAMES = _PYDANTIC_RESERVED_FIELD_NAMES | _SQLALCHEMY_RESERVED_FIELD_NAMES


# Names ``tool_add_model`` is willing to write into a field annotation
# without crashing the resulting ``models.py`` on import. Two sources:
#
#   1. Python built-ins that don't need an import.
#   2. Names the per-class template already pulls in (``UUID`` from
#      ``uuid``, ``datetime`` from ``datetime`` — the latter added on
#      demand when a field references it).
#
# Anything outside this set is rejected by #524 with a structured error
# pointing the agent at the supported set. The trade-off is documented
# in the rejection message itself: it's stricter than ideal (a real
# project will eventually want ``Decimal`` / ``date`` / a custom enum),
# but the alternative is writing a class body that crashes on the next
# ``parbaked dev`` reload with ``NameError``. Hand-editing ``models.py``
# is the documented escape hatch.
_AUTO_IMPORTABLE_BUILTIN_TYPES = frozenset(
    {
        "str",
        "int",
        "float",
        "bool",
        "bytes",
        # #623: ``list`` / ``dict`` / ``tuple`` / ``set`` (and their generics)
        # are deliberately omitted. SQLAlchemy's column-type inference has no
        # mapping for raw Python containers and the next ``parbaked dev``
        # boot crashes with ``ValueError: <class 'list'> has no matching
        # SQLAlchemy type`` — same write-then-fail family as #524 / #522 /
        # #617. Hand-editing ``models.py`` with a ``sa_column=Column(JSON)``
        # is the documented escape hatch.
    }
)
_AUTO_IMPORTABLE_STDLIB_TYPES: dict[str, str] = {
    "UUID": "from uuid import UUID",
    "datetime": "from datetime import datetime",
}
_AUTO_IMPORTABLE_SPECIAL_TYPES: frozenset[str] = frozenset({"file"})
_AUTO_IMPORTABLE_TYPES = (
    _AUTO_IMPORTABLE_BUILTIN_TYPES
    | _AUTO_IMPORTABLE_STDLIB_TYPES.keys()
    | _AUTO_IMPORTABLE_SPECIAL_TYPES
)


def _render_model_field(field_name: str, annotation: str) -> str:
    """Render a single SQLModel field line, mapping ``file`` to a ``str`` column (#705)."""
    try:
        node = ast.parse(f"x: {annotation}", mode="exec").body[0]
    except SyntaxError:
        return f"    {field_name}: {annotation}"
    if isinstance(node, ast.AnnAssign):
        ann = node.annotation
        if isinstance(ann, ast.Name) and ann.id == "file":
            return f"    {field_name}: str  # parbaked:file"
        if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
            sides = (ann.left, ann.right)
            has_file = any(isinstance(s, ast.Name) and s.id == "file" for s in sides)
            has_none = any(isinstance(s, ast.Constant) and s.value is None for s in sides)
            if has_file and has_none:
                return f"    {field_name}: str | None = None  # parbaked:file"
    return f"    {field_name}: {annotation}"


def _collect_annotation_root_names(value: str) -> set[str]:
    """Return the set of root identifier names referenced by ``value``.

    Walks the annotation AST and returns the leftmost ``ast.Name`` of
    every name / attribute chain — ``datetime.datetime`` → ``datetime``,
    ``dict[str, int]`` → ``{dict, str, int}``, ``int | None`` →
    ``{int}`` (``None`` is an ``ast.Constant``, not a Name). Callers
    diff this against ``_AUTO_IMPORTABLE_TYPES`` to decide whether the
    rendered ``models.py`` will have every name it references at module
    scope. Assumes the annotation already passed
    :func:`_is_safe_annotation` — a malformed input returns the empty
    set.
    """
    try:
        tree = ast.parse(f"x: {value}", mode="exec")
    except SyntaxError:
        return set()
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.AnnAssign):
        return set()
    names: set[str] = set()
    for node in ast.walk(tree.body[0].annotation):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            # Walk down to the leftmost Name in chains like
            # ``datetime.datetime`` or ``a.b.c`` — that's the only one
            # that needs a module-scope import.
            inner: ast.AST = node
            while isinstance(inner, ast.Attribute):
                inner = inner.value
            if isinstance(inner, ast.Name):
                names.add(inner.id)
    return names


def _top_level_unsupported_annotation(value: str) -> str | None:
    """Detect top-level annotation shapes that slip past the root-name walker.

    #635: ``_collect_annotation_root_names`` resolves dotted chains
    (``datetime.datetime``, ``str.__class__``) to their leftmost
    ``ast.Name`` — so both pass the auto-import allow-list. They still
    crash the next boot: ``from datetime import datetime`` shadows the
    module, so ``datetime.datetime`` becomes a ``type`` object that has
    no SQLAlchemy mapping; ``str.__class__`` resolves to ``type`` too.
    Top-level ``ast.Tuple`` (``"(str, int)"``) lands in ``models.py``
    as a literal tuple annotation, which SQLModel rejects at class
    construction.

    #640: same enumeration discipline, wider. ``ast.Constant`` at the
    top level (``"42"``, ``'"hello"'``) yields zero ``ast.Name`` nodes,
    so the root-name walker returns an empty set and the validator
    passes; the literal constant lands in ``models.py`` and the next
    boot crashes with SQLAlchemy's "no matching SQLAlchemy type" /
    invalid-annotation error. ``ast.Subscript`` at the top level is
    also rejected outright: since #623 dropped ``list`` / ``dict`` /
    ``tuple`` / ``set`` from the auto-import set, no remaining
    auto-importable type (``str``, ``int``, ``UUID``, ``datetime``…)
    is meaningfully subscriptable — ``int[str]`` and friends are
    pathological and crash the next boot.

    #660: multi-type ``ast.BinOp`` unions (``"str|int"``,
    ``"str|int|None"``) are the PEP 604 union-syntax form. The root-
    name walker resolves each side to its leftmost ``ast.Name`` — both
    ``str`` and ``int`` are in the auto-import set — so the validator
    passed and the literal union landed in ``models.py``. SQLModel has
    no column-type inference for a bare ``X | Y`` multi-type union at
    class construction, so the next ``parbaked dev`` boot crashed with
    the same write-then-fail shape as #635 / #640. The single-Name +
    ``None`` form (``"int | None"``) is the supported nullable-column
    idiom and is allowed through — only multi-Name unions are rejected.

    None of these node shapes are auto-importable in the sense
    parbaked promises, so return the offending source so the caller
    can surface it in the same "not in auto-imported set" envelope
    used by #524 / #623 / #635.
    """
    try:
        tree = ast.parse(f"x: {value}", mode="exec")
    except SyntaxError:
        return None
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.AnnAssign):
        return None
    annotation = tree.body[0].annotation
    if isinstance(
        annotation,
        (ast.Attribute, ast.Tuple, ast.Constant, ast.Subscript),
    ):
        return ast.unparse(annotation)
    if isinstance(annotation, ast.BinOp) and not _is_safe_optional_binop(annotation):
        return ast.unparse(annotation)
    return None


def _is_safe_optional_binop(node: ast.BinOp) -> bool:
    """Return True iff ``node`` is the supported ``X | None`` nullable
    idiom — a single ``ast.Name`` on one side and ``Constant(None)`` on
    the other. Anything else (``str | int``, ``str | int | None``, …)
    is a multi-type union that SQLModel can't infer a column type for
    and #660 rejects.
    """
    if not isinstance(node.op, ast.BitOr):
        return False
    left, right = node.left, node.right
    name_side: ast.AST
    none_side: ast.AST
    # Either side may carry the ``None`` constant.
    if isinstance(right, ast.Constant) and right.value is None:
        name_side, none_side = left, right
    elif isinstance(left, ast.Constant) and left.value is None:
        name_side, none_side = right, left
    else:
        return False
    # Reject the chained form ``X | Y | None`` — the non-None side must
    # be a bare ``ast.Name`` (a nested BinOp here means a multi-type
    # union dressed as Optional).
    return isinstance(name_side, ast.Name) and isinstance(none_side, ast.Constant)


def _collect_top_level_class_names(source: str) -> set[str]:
    """Return the set of top-level class names defined in ``source``.

    Used by :func:`tool_add_model` to refuse appending a second
    ``class Note(SQLModel, ...):`` when ``models.py`` already defines a
    ``Note`` — calling ``add_model`` twice with the same name used to
    silently produce two class blocks, and the next ``parbaked dev``
    boot crashed with SQLAlchemy's class-registry collision error
    (#415). Mirrors the AST-walk precedent set by #301 for import
    deduplication: a string-match check would false-positive on a
    commented example block.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    return {node.name for node in tree.body if isinstance(node, ast.ClassDef)}


# SQLModel classes parbaked owns. ``tool_add_model`` refuses to write a
# class named anything in this set — case-insensitive, because SQLModel
# derives ``__tablename__`` from the class name lowered, and a consumer
# ``class user(SQLModel, ...)`` collides with the kernel's ``User`` at
# ``__tablename__ = 'user'`` against the kernel's ``'users'`` row of the
# same SQLAlchemy registry. The "consumer name lower-cases to kernel
# table" footgun #484 documents (``User.query()`` resolves to whichever
# class imported first) shows up even when the table names don't
# overlap: the SQLModel **class registry** is keyed on the unqualified
# class name, and a duplicate there silently shadows.
#
# Membership covers every parbaked-owned SQLModel that's currently in
# the kernel's metadata at boot:
#   - ``User`` / ``UserStatus`` — ``parbaked.auth.models`` (UserStatus
#     is the StrEnum, not a table, but its lowered name still collides
#     in the registry).
#   - ``SchemaVersion`` — migration bookkeeping.
#   - ``AdminSigninNonce`` / ``AdminRevocation`` — admin-magic-link +
#     JWT-revocation tables (``parbaked.auth.models``).
#   - ``JobRecord`` — background-job queue (``parbaked.queue``).
#
# Tests pin the full set so a future kernel-owned SQLModel can't slip
# past this guard.
_RESERVED_MODEL_NAMES = frozenset(
    {
        "User",
        "UserStatus",
        "SchemaVersion",
        "AdminSigninNonce",
        "AdminRevocation",
        "JobRecord",
    }
)


# #928: SQLModel / SQLAlchemy / Pydantic framework symbols that the
# generated ``models.py`` either imports at module scope or relies on
# being a class in the SQLAlchemy registry. Distinct from
# ``_RESERVED_MODEL_NAMES`` above (which lists parbaked-owned tables);
# these are framework-level names that would shadow the import OR
# collide with a name SQLAlchemy already has in its class registry,
# regardless of whether parbaked itself imported the symbol.
#
# Failure modes — all surface at the next ``parbaked dev`` boot, after
# the file has been written, mirroring the write-then-fail UX that
# #484 / #507 close for parbaked-owned-class collisions:
#
#   - ``Users`` — the kernel's ``User`` has ``__tablename__ = "users"``.
#     A consumer ``class Users(SQLModel, table=True)`` derives
#     ``__tablename__ = "users"`` (SQLModel lowercases the class name)
#     and SQLAlchemy raises ``InvalidRequestError: Table 'users' is
#     already defined``. Pre-#928 the case-insensitive guard rejected
#     ``user`` / ``USER`` / ``uSer`` but skirted ``Users`` (the plural
#     differs from ``User`` in more than case), so the plural form
#     slipped through into the write-then-fail trap.
#
#   - ``Session`` — ``parbaked.queue`` imports ``Session`` from
#     ``sqlmodel`` and binds it into the SQLAlchemy session-class
#     registry. A consumer ``class Session(SQLModel, table=True)``
#     re-registers a different class under the same ``Session`` key
#     and crashes ``import models`` with the same
#     ``InvalidRequestError: Table 'session' is already defined``
#     shape. This is the issue's headline reproducer.
#
#   - ``Base`` / ``BaseModel`` — Pydantic v2's ``BaseModel`` is the
#     parent class SQLModel inherits from; ``Base`` is the SQLAlchemy
#     ``DeclarativeBase`` convention. Either name as a consumer class
#     either shadows the framework symbol at the class-body line where
#     SQLModel's metaclass is resolving inheritance, or crashes with
#     ``InvalidRequestError`` once the consumer class registers.
#
#   - ``Field`` / ``Column`` / ``Relationship`` / ``SQLModel`` — these
#     are the public symbols ``tool_add_model``'s generated ``models.py``
#     imports at module scope (``from sqlmodel import Field, SQLModel``).
#     A consumer ``class Field(SQLModel, table=True)`` REBINDS ``Field``
#     in the module namespace; the very next column definition
#     (``x: int = Field(default=None, primary_key=True)``) then calls
#     the consumer's class as if it were a constructor and crashes with
#     ``TypeError: __init__() got an unexpected keyword argument
#     'default'``. Same write-then-fail family as the SQLAlchemy
#     registry collisions — the agent's tool call returned ``ok=True``
#     but the next boot dies.
#
# Case-insensitive, same as the parbaked-owned set: SQLModel lowercases
# the class name to derive ``__tablename__``, so ``session`` / ``SESSION``
# / ``sEsSion`` all collide with the framework's ``Session`` registration
# at the same registry key. An agent capitalizing or mis-casing the name
# (a plausible vibe-coding move) still gets the reservation rejection
# on iteration #1.
_FRAMEWORK_RESERVED_MODEL_NAMES = frozenset(
    {
        "Users",
        "Session",
        "Base",
        "BaseModel",
        "Field",
        "Column",
        "Relationship",
        "SQLModel",
    }
)


def _reserved_collision(name: str) -> tuple[str, str] | None:
    """Return ``(reserved_name, kind)`` for the reservation ``name``
    collides with, or ``None``.

    ``kind`` is ``"parbaked"`` for a parbaked-owned SQLModel collision
    (the #484 / #507 family — the class names the kernel itself
    registers at boot) or ``"framework"`` for a SQLModel / SQLAlchemy
    / Pydantic framework symbol (#928 — names that shadow an import
    parbaked's generated ``models.py`` makes, or collide in the
    SQLAlchemy class registry against a framework-owned key).

    Match is case-insensitive: ``user``, ``USER``, ``uSer`` all collide
    with ``User`` because SQLModel lowercases the class name to derive
    ``__tablename__`` and the SQLAlchemy registry keys on the bare
    class name; the same applies to ``session`` / ``SESSION`` /
    ``sEsSion`` against framework-owned ``Session``. See
    ``_RESERVED_MODEL_NAMES`` and ``_FRAMEWORK_RESERVED_MODEL_NAMES``
    for the per-name rationale.

    Parbaked-owned takes precedence on the (currently empty) overlap
    between the two sets so the error wording stays accurate when a
    name happens to collide on both axes.
    """
    lowered = name.lower()
    for reserved in _RESERVED_MODEL_NAMES:
        if reserved.lower() == lowered:
            return (reserved, "parbaked")
    for reserved in _FRAMEWORK_RESERVED_MODEL_NAMES:
        if reserved.lower() == lowered:
            return (reserved, "framework")
    return None


def _collect_imported_names(source: str) -> set[str]:
    """Return the set of names brought into module scope by top-level imports.

    Walks the AST instead of grepping the source — a commented example
    block (``# from sqlmodel import Field, SQLModel``) used to fool the
    string-based check in ``tool_add_model``, leaving the freshly
    written ``class Note(SQLModel, ...)`` with no real import for
    ``SQLModel`` / ``Field`` / ``UUID`` and crashing the dev server on
    reload (#301).

    Imports inside ``if TYPE_CHECKING:`` blocks or function bodies are
    ignored — those don't satisfy runtime references. A malformed file
    (un-parseable Python) returns an empty set, so the caller treats
    every needed name as missing and prepends fresh imports.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.asname or alias.name)
    return names


def _import_insertion_lineno(source: str) -> int:
    """Return the 1-based line *after* which new imports should be inserted.

    The convention is "below the module docstring and any existing
    top-level imports, above the first real statement". Returns 0 if
    nothing in the file precedes the first non-import statement, which
    callers interpret as "prepend at top of file".
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return 0
    anchor = 0
    for node in tree.body:
        is_string_expr = (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
        if is_string_expr or isinstance(node, (ast.Import, ast.ImportFrom)):
            anchor = node.end_lineno or anchor
        else:
            break
    return anchor


def _insert_imports(source: str, imports: list[str]) -> str:
    """Insert ``imports`` (one per line, already deduped + alphabetised)
    after the module docstring and any existing top-level imports.

    Idempotent against being called twice with the same set — but the
    caller is expected to dedupe against :func:`_collect_imported_names`
    first so we only ever insert the missing names.
    """
    if not imports:
        return source
    block = "\n".join(imports) + "\n"
    anchor = _import_insertion_lineno(source)
    if anchor == 0:
        # No docstring, no existing imports — prepend at top of file.
        # Add a trailing blank line so the next statement isn't glued
        # straight onto the new import.
        return block + "\n" + source if source else block
    lines = source.splitlines(keepends=True)
    head = "".join(lines[:anchor])
    tail = "".join(lines[anchor:])
    if not head.endswith("\n"):
        head += "\n"
    # PEP-8: blank line between the module docstring and the first
    # import. If ``head`` is exactly the docstring (no existing
    # imports), seed that separator before our new import block. We
    # peek at the AST again rather than string-sniffing to stay
    # consistent with the rest of the parsing in this module.
    try:
        head_tree = ast.parse(head)
    except SyntaxError:
        head_tree = None
    head_is_docstring_only = (
        head_tree is not None
        and len(head_tree.body) == 1
        and isinstance(head_tree.body[0], ast.Expr)
        and isinstance(head_tree.body[0].value, ast.Constant)
        and isinstance(head_tree.body[0].value.value, str)
    )
    if head_is_docstring_only:
        block = "\n" + block
    # Tail may start with a blank line or jump straight to the next
    # statement. Normalise to "imports, then blank line, then tail" so
    # ruff / black don't immediately want to rewrap the result.
    if tail and not tail.startswith("\n"):
        block += "\n"
    return head + block + tail


@with_config_error_envelope
def tool_add_model(
    name: str,
    fields: dict[str, str] | None = None,
    *,
    per_user: bool = True,
) -> dict[str, Any]:
    """Append a SQLModel class to models.py.

    ``fields`` is a mapping of column name → Python type annotation,
    e.g. ``{"body": "str", "score": "int | None"}``. ``id`` is always
    added automatically.

    When ``per_user=True`` (default), a ``user_id`` column keyed to
    parbaked's ``users.id`` foreign key is also added — the per-user
    side-table convention from AGENTS.md (Note, Setting, etc.). When
    ``per_user=False``, only ``id`` is auto-added; the caller supplies
    any other columns via ``fields`` (#279). Use the False mode for
    global tables (feature_flags, app_settings, webhook_event_log).
    """
    from parbaked.mcp import server as _srv

    if not _srv._in_parbaked_project():
        return _srv._outside_project("add_model", mcp_only=True)
    # #924: surface a broken ``parbaked.toml`` BEFORE writing to
    # ``models.py``. Pre-fix, ``tool_add_model('Note', {...})`` against
    # a malformed parbaked.toml returned ``ok: True`` and appended the
    # SQLModel class — agents would then layer further models on top of
    # a project that won't boot. Every OTHER MCP tool surfaces the TOML
    # parse error via :func:`parbaked.mcp._shared.load_config` (the
    # ``ParbakedConfig`` constructor's ``_read_file`` translates
    # ``tomllib.TOMLDecodeError`` into ``ParbakedConfigError``, and the
    # ``@with_config_error_envelope`` decorator wraps it as the standard
    # MCP envelope). Mirror the same precheck here so the broken-toml
    # gate is byte-identical across the tool surface. Runs at the top
    # of the function (before the ``fields`` type-guard) so EVERY entry
    # path (``fields=None`` / ``fields={}`` / ``fields={...}``) gets
    # the gate — pre-fix only the ``fields={}`` / ``fields={...}``
    # paths would later trip the parser, and the ``fields=None`` path
    # never did. The result is intentionally discarded — we only need
    # the parse to fire.
    load_config()
    # #690: type-guard ``name`` up front. Pre-fix, a non-str argument
    # (int/bool/float/None) leaked raw ``AttributeError`` from
    # ``name.isidentifier()`` / ``name.lower()`` instead of the standard
    # envelope (same #661 family).
    if not isinstance(name, str):
        return {
            "ok": False,
            "error": f"name must be a str, got {type(name).__name__}",
        }
    # #755 Lift 1: shared path-arg / identifier guards on ``name``
    # BEFORE the structural identifier checks below. The ASCII-only
    # rule below (#716) is the tighter constraint for model class
    # names — but the shared validator runs first so NUL / control
    # chars / surrogate codepoints / Cf-Cc category get the standard
    # rejection wording (`name must not contain ...`) consistent
    # with every other CLI / MCP path-arg site. Empty ``name`` is
    # rejected below with the model-specific "must be a valid Python
    # identifier" message; let that path own the empty case.
    if name != "":
        reason = validate_path_arg(name, "name")
        if reason is not None:
            return {"ok": False, "error": reason}
    # #716: reject non-ASCII identifiers. Python's ``str.isidentifier()``
    # accepts a wide range of Unicode identifier characters (UAX #31),
    # which lets NFC/NFD-collision and homoglyph-paired class names slip
    # through — ``tool_add_model("Userˌ")`` (extra dotted-modifier mark)
    # vs ``tool_add_model("User")`` produces two distinct Python classes
    # that look identical in source review and editor windows. ASCII-only
    # is more restrictive than the standard identifier rule but is the
    # safer floor for SQLModel class names: international consumers can
    # still pick an ASCII transliteration. Same homoglyph-protection
    # family as #604's app_name Cf/Cc rejection, applied to the model
    # name axis.
    if not name.isascii():
        return {
            "ok": False,
            "error": (
                "name must contain only ASCII characters (homoglyph "
                "protection). Non-ASCII identifiers permit NFC/NFD-"
                "collision and visually-identical-but-distinct class "
                "names; pick an ASCII transliteration."
            ),
        }
    # #923: ``fields=None`` is the documented default — the signature
    # advertises ``fields: dict[str, str] | None = None``, so an agent's
    # first exploratory ``tool_add_model("Note")`` call MUST succeed.
    # Pre-#923 the body rejected ``None`` outright (carried over from
    # #642's DoS-priority None-guard, which was correct at the time but
    # ossified the contract once the per_user side-table convention made
    # an empty-fields class meaningful — ``id`` + ``user_id`` is a valid
    # join-table shape). Normalise to an empty dict here so the rest of
    # the validator chain (#642 DoS type-guard, #682 non-string-key,
    # #524 / #635 / #640 / #660 annotation walks) keeps its invariant
    # of "``fields`` is a ``dict``" without each site needing its own
    # None-handling branch.
    if fields is None:
        fields = {}
    # #642 (DoS-priority): type-guard ``fields``. Pre-fix, a non-dict
    # argument leaked raw ``TypeError`` from the first ``.items()`` /
    # ``.values()`` call; the MCP server surfaced the traceback instead
    # of the standard envelope. The None case is now handled by the
    # #923 normalisation above; this guard catches everything else
    # (list, str, int, ...).
    if not isinstance(fields, dict):
        return {
            "ok": False,
            "error": (f"fields must be a dict, got {type(fields).__name__}"),
        }
    # #682: non-string keys leaked ``AttributeError`` from the downstream
    # ``.isidentifier()`` / ``.startswith()`` validators (same #642 family).
    for k in fields:
        if not isinstance(k, str):
            return {
                "ok": False,
                "error": (f"every field name must be a str, got {type(k).__name__}"),
            }
    # #695: type-guard ``per_user`` BEFORE the models.py write below.
    # Pre-fix, ``tool_add_model("X", {}, per_user=None)`` (and 42 / "true"
    # / []) was silently truthy-coerced — the model class materialised
    # with the wrong shape (a ``user_id`` FK column when the agent meant
    # a global table, or vice versa). Same #601 family as ``_coerce_port``.
    if not isinstance(per_user, bool):
        return {
            "ok": False,
            "error": (f"per_user must be a bool, got {type(per_user).__name__}"),
        }
    if not name:
        return {
            "ok": False,
            "error": (
                "model name must be a valid Python identifier starting "
                "with an uppercase letter, and not a reserved keyword"
            ),
        }
    # Reservation check runs BEFORE the case validator (#507). Pre-fix
    # the case validator rejected lowercase ``user`` with "must start
    # with uppercase" — the operator titlecased to ``User``, got
    # rejected again with the reservation error, and an agent driving
    # the MCP burned two round-trips for one underlying conflict.
    # Since the reservation set is checked case-insensitively, running
    # it first surfaces the right error on iteration #1. The case
    # validator still fires afterwards for genuinely invalid
    # identifiers (``"123foo"``, ``"foo bar"``, reserved keywords).
    collision = _reserved_collision(name)
    if collision is not None:
        reserved_name, kind = collision
        if kind == "parbaked":
            return {
                "ok": False,
                "error": (
                    f"name {name!r} is reserved by parbaked "
                    f"(clashes with parbaked-owned SQLModel "
                    f"{reserved_name!r}, case-insensitive). "
                    f"Pick a different name (e.g. {reserved_name}Profile) "
                    f"and key on the kernel's primary table where needed."
                ),
            }
        # #928: framework-owned name. Same case-insensitive rejection,
        # different cause to surface in the error envelope so an agent
        # reading the message doesn't go hunting for a parbaked-owned
        # class that doesn't exist.
        return {
            "ok": False,
            "error": (
                f"name {name!r} is reserved "
                f"(clashes with SQLModel/SQLAlchemy/Pydantic name "
                f"{reserved_name!r}, case-insensitive). "
                f"Using it as a model class shadows the framework "
                f"symbol or collides with SQLAlchemy's class registry "
                f"and crashes the next ``parbaked dev`` boot. "
                f"Pick a different name (e.g. ``My{reserved_name}`` or "
                f"a domain-specific noun)."
            ),
        }
    if not name.isidentifier() or not name[0].isupper() or keyword.iskeyword(name):
        return {
            "ok": False,
            "error": (
                "model name must be a valid Python identifier starting "
                "with an uppercase letter, and not a reserved keyword"
            ),
        }
    if any(not k.isidentifier() for k in fields):
        return {"ok": False, "error": "every field name must be a valid Python identifier"}

    # #522: reject field names that collide with the auto-generated
    # ``id`` / ``user_id`` columns the template lays down. Pre-fix,
    # ``add_model(name="Thing", fields={"id": "str"})`` wrote a class
    # body with ``id`` declared twice — Python's "last definition wins"
    # silently overrode the primary-key column with the consumer's
    # ``id: str``, leaving the table without the intended PK. Same
    # family as the #484 reserved-class-name guard, except this fires
    # on the column axis. We check per_user separately because
    # ``user_id`` is only generated on per_user=True tables — rejecting
    # ``user_id`` on a global table would be a false positive.
    auto_field_set = (
        _RESERVED_AUTO_FIELD_NAMES_PER_USER if per_user else _RESERVED_AUTO_FIELD_NAMES_GLOBAL
    )
    for field_name in fields:
        if field_name in auto_field_set:
            return {
                "ok": False,
                "error": (
                    f"field name {field_name!r} is reserved "
                    "(auto-generated by parbaked); remove it from your "
                    "fields dict"
                ),
            }

    # #523/#558: Pydantic v2 reserves ``model_config`` / ``model_fields``
    # / ``model_validate`` / etc. on every BaseModel subclass — SQLModel
    # inherits from BaseModel, so a column named ``model_config``
    # collides at class-construction time with ``PydanticUserError``.
    # #599: SQLAlchemy / SQLModel reserve ``metadata`` / ``__tablename__``
    # / ``__table__`` / etc. on every DeclarativeBase subclass — same
    # crash mode (``InvalidRequestError`` at class construction), same
    # carry-over gap (isidentifier let them through). Reject both sets
    # explicitly so the agent gets a structured error rather than a
    # write-then-fail on ``import models``.
    for field_name in fields:
        if field_name in _PYDANTIC_RESERVED_FIELD_NAMES:
            return {
                "ok": False,
                "error": (
                    f"field name {field_name!r} conflicts with a "
                    "Pydantic-reserved name; pick a different field name"
                ),
            }
        if field_name in _SQLALCHEMY_RESERVED_FIELD_NAMES:
            return {
                "ok": False,
                "error": (
                    f"field name {field_name!r} conflicts with a "
                    "SQLAlchemy-reserved name; pick a different field "
                    "name"
                ),
            }

    # #612: dunder names (``__*__``) are Python class-protocol hooks the
    # metaclass silently absorbs at class construction — they never
    # become SQLModel columns. Runs AFTER the SQLAlchemy-reserved check
    # so the explicit reserved dunders (``__tablename__`` etc.) still
    # get the SQLAlchemy-flavoured error; this catch-all then rejects
    # every other ``__*__`` pattern with a dunder-flavoured error.
    # #617: single-leading-underscore names (``_internal`` / ``_cache``)
    # are Pydantic v2 PrivateAttr — same silent-swallow failure mode,
    # broader trigger. Runs AFTER the dunder check so ``__init__`` keeps
    # the dunder-flavoured error rather than getting recategorised.
    for field_name in fields:
        if _DUNDER_FIELD_NAME_RE.match(field_name):
            return {
                "ok": False,
                "error": (
                    f"field name {field_name!r} is a Python dunder; "
                    "dunder names are absorbed by the metaclass and "
                    "never become columns — pick a different field name"
                ),
            }
        if _PRIVATE_FIELD_NAME_RE.match(field_name):
            return {
                "ok": False,
                "error": (
                    f"field name {field_name!r} starts with a single "
                    "underscore; Pydantic v2 treats single-underscore "
                    "names as PrivateAttr and never creates a column "
                    "for them — pick a different field name (trailing "
                    "underscore like 'foo_' is fine)"
                ),
            }

    # #642 (DoS-priority): cap annotation length BEFORE ``ast.parse``.
    # Pre-fix, a multi-MB nested annotation (e.g. ``"list[" * 100000 +
    # "int" + "]" * 100000``) blew Python's recursion limit inside
    # ``_is_safe_annotation`` → raw ``RecursionError`` crashed the MCP
    # server. 1024 chars is generous — legitimate annotations are short
    # (``"str"``, ``"int | None"``, ``"datetime"``) — and the cap fires
    # before any parsing so the pathological-depth payload never reaches
    # the AST walker.
    MAX_ANNOTATION_LEN = 1024
    for field_name, annotation in fields.items():
        if not isinstance(annotation, str):
            return {
                "ok": False,
                "error": (
                    f"annotation for {field_name!r} must be a string, "
                    f"got {type(annotation).__name__}"
                ),
            }
        if len(annotation) > MAX_ANNOTATION_LEN:
            return {
                "ok": False,
                "error": (
                    f"annotation for {field_name!r} too long: "
                    f"{len(annotation)} chars (max {MAX_ANNOTATION_LEN})"
                ),
            }

    if any(not _is_safe_annotation(v) for v in fields.values()):
        return {"ok": False, "error": "invalid field annotation"}

    # #524: the rendered class body references each annotation by name
    # at import time. Pre-fix, ``add_model(fields={"when": "datetime"})``
    # wrote ``when: datetime`` into ``models.py`` but never added the
    # ``from datetime import datetime`` import — the next reload
    # crashed with ``NameError: name 'datetime' is not defined``. We
    # restrict annotations to the closed set of names parbaked knows
    # how to auto-import (Python built-ins + the per-class template's
    # ``UUID`` / ``datetime``). This is stricter than ideal — a real
    # project will eventually want ``Decimal`` / ``date`` / a custom
    # enum — but the alternative is writing a class body that crashes
    # on import. Hand-editing ``models.py`` is the documented escape
    # hatch and the rejection message points there.
    for annotation in fields.values():
        # #635/#640: reject dotted (``datetime.datetime``,
        # ``str.__class__``), top-level tuple (``"(str, int)"``),
        # bare ``ast.Constant`` (``"42"``, ``'"hello"'``) and
        # ``ast.Subscript`` (``"int[str]"``, ``"list[list[int]]"``)
        # annotations before the root-name allow-list — each slips past
        # ``_collect_annotation_root_names`` (resolving to a leftmost
        # ``ast.Name`` that IS in the auto-import set, or to no Name at
        # all) and crashes the next ``parbaked dev`` boot because the
        # resolved type has no SQLAlchemy mapping. Same write-then-fail
        # family as #524 / #623.
        offending = _top_level_unsupported_annotation(annotation)
        if offending is None:
            unsupported = sorted(
                n
                for n in _collect_annotation_root_names(annotation)
                if n not in _AUTO_IMPORTABLE_TYPES
            )
            if unsupported:
                offending = unsupported[0]
        if offending is not None:
            supported_list = ", ".join(sorted(_AUTO_IMPORTABLE_TYPES))
            return {
                "ok": False,
                "error": (
                    f"type {offending!r} is not in parbaked's "
                    f"auto-imported set ({{{supported_list}}}); use one "
                    f"of those or extend models.py by hand"
                ),
            }

    models_py = Path("models.py")

    # Refuse to append a second ``class <name>(SQLModel, ...)`` when one
    # already exists — the duplicate sneaks past the previous write logic
    # and the next ``parbaked dev`` boot crashes with SQLAlchemy's
    # class-registry collision error (#415). Mirrors the AST-walk
    # precedent set by #301 for import deduplication; a string-match
    # check would false-positive on a commented example block.
    #
    # #531: compare case-insensitively. SQLModel derives
    # ``__tablename__`` from the class name lowercased — ``Thing`` and
    # ``THING`` resolve to the same table ``thing`` and SQLAlchemy's
    # MetaData rejects the second registration with
    # ``InvalidRequestError: Table 'thing' is already defined``. The
    # earlier #415 fix did an exact-case set membership check; an
    # agent CAPITALIZING a class name (a plausible vibe-coding move
    # when emphasizing an enum-ish entity) slipped through.
    existing_source = models_py.read_text() if models_py.exists() else ""
    existing_classes = _collect_top_level_class_names(existing_source)
    lowered_target = name.lower()
    for existing in existing_classes:
        if existing.lower() == lowered_target:
            if existing == name:
                return {
                    "ok": False,
                    "error": (
                        f"models.py already defines a class named "
                        f"{name!r}. Edit the existing definition or "
                        "pick a different name."
                    ),
                }
            return {
                "ok": False,
                "error": (
                    f"name {name!r} would clash case-insensitively "
                    f"with existing model {existing!r} in models.py — "
                    "SQLite stores table names case-folded; pick a "
                    "different name"
                ),
            }

    field_lines = "\n".join(_render_model_field(k, v) for k, v in fields.items())
    if per_user:
        block = textwrap.dedent(f"""

            class {name}(SQLModel, table=True):
                id: int | None = Field(default=None, primary_key=True)
                user_id: UUID = Field(foreign_key="users.id")
            """)
    else:
        # Global table — no user_id foreign key. Caller adds whatever
        # columns make sense via ``fields``.
        block = textwrap.dedent(f"""

            class {name}(SQLModel, table=True):
                id: int | None = Field(default=None, primary_key=True)
            """)
    if field_lines:
        block += field_lines + "\n"

    # Names the freshly-rendered class block references at runtime. We
    # diff this against the imports actually present in the file (via
    # ``_collect_imported_names``) and prepend whichever are missing —
    # alphabetised, no duplicates, and only the ones this class needs.
    # ``UUID`` is intentionally absent for global tables: the rendered
    # body doesn't mention it, so dragging the import in would leave an
    # unused-import lint failure in user code.
    required_imports: dict[str, str] = {
        "Field": "from sqlmodel import Field, SQLModel",
        "SQLModel": "from sqlmodel import Field, SQLModel",
    }
    if per_user:
        required_imports["UUID"] = "from uuid import UUID"

    # #524: also pull in imports for stdlib type names the consumer
    # referenced in their annotations. ``_AUTO_IMPORTABLE_STDLIB_TYPES``
    # maps each name → its ``from X import Y`` statement; we only add
    # the ones actually used by this class, so a global table that
    # never mentions ``UUID`` / ``datetime`` doesn't accumulate an
    # unused-import lint failure.
    referenced_names: set[str] = set()
    for annotation in fields.values():
        referenced_names |= _collect_annotation_root_names(annotation)
    for stdlib_name, stdlib_import in _AUTO_IMPORTABLE_STDLIB_TYPES.items():
        if stdlib_name in referenced_names:
            required_imports[stdlib_name] = stdlib_import

    have = _collect_imported_names(existing_source)
    missing_statements = sorted(
        {stmt for name_, stmt in required_imports.items() if name_ not in have}
    )

    new_source = _insert_imports(existing_source, missing_statements) + block

    # Compile-check before persisting — if the result isn't parseable
    # Python we surface a structured error rather than writing broken
    # source (#301 acceptance: "agent learns it didn't work rather than
    # getting a 'success' lie"). We never roll back a previously-good
    # file because we haven't written yet.
    try:
        ast.parse(new_source)
    except SyntaxError as exc:
        return {
            "ok": False,
            "error": f"generated models.py would not parse: {exc.msg} (line {exc.lineno})",
        }

    models_py.write_text(new_source)

    auto_fields = ["id", "user_id"] if per_user else ["id"]
    return {
        "ok": True,
        "file": str(models_py),
        "model": name,
        "fields": list(fields.keys()) + auto_fields,
        "per_user": per_user,
    }
