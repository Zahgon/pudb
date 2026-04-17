from __future__ import annotations

import os
import sys

from IPython import get_ipython
from IPython.core.magic import register_line_magic


def pudb(line):
    """
    Debug a script (like %run -d) in the IPython process, using PuDB.

    Usage:

    %pudb test.py [args]
        Run script test.py under PuDB.
    """
    pass


register_line_magic(pudb)


def debugger(self, force=False):
    """Call the PuDB debugger."""
    from logging import error
    if not (force or self.call_pdb):
        return

    if not hasattr(sys, "last_traceback"):
        error("No traceback has been produced, nothing to debug.")  # noqa: LOG015
        return

    from pudb import pm

    with self.readline_no_record:
        pm()


ip = get_ipython()
ip.__class__.debugger = debugger
