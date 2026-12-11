"""Ledger's Lab runtime."""
# Refuse to run beside a file that shadows a standard-library module (for
# example a hmac.py at the repository root, which `python -m runtime` would
# import ahead of the real one and so defeat every signature check). Only
# modules the interpreter has already loaded are used here.
import os as _os
import sys as _sys

_root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
_shadows = sorted(
    name for name in _os.listdir(_root)
    if (name[:-3] if name.endswith(".py") else name) in _sys.stdlib_module_names
    and (name.endswith(".py")
         or _os.path.isfile(_os.path.join(_root, name, "__init__.py"))))
if _shadows:
    raise SystemExit("Ledger's Lab refuses to run: these files shadow the Python standard "
                     "library: " + ", ".join(_shadows))
del _os, _sys, _root, _shadows
