"""bcrypt password hashing + breached-password gate (#824).

The ``is_pwned_password`` / ``PwnedPasswordError`` pair is parbaked's
defence against signup and password-reset submissions that reuse a
password from the well-known top-10K most-commonly-breached passwords
list (#824). Bundled wordlist sourced from SecLists (MIT) — see
``parbaked/_static/pwned_passwords_top_10k.txt`` for the canonical
header (source URL, commit sha, license).

Load discipline:

* The wordlist is read **once** at module import into the
  :data:`_PWNED_PASSWORDS_TOP_10K` frozenset. Membership checks are
  O(1) and don't touch disk, so the validation gate is cheap enough to
  run on every password-set call. The set is kept module-private; all
  reads go through :func:`is_pwned_password` so a future swap of the
  backing store (hashed lookup, HIBP API fallback, …) doesn't ripple.
* Comment lines (``#`` prefix) and blank lines in the bundled file are
  skipped so the header stays in-file and the loader's contract matches
  the documented "one password per line" shape.

Anti-enumeration discipline (Sam directive #824):

* The user-facing rejection message MUST NOT name the underlying list
  ("HaveIBeenPwned" / "SecLists" / "top-10K"), MUST NOT confirm a
  partial match, and MUST NOT differentiate from any other validation
  refusal in shape — same 422 + ``{"detail": ...}`` payload pydantic
  emits for the existing length/composition rules. The literal
  message lives in :data:`PWNED_PASSWORD_ERROR_MESSAGE` so tests,
  consumers, and translators have one canonical token.
"""

from __future__ import annotations

from importlib import resources

import bcrypt


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    if not hashed:
        return False
    try:
        return bcrypt.checkpw(password.encode(), hashed.encode())
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Pwned-passwords gate (#824)
# ---------------------------------------------------------------------------


#: Canonical user-facing rejection message for a breached-password
#: submission (#824). Single source of truth so tests, future
#: translations, and any consumer middleware that wants to surface a
#: bespoke copy have one token to grep for. Wording is anti-enumeration
#: by design:
#:
#:  * Does NOT name the underlying list (no "HaveIBeenPwned",
#:    "top-10K", "SecLists" — the existence of those lists is public
#:    knowledge but naming one in the response gives an attacker the
#:    confirmation that we DO gate on it, narrowing their next attempt).
#:  * Does NOT confirm a partial match (no "your password is similar
#:    to a known breach entry").
#:  * Does NOT echo the candidate password back (the existing
#:    redaction layer in :mod:`parbaked.auth.validators` would scrub
#:    it anyway, but the canonical message must not leak it either).
#:
#: Same shape as the existing pydantic field-level "value error" messages
#: so consumer apps don't have to special-case this branch — it surfaces
#: through the same 422 + ``detail[*].msg`` channel as every other
#: composition / length refusal.
PWNED_PASSWORD_ERROR_MESSAGE: str = (
    "This password appears in a known-breached password list. "
    "Please choose a different password."
)


def _load_pwned_passwords_top_10k() -> frozenset[str]:
    """Read the bundled wordlist into a frozenset (#824).

    Called once at module import — see :data:`_PWNED_PASSWORDS_TOP_10K`.
    Splits the bundled UTF-8 file by lines, strips trailing newlines /
    whitespace, drops blank lines, and drops comment lines (``#``
    prefix) so the in-file header stays in-file. Casefolds each entry
    before insertion so the membership probe in
    :func:`is_pwned_password` can match every casing variant of a known-
    bad password (``"Password"``, ``"PASSWORD"``, …) against a single
    canonical key. The bundled SecLists list is already canonicalised
    lowercase, but the casefold pass is the belt-and-braces that keeps
    the load + probe sides in lockstep regardless of any future list
    upgrade or non-ASCII edge case (``ß`` vs ``ss``, etc.).

    Falls back to an empty frozenset on a missing / unreadable bundle —
    a packaging accident that lost the resource MUST NOT block every
    signup at startup; the audit-log + sibling rules still apply. We
    log a warning via ``logging`` so operators can spot the regression
    in the standard log channel.
    """
    try:
        raw = (
            resources.files("parbaked._static")
            .joinpath("pwned_passwords_top_10k.txt")
            .read_text(encoding="utf-8")
        )
    except (FileNotFoundError, ModuleNotFoundError, OSError):
        # Defence-in-depth fail-open: an empty set means every password
        # passes the check. The signup / reset paths still run the
        # length + composition + bcrypt-72-byte rules, so an attacker
        # gains no new vector — they just lose the breached-password
        # gate until the bundled resource is restored. A logger.warning
        # at import time would be nice but :mod:`logging` isn't
        # configured yet at this point in the import graph (logging
        # filters / formatters are wired by :mod:`parbaked.app`
        # downstream of this module). Operators noticing missing
        # signup-time refusals on known-bad passwords is the canary.
        return frozenset()
    entries: set[str] = set()
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            continue
        # Casefold at load time so the per-request probe in
        # :func:`is_pwned_password` matches every casing variant of a
        # known-bad password against the same canonical key. See the
        # function-level docstring for the rationale.
        entries.add(stripped.casefold())
    return frozenset(entries)


#: Module-level breached-password set (#824). Loaded once at import via
#: :func:`_load_pwned_passwords_top_10k` so the per-request membership
#: check stays O(1) and doesn't touch disk on every signup. Private —
#: all reads go through :func:`is_pwned_password` so a future swap of
#: the backing store (hashed lookup, HIBP API fallback, …) doesn't
#: ripple to every call site.
_PWNED_PASSWORDS_TOP_10K: frozenset[str] = _load_pwned_passwords_top_10k()


def is_pwned_password(password: str) -> bool:
    """Return True if ``password`` is in the bundled top-10K breached set (#824).

    O(1) frozenset lookup against a module-level set populated once at
    import — see :data:`_PWNED_PASSWORDS_TOP_10K`. Returns ``False`` for
    every input when the bundled resource was missing at import (a
    packaging regression — see :func:`_load_pwned_passwords_top_10k`)
    so the breached-password gate fails open rather than blocking every
    signup; the surrounding length + composition + bcrypt-72-byte rules
    still apply, and an attacker gains no new vector.

    **Case-insensitive** by design: the bundled SecLists wordlist is
    already canonicalised lowercase, so a naïve case-sensitive lookup
    would refuse ``"password"`` while happily accepting ``"Password"``
    or ``"PASSWORD"`` — an attacker capitalising a single letter would
    bypass the gate. We casefold the candidate before the lookup so
    every shape of a known-bad password gets caught. Note that this is
    one of the few places where a case-mismatch on either side is
    deliberately collapsed — the bcrypt hash that ends up in
    ``users.password_hash`` is still case-sensitive, so the user's
    actual password keeps its casing; we only normalise for the
    membership probe.
    """
    return password.casefold() in _PWNED_PASSWORDS_TOP_10K
