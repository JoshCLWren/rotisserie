"""Every root suite, including a new test directory, starts without the operator's store."""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile

for _name in (
    "FACTORY_TURSO_URL",
    "FACTORY_TURSO_TOKEN_FILE",
    "FACTORY_TURSO_API_TOKEN",
    "FACTORY_STATE_SQLITE",
    "FACTORY_STATE_REQUIRED",
):
    os.environ.pop(_name, None)
# A zsh started by a test must not read the operator's ~/.zshenv, which exports them again.
_ZDOTDIR = tempfile.mkdtemp(prefix="rotisserie-tests-zsh-")
atexit.register(shutil.rmtree, _ZDOTDIR, ignore_errors=True)
os.environ["ZDOTDIR"] = _ZDOTDIR
