"""Alias of elro.k1.api, kept for backwards compatibility."""

import sys

from elro.k1 import api

# For type checkers
# pylint: disable-next=wildcard-import,unused-wildcard-import
from elro.k1.api import *  # noqa: F401,F403

sys.modules[__name__] = api
