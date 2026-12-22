"""Alias of elro.k1.api, kept for backwards compatibility."""

import sys

from elro.k1 import api

from elro.k1.api import *  # noqa: F401,F403 (for type checkers)

sys.modules[__name__] = api
