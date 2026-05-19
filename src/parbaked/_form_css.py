"""Shared CSS for parbaked's full-page form shells.

Three forms in the kernel used to ship near-identical card / label / input
/ button / .err CSS inline:

- ``admin.py``'s ``_LOGIN_FORM_HTML`` (admin sign-in: password or email).
- ``auth/router.py``'s ``_RESET_FORM_HTML`` (password reset).
- A now-removed ``_ADMIN_CLAIM_FORM_HTML`` (admin-invite, deleted in #130).

The CSS was byte-for-byte identical except for two cosmetic deltas: the
reset form had ``margin-top: 12px`` on ``label`` (because it stacks two
inputs and needs the breathing room), and the admin login form carried
an extra ``.ok`` class for its "check your inbox" message. Both deltas
were harmless to harmonise, so this module exports a single
``_FORM_CSS`` constant covering both rules. The reset form's label
spacing is now applied to admin login too — visible only as a slightly
larger gap between the sub-text and the single password input on the
admin login page, no functional impact (#188 item 5).

This is a one-time shared constant, not an extensible theming layer.
Consumers wanting custom-styled forms should ship their own HTML; this
module exists solely to keep the kernel's three (now two) forms from
drifting.
"""

from __future__ import annotations

# Two-brace ``{{`` / ``}}`` are kept literal so the constant can be
# spliced into a ``str.format`` template without re-escaping every CSS
# rule. Callers do:
#
#     _FORM_HTML = "... <style>" + _FORM_CSS + "</style> ..."
#
# and the ``str.format`` placeholders in the surrounding HTML still
# resolve correctly because the CSS contributes no ``{x}``-style
# placeholders of its own.
_FORM_CSS = """\
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
          background: #f6f7f9; color: #111; margin: 0; padding: 0;
          min-height: 100vh; display: flex; align-items: center;
          justify-content: center; }}
  .card {{ background: white; padding: 32px; border-radius: 8px;
           border: 1px solid #e5e7eb; max-width: 360px; width: 100%; }}
  h1 {{ margin: 0 0 6px 0; font-size: 18px; }}
  .sub {{ margin: 0 0 24px 0; font-size: 13px; color: #6b7280; }}
  label {{ display: block; font-size: 13px; margin-bottom: 4px;
           margin-top: 12px; color: #374151; }}
  input {{ width: 100%; padding: 10px 12px; border: 1px solid #d1d5db;
           border-radius: 6px; font-size: 14px; box-sizing: border-box; }}
  button {{ width: 100%; padding: 10px; background: #111; color: white;
            border: 0; border-radius: 6px; font-weight: 500;
            font-size: 14px; cursor: pointer; margin-top: 16px; }}
  .err {{ color: #b91c1c; font-size: 13px; margin: 8px 0 0 0; }}
  .ok {{ color: #166534; font-size: 13px; margin: 8px 0 0 0; }}\
"""
