"""Alias of elro.k1.api, kept for backwards compatibility."""

import sys

from elro.k1 import api

sys.modules[__name__] = api
