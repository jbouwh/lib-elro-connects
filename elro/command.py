"""Alias of elro.k1.command, kept for backwards compatibility."""

import sys

from elro.k1 import command

sys.modules[__name__] = command
