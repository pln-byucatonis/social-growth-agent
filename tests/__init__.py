# Test modules import their siblings as top-level modules (`from helpers import make`). That works
# under `python -m unittest discover -s tests` (tests/ is the top-level dir), and this shim makes it
# work when a module is run as part of the package too: `python -m unittest tests.test_oauth`.
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
