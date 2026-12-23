"""Alias of elro.k1.command, kept for backwards compatibility."""

import sys

from elro.k1 import command

# For type checkers
# pylint: disable-next=wildcard-import,unused-wildcard-import
from elro.k1.command import *  # noqa: F401,F403

sys.modules[__name__] = command
