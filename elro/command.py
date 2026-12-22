"""Alias of elro.k1.command, kept for backwards compatibility."""

import sys

from elro.k1 import command

from elro.k1.command import *  # noqa: F401,F403 (for type checkers)

sys.modules[__name__] = command
