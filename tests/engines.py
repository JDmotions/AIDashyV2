# Shared engines module.

# Every test module must see the SAME engines module object, because rates() and push_hist() keep
# their state in engines._STATE / engines._HIST. server.py loads engines.py by path at import time
# (server.py:129-132), so tests that import `engines` directly would otherwise get a second copy
# with separate dicts, and test_server_misc could not inject the module into the loaded server.

import importlib.util as ilu
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

spec = ilu.spec_from_file_location("engines", os.path.join(REPO, "engines.py"))
module = ilu.module_from_spec(spec)
# Register it under the plain name "engines" before executing, so both `import engines` in a test
# module and the importlib call inside server.py resolve to this one instance.
sys.modules["engines"] = module
spec.loader.exec_module(module)
