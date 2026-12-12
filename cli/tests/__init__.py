"""No CLI test may read or write the developer's real opp config or state: a saved credential there could be
sent to a real provider (a revoke, a token exchange). Each test that needs a directory of its own sets one."""

import atexit
import os
import shutil
import tempfile

_ISOLATED = tempfile.mkdtemp(prefix="opp-cli-tests-")
atexit.register(shutil.rmtree, _ISOLATED, ignore_errors=True)
os.environ["OPP_CONFIG_DIR"] = os.path.join(_ISOLATED, "config")
os.environ["XDG_STATE_HOME"] = os.path.join(_ISOLATED, "state")
