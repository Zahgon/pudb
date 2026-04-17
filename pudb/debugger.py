from __future__ import annotations


__copyright__ = """
Copyright (C) 2009-2017 Andreas Kloeckner
Copyright (C) 2014-2017 Aaron Meurer
"""

__license__ = """
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
"""


import bdb
import gc
import os
import sys
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
from functools import partial
from itertools import count
from os.path import splitext
from types import FrameType, ModuleType, TracebackType
from typing import TYPE_CHECKING, Any, ClassVar, Mapping, TextIO, TypeVar, cast, final

import urwid
from typing_extensions import ParamSpec, TypeAlias, override

from pudb.lowlevel import ConsoleSingleKeyReader, decode_lines, ui_log
from pudb.settings import get_save_config_path, load_config, save_config


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from pudb.source_view import SourceLine


P = ParamSpec("P")
ResultT = TypeVar("ResultT")

ExcInfo: TypeAlias = "tuple[type[BaseException], BaseException, TracebackType]"
OptExcInfo: TypeAlias = "ExcInfo | tuple[None, None, None]"


CONFIG = load_config()
save_config(CONFIG)

HELP_HEADER = r"""
Key Assignments: Use Arrow Down/Up or Page Down/Up to scroll.
"""

HELP_MAIN = rf"""
Keys:
    Ctrl-p - edit preferences

    n - step over ("next")
    s - step into
    c - continue
    r/f - finish current function
    t - run to cursor
    J - jump to line
    e - show traceback [post-mortem or in exception state]
    b - set/clear breakpoint
    Ctrl-e - open file at current line to edit with $EDITOR

    H - move to current line (bottom of stack)
    u - move up one stack frame
    d - move down one stack frame

    o - show console/output screen
    m - open module

    j/k - down/up
    l/h - right/left
    Ctrl-f/b - page down/up
    Ctrl-d/u - page down/up
    G/g - end/home

    L - show (file/line) location / go to line
    / - search
    ,/. - search next/previous

    {CONFIG["hotkeys_variables"]} - focus variables
    {CONFIG["hotkeys_stack"]} - focus stack
    {CONFIG["hotkeys_breakpoints"]} - focus breakpoint list
    {CONFIG["hotkeys_code"]} - focus code

    F1/? - show this help screen
    q - quit

    Ctrl-r - reload breakpoints from saved-breakpoints file
    Ctrl-c - when in continue mode, break back to PuDB
    Ctrl-l - redraw screen

Shell-related:
    ! - open the external shell (configured in the settings)
    {CONFIG["hotkeys_toggle_cmdline_focus"]} - toggle the internal shell focus

    +/- - grow/shrink inline shell (active in results scrollback)
    _/= - minimize/maximize inline shell (active in results scrollback)

    Ctrl-v - insert newline
    Ctrl-n/p, Arrow down/up - browse command history or clear/recall prompt
    Shift-Page down/up - browse in the results scrollback
    Tab - yes, there is (simple) tab completion
"""

HELP_SIDE = rf"""
Sidebar-related (active in sidebar):
    +/- - grow/shrink sidebar width
    _/= - minimize/maximize sidebar width
    [/] - grow/shrink relative height of active sidebar box

Keys in variables list:
    \/enter/space - expand/collapse
    h - collapse
    l - expand
    d/t/r/s/i/c - show default/type/repr/str/id/custom for this variable
    H - toggle highlighting
    @ - toggle repetition at top
    * - cycle attribute visibility: public/_private/__dunder__
    m - toggle method visibility
    w - toggle line wrapping
    n/insert - add new watch expression
    delete - remove watch expression
    e - edit options

Keys in stack list:
    enter - jump to frame
    Ctrl-e - open file at line to edit with $EDITOR

Keys in breakpoints list:
    enter - jump to breakpoint
    b - toggle breakpoint
    d - delete breakpoint
    e - edit breakpoint

Other keys:
    j/k - down/up
    l/h - right/left
    Ctrl-f/b - page down/up
    Ctrl-d/u - page down/up
    G/g - end/home

    {CONFIG["hotkeys_variables"]} - focus variables
    {CONFIG["hotkeys_stack"]} - focus stack
    {CONFIG["hotkeys_breakpoints"]} - focus breakpoint list
    {CONFIG["hotkeys_code"]} - focus code

    F1/? - show this help screen
    q - quit

    Ctrl-l - redraw screen
"""

HELP_LICENSE = r"""
License:
--------

PuDB is licensed to you under the MIT/X Consortium license:

Copyright (c) 2009-16 Andreas Kloeckner and contributors

Permission is hereby granted, free of charge, to any person
obtaining a copy of this software and associated documentation
files (the "Software"), to deal in the Software without
restriction, including without limitation the rights to use,
copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the
Software is furnished to do so, subject to the following
conditions:

The above copyright notice and this permission notice shall be
included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES
OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT
HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY,
WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR
OTHER DEALINGS IN THE SOFTWARE.
"""




def mod_exists(mod: ModuleType):
    if not hasattr(mod, "__file__"):
        return False
    if mod.__file__ is None:
        return False
    filename = mod.__file__

    base, ext = splitext(filename)
    ext = ext.lower()

    from os.path import exists

    if ext == ".pyc":
        return exists(base+".py")
    else:
        return ext == ".py"




# {{{ debugger interface

class Debugger(bdb.Bdb):
    _current_debugger: ClassVar[list[Debugger]] = []
    ui: DebuggerUI

    # FIXME: Explain the distinction between these two
    botframe: FrameType | None
    bottom_frame: FrameType | None

    enterframe: FrameType | None  # pyright: ignore[reportUninitializedInstanceVariable]

    steal_output: bool
    _continue_at_start__setting: bool
    _tty_file: TextIO | None

    curindex: int  # pyright: ignore[reportUninitializedInstanceVariable]

    current_line: SourceLine  # pyright: ignore[reportUninitializedInstanceVariable]

    def __init__(self,
                stdin: TextIO | None = None,
                stdout: TextIO | None = None,
                term_size: tuple[int, int] | None = None,
                steal_output: bool = False,
                _continue_at_start: bool = False,
                tty_file: TextIO | None = None,
                **kwargs: Any):

        if Debugger._current_debugger:
            raise ValueError("a Debugger instance already exists")

        # Pass remaining kwargs to python debugger framework
        bdb.Bdb.__init__(self, **kwargs)
        self.ui = DebuggerUI(self, stdin=stdin, stdout=stdout, term_size=term_size)
        self.steal_output = steal_output
        self._continue_at_start__setting = _continue_at_start
        self._tty_file = tty_file

        self.setup_state()

        if steal_output:
            raise NotImplementedError("output stealing")
            from io import StringIO
            self.stolen_output = sys.stderr = sys.stdout = StringIO()
            sys.stdin = StringIO("")  # avoid spurious hangs

        from pudb.settings import load_breakpoints
        for bpoint_descr in load_breakpoints():
            self.set_break(*bpoint_descr)

        # Okay, now we have a debugger
        self._current_debugger.append(self)

    def __del__(self):
        # according to https://stackoverflow.com/a/1481512/1054322, the garbage
        # collector cannot be relied on to  call this, so we call it explicitly
        # in a finally (see __init__.py:runscript). But then, the garbage
        # collector *might* call it, so it should tolerate being called twice.

        if self._current_debugger:
            assert self._current_debugger == [self]
            self._current_debugger.pop()
        if self._tty_file:
            self._tty_file.close()
            self._tty_file = None


    @override
    def set_trace(self,
                frame: FrameType | None = None,
                as_breakpoint: bool | None = None,
                paused: bool = True,
            ):
        """Start debugging from `frame`.

        If frame is not specified, debugging starts from caller's frame.

        Unlike Bdb.set_trace(), this does not call self.reset(), which causes
        the debugger to enter bdb source code. This also implements treating
        set_trace() calls as breakpoints in the PuDB UI.

        If as_breakpoint=True (the default), this call will be treated like a
        breakpoint in the UI (you can press 'b' on it to disable breaking
        here).

        If paused=False, the debugger will not break here.
        """
        if as_breakpoint is None:
            if not paused:
                as_breakpoint = False
            else:
                as_breakpoint = True

        if frame is None:
            frame = sys._getframe().f_back
            assert frame is not None

        # See pudb issue #52. If this works well enough we should upstream to
        # stdlib bdb.py.
        # self.reset()
        self.enterframe = frame

        thisframe = frame
        while thisframe:
            thisframe.f_trace = self.trace_dispatch
            self.botframe = thisframe
            if sys.version_info >= (3, 13):
                # save trace flags, to be restored by set_continue
                self.frame_trace_lines_opcodes[thisframe] = (  # pylint: disable=no-member
                    thisframe.f_trace_lines,
                    thisframe.f_trace_opcodes)

                # We need f_trace_lines == True for the debugger to work
                thisframe.f_trace_lines = True

            thisframe = thisframe.f_back

        frame_info = (self.canonic(frame.f_code.co_filename), frame.f_lineno)
        if frame_info not in self.set_traces or self.set_traces[frame_info]:
            if as_breakpoint:
                self.set_traces[frame_info] = True
                if self.ui.source_code_provider is not None:
                    self.ui.set_source_code_provider(
                            self.ui.source_code_provider, force_update=True)

            if paused:
                self._set_stopinfo(frame, None)
            else:
                self.set_continue()
            sys.settrace(self.trace_dispatch)
        else:
            return



    def setup_state(self):
        self.bottom_frame = None
        self.mainpyfile = ""
        self._wait_for_mainpyfile = False
        self._continue_at_start = self._continue_at_start__setting
        self.current_bp = None
        self.post_mortem = False
        # Mapping of (filename, lineno) to bool. If True, will stop on the
        # set_trace() call at that location.
        self.set_traces = {}

    def restart(self):
        from linecache import checkcache
        checkcache()
        self.ui.set_source_code_provider(NullSourceCodeProvider())
        self.setup_state()


    def set_frame_index(self, index: int):
        self.curindex = index
        if index < 0 or index >= len(self.stack):
            return

        self.curframe, lineno = self.stack[index]

        filename = self.curframe.f_code.co_filename

        import linecache
        if not linecache.getlines(filename):
            code = cast("str | None",
                        self.curframe.f_globals.get("_MODULE_SOURCE_CODE"))
            if code is not None:
                self.ui.set_current_line(lineno,
                        DirectSourceCodeProvider(
                            self.curframe.f_code.co_name, code))
            else:
                self.ui.set_current_line(lineno,
                        NullSourceCodeProvider())

        else:
            self.ui.set_current_line(lineno,
                FileSourceCodeProvider(self, filename))

        self.ui.update_var_view()
        self.ui.update_stack()

        self.ui.stack_list._w.set_focus(self.ui.translate_ui_stack_index(index))




    def get_shortened_stack(self, frame, tb):
        if tb is not None:
            frame = None
        stack, index = self.get_stack(frame, tb)

        for i, (s_frame, _lineno) in enumerate(stack):
            if s_frame is self.bottom_frame and index >= i:
                stack = stack[i:]
                index -= i

        return stack, index

    def interaction(self,
                frame: FrameType | None,
                exc_tuple: TracebackType | OptExcInfo | None = None,
                show_exc_dialog: bool = True):
        if exc_tuple is None:
            tb = None
        elif isinstance(exc_tuple, TracebackType):
            # For API compatibility with other debuggers, the second variable
            # can be a traceback object.  In that case, we need to retrieve the
            # corresponding exception tuple.
            tb = exc_tuple
            exc, = (exc for exc in gc.get_referrers(tb)
                    if getattr(exc, "__traceback__", None) is tb)
            exc_tuple = type(exc), exc, tb
        else:
            tb = exc_tuple[2]

        if frame is None:
            assert tb is not None
            walk_frame = tb.tb_frame
        else:
            walk_frame = frame

        found_bottom_frame = False
        while True:
            if walk_frame is self.bottom_frame:
                found_bottom_frame = True
                break
            if walk_frame is None:
                break
            walk_frame = walk_frame.f_back

        if not found_bottom_frame and not self.post_mortem:
            # We aren't supposed to be debugging this.
            return

        self.stack, index = self.get_shortened_stack(frame, tb)

        if self.post_mortem:
            index = len(self.stack)-1

        self.set_frame_index(index)

        self.ui.call_with_ui(self.ui.interaction, exc_tuple,
                show_exc_dialog=show_exc_dialog)

    def get_stack_situation_id(self):
        return str(id(self.stack[self.curindex][0].f_code))

    @override
    def user_call(self, frame: FrameType, argument_list: None):
        """This method is called when there is the remote possibility
        that we ever need to stop in this function."""
        pass

    @override
    def user_line(self, frame: FrameType):
        """This function is called when we stop or break at this line."""
        pass

    def user_return(self, frame, return_value):
        """This function is called when a return trap is set here."""
        pass


    def user_exception(self, frame, exc_info):
        """This function is called if an exception occurs,
        but only if we are to stop at or just below this level."""
        pass

    # {{{ entrypoints

    def _runscript(self, filename):
        # Provide separation from current __main__, which is likely
        # pudb.__main__ run.  Preserving its namespace is not important, and
        # having the script share it ensures that, e.g., pickle can find
        # types defined there:
        # https://github.com/inducer/pudb/issues/331

        import __main__
        __main__.__dict__.clear()
        __main__.__dict__.update({
            "__name__": "__main__",
            "__file__": filename,
            "__builtins__": __builtins__,
            })

        # When bdb sets tracing, a number of call and line events happens
        # BEFORE debugger even reaches user's code (and the exact sequence of
        # events depends on python version). So we take special measures to
        # avoid stopping before we reach the main script (see user_line and
        # user_call for details).
        self._wait_for_mainpyfile = True
        self.mainpyfile = self.canonic(filename)
        statement = f'exec(compile(open("{filename}").read(), "{filename}", "exec"))'

        # Set up an interrupt handler
        from pudb import set_interrupt_handler
        set_interrupt_handler()

        # Implicitly runs in the namespace of __main__.
        self.run(statement)

    def _runmodule(self, module_name):
        # This is basically stolen from the pdb._runmodule from CPython 3.8
        # https://github.com/python/cpython/blob/a1d3be4623c8ec7069bd34ccdce336be9cdeb644/Lib/pdb.py#L1530
        import runpy
        _mod_name, mod_spec, code = runpy._get_module_details(module_name)

        self.mainpyfile = self.canonic(code.co_filename)
        import __main__
        __main__.__dict__.clear()
        __main__.__dict__.update({
            "__name__": "__main__",
            "__file__": self.mainpyfile,
            "__spec__": mod_spec,
            "__builtins__": __builtins__,
            "__package__": mod_spec.parent,
            "__loader__": mod_spec.loader,
        })

        self._wait_for_mainpyfile = True

        self.run(code)




    # }}}

# }}}


# UI stuff --------------------------------------------------------------------

from pudb.ui_tools import (
    BreakpointFrame,
    EventListener,
    SearchController,
    SelectableText,
    SignalWrap,
    StackFrame,
    UrwidSize,
    focus_widget_in_container,
    labelled_value,
    make_hotkey_markup,
)
from pudb.var_view import (
    FrameVarInfoKeeper,
    VarAccessLevel,
    VariableWidget,
    WatchExpression,
)


# {{{ display setup

try:
    import curses
except ImportError:
    curses = None


from urwid.display.raw import Screen as RawScreen


try:
    from urwid.display.curses import Screen as CursesScreen
except ImportError:
    CursesScreen = None


class ThreadsafeScreenMixin:
    """A Screen subclass that doesn't crash when running from a non-main thread."""

    def signal_init(self):
        """Initialize signal handler, ignoring errors silently."""
        pass

    def signal_restore(self):
        """Restore default signal handler, ignoring errors silently."""
        pass


class ThreadsafeRawScreen(ThreadsafeScreenMixin, RawScreen):
    pass


class ThreadsafeFixedSizeRawScreen(ThreadsafeScreenMixin, RawScreen):
    def __init__(self, **kwargs):
        self._term_size = kwargs.pop("term_size", None)
        super().__init__(**kwargs)

    def get_cols_rows(self):
        if self._term_size is not None:
            return self._term_size
        else:
            return 80, 24


if curses is not None:
    class ThreadsafeCursesScreen(ThreadsafeScreenMixin, RawScreen):
        pass

# }}}


# {{{ source code providers

class SourceCodeProvider(ABC):
    @abstractmethod
    def identifier(self) -> str:
        ...

    @abstractmethod
    def get_source_identifier(self) -> str | None:
        ...

    @abstractmethod
    def clear_cache(self):
        ...

    @abstractmethod
    def get_lines(self, debugger_ui: DebuggerUI) -> Sequence[SourceLine]:
        ...


class NullSourceCodeProvider(SourceCodeProvider):
    @override
    def __eq__(self, other: object):
        return type(self) is type(other)



    @override
    def clear_cache(self):
        pass

    @override
    def get_lines(self, debugger_ui: DebuggerUI):
        from pudb.source_view import SourceLine
        return [
                SourceLine(debugger_ui, "<no source code available>"),
                SourceLine(debugger_ui, ""),
                SourceLine(debugger_ui, "If this is generated code and you would "
                    "like the source code to show up here,"),
                SourceLine(debugger_ui, "add it to linecache.cache, like"),
                SourceLine(debugger_ui, ""),
                SourceLine(debugger_ui, "    import linecache"),
                SourceLine(debugger_ui, "    linecache.cache[filename] = "
                    "(size, mtime, lines, fullname)"),
                SourceLine(debugger_ui, ""),
                SourceLine(debugger_ui, "You can also set the attribute "
                    "_MODULE_SOURCE_CODE in the module in which this function"),
                SourceLine(debugger_ui, "was compiled to a string containing "
                    "the code."),
                ]


class FileSourceCodeProvider(SourceCodeProvider):
    file_name: str

    def __init__(self, debugger: Debugger, file_name: str):
        self.file_name = debugger.canonic(file_name)

    @override
    def __eq__(self, other: object):
        c_other = cast("FileSourceCodeProvider", other)
        return type(self) is type(other) and self.file_name == c_other.file_name




    @override
    def get_lines(self, debugger_ui: DebuggerUI):
        from pudb.source_view import SourceLine, format_source

        if self.file_name == "<string>":
            return [SourceLine(debugger_ui, self.file_name)]

        breakpoints = debugger_ui.debugger.get_file_breaks(self.file_name)[:]
        breakpoints = [lineno for lineno in breakpoints if
            any(bp.enabled
                for bp in debugger_ui.debugger.get_breaks(self.file_name, lineno))]
        breakpoints += [i for f, i in debugger_ui.debugger.set_traces if f
            == self.file_name and debugger_ui.debugger.set_traces[f, i]]
        try:
            from linecache import getlines
            lines = getlines(self.file_name)
            return format_source(
                    debugger_ui, list(decode_lines(lines)), set(breakpoints))
        except Exception:
            from traceback import format_exception
            debugger_ui.message("Could not load source file '{}':\n\n{}".format(
                self.file_name, "".join(format_exception(*sys.exc_info()))),
                title="Source Code Load Error")
            return [SourceLine(debugger_ui,
                f"Error while loading '{self.file_name}'.")]


@final
class DirectSourceCodeProvider(SourceCodeProvider):
    def __init__(self, func_name: str, code: str):
        self.function_name = func_name
        self.code = code

    @override
    def __eq__(self, other: object):
        c_other = cast("DirectSourceCodeProvider", other)
        return (
                type(self) is type(other)
                and self.function_name == c_other.function_name
                and self.code is c_other.code)



    @override
    def clear_cache(self):
        pass

    @override
    def get_lines(self, debugger_ui: DebuggerUI) -> Sequence[SourceLine]:
        from pudb.source_view import format_source

        lines = self.code.splitlines(True)
        return format_source(debugger_ui, list(decode_lines(lines)), set())

# }}}


class StoppedScreen:
    def __init__(self, screen):
        self.screen = screen

    def __enter__(self):
        self.screen.stop()
        return self

    def __exit__(self, exc_type, exc_value, exc_traceback):
        self.screen.start()



class DebuggerUI(FrameVarInfoKeeper):
    debugger: Debugger
    search_controller: SearchController
    last_module_filter: str
    source_code_provider: SourceCodeProvider | None
    source: urwid.SimpleListWalker[SourceLine]
    show_count: int
    current_line: SourceLine | None
    quit_event_loop: object

    current_exc_tuple: OptExcInfo | None  # pyright: ignore[reportUninitializedInstanceVariable]

    # {{{ constructor

    def __init__(self, dbg, stdin, stdout, term_size):
        FrameVarInfoKeeper.__init__(self)

        self.debugger = dbg

        from urwid import AttrMap

        from pudb.ui_tools import SearchController
        self.search_controller = SearchController(self)

        self.last_module_filter = ""

        # {{{ build ui

        # {{{ key bindings











        # }}}

        # {{{ left/source column

        self.source = urwid.SimpleListWalker([])
        self.source_list = urwid.ListBox(self.source)
        self.source_sigwrap = SignalWrap(self.source_list)
        self.source_attr = urwid.AttrMap(self.source_sigwrap, "source")
        self.source_hscroll_start = 0

        self.cmdline_contents = urwid.SimpleFocusListWalker([])
        self.cmdline_list = urwid.ListBox(self.cmdline_contents)
        import urwid_readline
        self.cmdline_edit = urwid_readline.ReadlineEdit([
            ("command line prompt", ">>> ")
            ])
        cmdline_edit_attr = urwid.AttrMap(self.cmdline_edit, "command line edit")
        self.cmdline_edit_sigwrap = SignalWrap(
                cmdline_edit_attr, is_preemptive=True)



        self.cmdline_history_path = os.path.join(get_save_config_path(),
                                                 "internal-cmdline-history.txt")

        self.cmdline_history = initialize_cmdline_history(self.cmdline_history_path)
        self.cmdline_saved_edit_text = ""
        self.cmdline_history_position = -1

        self.cmdline_edit_bar = urwid.Columns([
                self.cmdline_edit_sigwrap,
                (urwid.FIXED, 10, AttrMap(
                    urwid.Button("Clear", clear_cmdline_history),
                    "command line clear button", "command line focused button"))
                ])

        self.cmdline_pile = urwid.Pile([
            (urwid.FLOW, urwid.Text(
                f"Command line: [{CONFIG['hotkeys_toggle_cmdline_focus']}]")),
            (urwid.WEIGHT, 1, urwid.AttrMap(
                self.cmdline_list, "command line output")),
            (urwid.FLOW, self.cmdline_edit_bar),
            ])
        self.cmdline_sigwrap = SignalWrap(
                urwid.AttrMap(self.cmdline_pile, None, "focused sidebar")
                )
        self.cmdline_on = not CONFIG["hide_cmdline_win"]
        self.cmdline_weight = float(CONFIG.get("cmdline_height", 1))
        self.lhs_col = urwid.Pile([
            (urwid.WEIGHT, 5, self.source_attr),
            (urwid.WEIGHT, self.cmdline_weight if self.cmdline_on else 0,
                self.cmdline_sigwrap),
            ])

        # }}}

        # {{{ right column

        self.locals = urwid.SimpleListWalker([])
        self.var_list = SignalWrap(
                urwid.ListBox(self.locals))

        self.stack_walker = urwid.SimpleListWalker([])
        self.stack_list = SignalWrap(
                urwid.ListBox(self.stack_walker))

        self.bp_walker = urwid.SimpleListWalker([])
        self.bp_list = SignalWrap(
                urwid.ListBox(self.bp_walker))

        self.rhs_col = urwid.Pile([
            (urwid.WEIGHT, float(CONFIG["variables_weight"]), AttrMap(urwid.Pile([
                (urwid.FLOW, urwid.Text(make_hotkey_markup("_Variables:"))),
                AttrMap(self.var_list, "variables"),
                ]), None, "focused sidebar"),),
            (urwid.WEIGHT, float(CONFIG["stack_weight"]), AttrMap(urwid.Pile([
                (urwid.FLOW, urwid.Text(make_hotkey_markup("_Stack:"))),
                AttrMap(self.stack_list, "stack"),
                ]), None, "focused sidebar"),),
            (urwid.WEIGHT, float(CONFIG["breakpoints_weight"]), AttrMap(urwid.Pile([
                (urwid.FLOW, urwid.Text(make_hotkey_markup("_Breakpoints:"))),
                AttrMap(self.bp_list, "breakpoint"),
                ]), None, "focused sidebar"),),
            ])
        self.rhs_col_sigwrap = SignalWrap(self.rhs_col)


        add_vi_nav_keys(self.rhs_col_sigwrap)
        add_help_keys(self.rhs_col_sigwrap, helpside)

        # }}}

        self.columns = urwid.Columns(
                    [
                        (urwid.WEIGHT, 1, self.lhs_col),
                        (urwid.WEIGHT, float(CONFIG["sidebar_width"]),
                            self.rhs_col_sigwrap),
                        ],
                    dividechars=1)

        self.caption = urwid.Text("")
        header = urwid.AttrMap(self.caption, "header")
        self.top = SignalWrap(urwid.Frame(
            urwid.AttrMap(self.columns, "background"),
            header))

        # }}}


        # {{{ variables listeners

        def get_inspect_info(id_path, read_only=False):
            return (self.get_frame_var_info(read_only)
                    .get_inspect_info(id_path, read_only))





        self.var_list.listen("\\", change_var_state)
        self.var_list.listen(" ", change_var_state)
        self.var_list.listen("h", change_var_state)
        self.var_list.listen("l", change_var_state)
        self.var_list.listen("d", change_var_state)
        self.var_list.listen("t", change_var_state)
        self.var_list.listen("r", change_var_state)
        self.var_list.listen("s", change_var_state)
        self.var_list.listen("i", change_var_state)
        self.var_list.listen("c", change_var_state)
        self.var_list.listen("H", change_var_state)
        self.var_list.listen("@", change_var_state)
        self.var_list.listen("*", change_var_state)
        self.var_list.listen("w", change_var_state)
        self.var_list.listen("m", change_var_state)
        self.var_list.listen("enter", change_var_state)
        self.var_list.listen("e", edit_inspector_detail)
        self.var_list.listen("n", insert_watch)
        self.var_list.listen("insert", insert_watch)
        self.var_list.listen("delete", change_var_state)

        self.var_list.listen("[", partial(change_rhs_box, "variables", 0, -1))
        self.var_list.listen("]", partial(change_rhs_box, "variables", 0, 1))

        # }}}

        # {{{ stack listeners


        self.stack_list.listen("enter", examine_frame)



        self.stack_list.listen("ctrl e", open_editor_on_stack_frame)




        self.stack_list.listen("H", move_stack_top)
        self.stack_list.listen("u", move_stack_up)
        self.stack_list.listen("d", move_stack_down)

        self.stack_list.listen("[", partial(change_rhs_box, "stack", 1, -1))
        self.stack_list.listen("]", partial(change_rhs_box, "stack", 1, 1))

        # }}}

        # {{{ breakpoint listeners








        self.bp_list.listen("enter", show_breakpoint)
        self.bp_list.listen("d", handle_delete_breakpoint)
        self.bp_list.listen("s", save_breakpoints)
        self.bp_list.listen("e", examine_breakpoint)
        self.bp_list.listen("b", enable_disable_breakpoint)
        self.bp_list.listen("H", move_stack_top)

        self.bp_list.listen("[", partial(change_rhs_box, "breakpoints", 2, -1))
        self.bp_list.listen("]", partial(change_rhs_box, "breakpoints", 2, 1))

        # }}}

        # {{{ source listeners
















        self.source_sigwrap.listen("n", next_line)
        self.source_sigwrap.listen("s", step)
        self.source_sigwrap.listen("f", finish)
        self.source_sigwrap.listen("r", finish)
        self.source_sigwrap.listen("c", cont)
        self.source_sigwrap.listen("t", run_to_cursor)
        self.source_sigwrap.listen("J", jump_to_cursor)

        self.source_sigwrap.listen("L", go_to_line)
        self.source_sigwrap.listen("/", search)
        self.source_sigwrap.listen(",", search_previous)
        self.source_sigwrap.listen(".", search_next)

        self.source_sigwrap.listen("b", toggle_breakpoint)
        self.source_sigwrap.listen("m", partial(pick_module, self))

        self.source_sigwrap.listen("H", move_stack_top)
        self.source_sigwrap.listen("u", move_stack_up)
        self.source_sigwrap.listen("d", move_stack_down)

        # left/right scrolling have to be handled specially, normal vi keys
        # don't cut it
        self.source_sigwrap.listen("h", scroll_left)
        self.source_sigwrap.listen("l", scroll_right)

        add_vi_nav_keys(self.source_sigwrap)
        add_help_keys(self.source_sigwrap, helpmain)

        # }}}

        # {{{ command line listeners









        self.cmdline_edit_sigwrap.listen("tab", cmdline_tab_complete)
        self.cmdline_edit_sigwrap.listen("ctrl v", cmdline_append_newline)
        self.cmdline_edit_sigwrap.listen("enter", cmdline_exec)
        self.cmdline_edit_sigwrap.listen("down", cmdline_history_next)
        self.cmdline_edit_sigwrap.listen("up", cmdline_history_prev)
        self.cmdline_edit_sigwrap.listen("ctrl n", cmdline_history_next)
        self.cmdline_edit_sigwrap.listen("ctrl p", cmdline_history_prev)
        self.cmdline_edit_sigwrap.listen("esc", toggle_cmdline_focus)

        self.top.listen(CONFIG["hotkeys_toggle_cmdline_focus"], toggle_cmdline_focus)

        # {{{ command line sizing






        self.cmdline_sigwrap.listen("=", max_cmdline)
        self.cmdline_sigwrap.listen("+", grow_cmdline)
        self.cmdline_sigwrap.listen("_", min_cmdline)
        self.cmdline_sigwrap.listen("-", shrink_cmdline)
        for key in ("page up", "page down"):
            self.cmdline_sigwrap.listen("shift " + key, cmdline_results_scroll)

        # }}}

        # }}}

        # {{{ sidebar sizing






        self.rhs_col_sigwrap.listen("=", max_sidebar)
        self.rhs_col_sigwrap.listen("+", grow_sidebar)
        self.rhs_col_sigwrap.listen("_", min_sidebar)
        self.rhs_col_sigwrap.listen("-", shrink_sidebar)

        # }}}

        # {{{ top-level listeners








        class RHColumnFocuser:
            def __init__(self, idx):
                self.idx = idx

            def __call__(subself, w, size, key):  # noqa # pylint: disable=no-self-argument
                focus_widget_in_container(self.columns, self.rhs_col_sigwrap)
                self.rhs_col.focus_position = subself.idx






        self.top.listen("o", show_output)
        self.top.listen("ctrl r",
                        lambda w, size, key: reload_breakpoints_and_redisplay())
        self.top.listen("!", run_cmdline)
        self.top.listen("e", show_traceback)

        self.top.listen(CONFIG["hotkeys_code"], focus_code)
        self.top.listen(CONFIG["hotkeys_variables"], RHColumnFocuser(0))
        self.top.listen(CONFIG["hotkeys_stack"], RHColumnFocuser(1))
        self.top.listen(CONFIG["hotkeys_breakpoints"], RHColumnFocuser(2))

        self.top.listen("q", quit)
        self.top.listen("ctrl p", do_edit_config)
        self.top.listen("ctrl l", redraw_screen)

        self.top.listen("ctrl e", edit_current_frame)

        # }}}

        # {{{ setup

        want_curses_display = (
                CONFIG["display"] == "curses"
                or (
                    CONFIG["display"] == "auto"
                    and not (
                        os.environ.get("TERM", "").startswith("xterm")
                        or os.environ.get("TERM", "").startswith("rxvt")
                    )))

        if (want_curses_display
                and not (stdin is not None or stdout is not None)
                and CursesScreen is not None):
            self.screen = ThreadsafeCursesScreen()
        else:
            screen_kwargs = {}
            if stdin is not None:
                screen_kwargs["input"] = stdin
            if stdout is not None:
                screen_kwargs["output"] = stdout
            if term_size is not None:
                screen_kwargs["term_size"] = term_size

            if screen_kwargs:
                self.screen = ThreadsafeFixedSizeRawScreen(**screen_kwargs)
            else:
                self.screen = ThreadsafeRawScreen()

        del want_curses_display

        if curses:
            try:
                curses.setupterm()
            except Exception:
                # Something went wrong--oh well. Nobody will die if their
                # 256 color support breaks. Just carry on without it.
                # https://github.com/inducer/pudb/issues/78
                ui_log.warning(
                        "Curses failed to initialize. "
                        "Support for 256 colors will not be available.")
            else:
                color_support = curses.tigetnum("colors")

                if color_support == 256 and isinstance(self.screen, RawScreen):
                    self.screen.set_terminal_properties(256)

        self.setup_palette(self.screen)

        self.show_count = 0
        self.source_code_provider = None

        self.current_line = None

        self.quit_event_loop = False

        # }}}

    # }}}

    # {{{ UI helpers
    def add_cmdline_content(self, s, attr):
        s = s.rstrip("\n")

        from pudb.ui_tools import SelectableText
        self.cmdline_contents.append(
                urwid.AttrMap(SelectableText(s), attr, "focused "+attr))

        # scroll to end of last entry
        self.cmdline_list.set_focus_valign("bottom")
        self.cmdline_list.set_focus(len(self.cmdline_contents) - 1,
                coming_from="above")

        # Force the commandline to be visible
        self.set_cmdline_state(True)


    def set_cmdline_size(self, weight=None):
        if weight is None:
            weight = self.cmdline_weight

        self.lhs_col.contents[-1] = (
                self.lhs_col.contents[-1][0],
                (urwid.WEIGHT, weight))
        self.lhs_col._invalidate()

    def set_cmdline_state(self, state_on):
        if state_on != self.cmdline_on:
            self.cmdline_on = state_on
            self.set_cmdline_size(None if state_on else 0)

    def translate_ui_stack_index(self, index):
        # note: self-inverse

        if CONFIG["current_stack_frame"] == "top":
            return len(self.debugger.stack)-1-index
        elif CONFIG["current_stack_frame"] == "bottom":
            return index
        else:
            raise ValueError("invalid value for 'current_stack_frame' pref")

    def message(self,
                msg: str,
                title: str = "Message",
                extra_bindings: Sequence[
                    tuple[str, str | EventListener[urwid.Widget]]] | None = None,
            ):
        return self.call_with_ui(self.dialog,
                urwid.ListBox(urwid.SimpleListWalker([urwid.Text(msg)])),
                [("OK", True)], title=title, extra_bindings=extra_bindings)

    def run_edit_config(self):
        from pudb.settings import edit_config, save_config
        edit_config(self, CONFIG)
        save_config(CONFIG)

    def dialog(self,
                content: urwid.Widget,
                buttons_and_results: Sequence[tuple[str, object] | None],
                title: str | None = None,
                bind_enter_esc: bool = True,
                focus_buttons: bool = False,
                extra_bindings: Sequence[
                    tuple[str, str | EventListener[urwid.Widget]]] | None = None,
            ) -> object:
        if extra_bindings is None:
            extra_bindings = []

        Attr = urwid.AttrMap  # noqa

        if bind_enter_esc:
            content = SignalWrap(content)



            content.listen("enter", enter)
            content.listen("esc", esc)

        # Results get wrapped in tuples because the main loop considers the truthiness
        # of the value. Once wrapped in a tuple, (False,) is still truthy.
        button_widgets: list[urwid.Widget] = []
        for btn_descr in buttons_and_results:
            if btn_descr is None:
                button_widgets.append(urwid.Text(""))
            else:
                btn_text, btn_result = btn_descr
                button_widgets.append(
                        Attr(urwid.Button(btn_text,
                                    OnButtonEventLoopResultSetter(self, (btn_result,))),
                            "button", "focused button"))

        w = urwid.Columns([
            content,
            (urwid.FIXED, 15, urwid.ListBox(urwid.SimpleListWalker(button_widgets))),
            ], dividechars=1)

        if focus_buttons:
            w.focus_position = 1

        if title is not None:
            w = urwid.Pile([
                (urwid.FLOW, urwid.AttrMap(
                    urwid.Text(title, align="center"),
                    "dialog title")),
                (urwid.FIXED, 1, urwid.SolidFill()),
                w])

        w = SignalWrap(w)
        for key, binding in extra_bindings:
            if callable(binding):
                w.listen(key, binding)
            else:
                w.listen(key, ResultSettingEventHandler(self, (binding,)))

        w = urwid.LineBox(w)

        w = urwid.Overlay(w, self.top,
                align="center",
                valign="middle",
                width=("relative", 75),
                height=("relative", 75),
                )
        w = Attr(w, "background")

        return cast("tuple[object]", self.event_loop(w))[0]

    @staticmethod
    def setup_palette(screen):
        may_use_fancy_formats = not hasattr(urwid.escape, "_fg_attr_xterm")

        from pudb.theme import get_palette
        palette = get_palette(may_use_fancy_formats, CONFIG["theme"])
        if palette:
            screen.register_palette(palette)

    def show_exception_dialog(self, exc_tuple: OptExcInfo):
        from traceback import format_exception

        desc = (
            "The program has terminated abnormally because of an exception.\n\n"
            "A full traceback is below. You may recall this traceback at any "
            "time using the 'e' key. The debugger has entered post-mortem mode "
            "and will prevent further state changes."
        )
        tb_txt = "".join(format_exception(*exc_tuple))
        self._show_exception_dialog(
            description=desc,
            error_info=tb_txt,
            title="Program Terminated for Uncaught Exception",
            exit_loop_on_ok=True,
        )

    def show_internal_exc_dlg(self, exc_tuple: OptExcInfo):
        try:
            self._show_internal_exc_dlg(exc_tuple)
        except Exception:
            ui_log.exception("Error while showing error dialog")

    def _show_internal_exc_dlg(self, exc_tuple: OptExcInfo):
        from traceback import format_exception

        from pudb import VERSION

        desc = (
            "Pudb has encountered and safely caught an internal exception.\n\n"
            "The full traceback and some other information can be found "
            "below. Please report this information, along with details on "
            "what you were doing at the time the exception occurred, at: "
            "https://github.com/inducer/pudb/issues"
        )
        error_info = (
            "python version: {python}\n"
            "pudb version: {pudb}\n"
            "urwid version: {urwid}\n"
            "{tb}\n"
        ).format(
            python=sys.version.replace("\n", " "),
            pudb=VERSION,
            urwid=".".join(map(str, urwid.version.version)),
            tb="".join(format_exception(*exc_tuple))
        )

        self._show_exception_dialog(
            description=desc,
            error_info=error_info,
            title="Pudb Internal Exception Encountered",
        )

    def _show_exception_dialog(self,
                description: str,
                error_info: str,
                title: str,
                exit_loop_on_ok: bool = False):
        res = self.dialog(
            urwid.ListBox(urwid.SimpleListWalker([urwid.Text(
                f"{description}\n\n{error_info}"
            )])),
            title=title,
            buttons_and_results=[
                ("OK", exit_loop_on_ok),
                ("Save traceback", "save"),
            ],
        )
        if res == "save":
            self._save_traceback(error_info)

    def _save_traceback(self, error_info: str):
        try:
            from os.path import exists
            filename = next(
                fname for n in count()
                for fname in [f"traceback-{n}.txt" if n else "traceback.txt"]
                if not exists(fname)
            )

            with open(filename, "w") as outf:
                outf.write(error_info)

            self.message(f"Traceback saved as {filename}.", title="Success")

        except Exception:
            from traceback import format_exception
            io_tb_txt = "".join(format_exception(*sys.exc_info()))
            self.message(
                    "An error occurred while trying to write "
                    "the traceback:\n\n" + io_tb_txt,
                    title="I/O error")
    # }}}

    # {{{ UI enter/exit

    def _show(self):
        if self.show_count == 0:
            self.screen.start()
        self.show_count += 1

    def _hide(self):
        self.show_count -= 1
        if self.show_count == 0:
            self.screen.stop()

    def call_with_ui(self,
                f: Callable[P, ResultT],
                *args: P.args,
                **kwargs: P.kwargs
            ):
        import warnings


        with warnings.catch_warnings():
            warnings.resetwarnings()
            warnings.showwarning = myshowwarning

            self._show()
            try:
                return f(*args, **kwargs)
            finally:
                self._hide()

    # }}}

    # {{{ event loop

    def event_loop(self, toplevel: urwid.Widget | None = None) -> object:
        prev_quit_loop = self.quit_event_loop

        try:
            import pygments  # noqa
        except ImportError:
            if not hasattr(self, "pygments_message_shown"):
                self.pygments_message_shown = True
                self.message("Package 'pygments' not found. "
                        "Syntax highlighting disabled.")

        WELCOME_LEVEL = "e056"  # noqa
        if CONFIG["seen_welcome"] < WELCOME_LEVEL:
            CONFIG["seen_welcome"] = WELCOME_LEVEL
            from pudb import VERSION
            self.message(f"Welcome to PudB {VERSION}!\n\n"
                    "PuDB is a full-screen, console-based visual debugger for "
                    "Python.  Its goal is to provide all the niceties of modern "
                    "GUI-based debuggers in a more lightweight and "
                    "keyboard-friendly package. "
                    "PuDB allows you to debug code right where you write and test "
                    "it--in a terminal. If you've worked with the excellent "
                    "(but nowadays ancient) DOS-based Turbo Pascal or C tools, "
                    "PuDB's UI might look familiar.\n\n"
                    "If you're new here, welcome! The help screen "
                    "(invoked by hitting '?' after this message) should get you "
                    "on your way.\n"

                    "\nChanges in version 2025.1.5:\n\n"
                    "- No changes; 2025.1.4 released via trusted publishing\n"

                    "\nChanges in version 2025.1.4:\n\n"
                    "- Work around compatibility break in urwid 3.0.4 "
                    "(reported by Marc Salat)\n"

                    "\nChanges in version 2025.1.3:\n\n"
                    "- Actually fix module picking\n"
                    "- Fix bugs introduced by typing improvements\n"

                    "\nChanges in version 2025.1.2:\n\n"
                    "- Fix module picking\n"
                    "- Work towards improved type checking coverage\n"

                    "\nChanges in version 2025.1.1:\n\n"
                    "- Fix a call to format_exception (Lumír 'Frenzy' Balhar)\n"
                    "- Fix set_trace(paused=False) (Aaron Meurer)\n"
                    "- Expose post_mortem in pudb.remote (Gabriel Pettier)\n"
                    "- Work towards improved type checking coverage\n"

                    "\nChanges in version 2025.1:\n\n"
                    "- Fix compatibility with Urwid 3\n"
                    "- Allow leaving output screen with single key press "
                    "(Gerhard Sittig)\n"

                    "\nChanges in version 2024.1.3:\n\n"
                    "- Switch to hatchling build system\n"
                    "- Fix compatibility with Python 3.13\n"
                    "- Fix startup without write permissions (Fergal Armstrong)\n"

                    "\nChanges in version 2024.1.2:\n\n"
                    "- Fix separate-terminal debugging (Matt Rixman)\n"

                    "\nChanges in version 2024.1.1:\n\n"
                    "- Fix some urwid.util deprecation warnings\n"
                    "- Redirect pudb warnings to console\n"
                    "- Catch IndexError on empty Variables state "
                    "(Michael van der Kamp)\n"

                    "\nChanges in version 2024.1:\n\n"
                    "- Control remote debugging via env vars (Max Arnold)\n"
                    "- Adapt to, depend on urwid 2.4\n"
                    "- Make compatible with Python 3.13 (Will Shanks)\n"
                    "- Use co_lines mechanism for line finding executable lines"
                    "when available\n"

                    "\nChanges in version 2023.1:\n\n"
                    "- Add nord-256 theme (Jorge Gomez, Michael van der Kamp)\n"
                    "- Reorganize themes, add light gray theme "
                    "(Michael van der Kamp)\n"
                    "- Improve command line history handling (raphTec)\n"
                    "- Implement jump command (Aaron Meurer)\n"
                    "- Drop support for Python 3.6, 3.7\n"
                    "- Improve sidebar help (kwmiebach)\n"
                    "- Bug fixes\n"

                    "\nChanges in version 2022.1.3:\n\n"
                    "- Fix finding executable lines for Python 3.11 (Lumir Balhar)\n"
                    "- Fix the midnight theme (Aaron Meurer)\n"
                    "- Add a --continue flag (Michael van der Kamp)\n"
                    "- Various fixes\n"

                    "\nChanges in version 2022.1.2:\n\n"
                    "- Various fixes\n"

                    "\nChanges in version 2022.1.1:\n\n"
                    "- Fix ptpython shell invocation with nonempty argv (gh-510)\n"
                    "- Make some key bindings configurable (Cibin Mathew)\n"
                    "- Various cleanups (Michael van der Kamp)\n"

                    "\nChanges in version 2022.1:\n\n"
                    "- Add debug_remote_on_single_rank "
                    "(PR #498 by Matthias Diener)\n"
                    "- Improve remote debugging usability\n"
                    "- Bug fixes\n"

                    "\nChanges in version 2021.2:\n\n"
                    "- Remaster themes (Michael van der Kamp)\n"
                    "- Add more internal shell shortcuts (Huy Nguyen Quang)\n"
                    "- Save internal shell history between sessions "
                    "(Diego Velazquez)\n"
                    "- Various bug fixes\n"

                    "\nChanges in version 2021.1:\n\n"
                    "- Add shortcut to edit files in source and stack view "
                    "(Gábor Vecsei)\n"
                    "- Major improvements to the variable view "
                    "(Michael van der Kamp)\n"
                    "- Better internal error reporting (Michael van der Kamp)\n"

                    "\nChanges in version 2020.1:\n\n"
                    "- Add vi keys for the sidebar (Asbjørn Apeland)\n"
                    "- Add -m command line switch (Elias Dorneles)\n"
                    "- Debug forked processes (Jonathan Striebel)\n"
                    "- Robustness and logging for internal errors "
                    "(Michael Vanderkamp)\n"
                    "- 'Reverse' remote debugging (jen6)\n"

                    "\nChanges in version 2019.2:\n\n"
                    "- Auto-hide the command line (Mark Blakeney)\n"
                    "- Improve help and add jump to breakpoint (Mark Blakeney)\n"
                    "- Drop Py2.6 support\n"
                    "- Show callable attributes in var view\n"
                    "- Allow scrolling sidebar with j/k\n"
                    "- Fix setting breakpoints in Py3.8 (Aaron Meurer)\n"

                    "\nChanges in version 2019.1:\n\n"
                    "- Allow 'space' as a key to expand variables (Enrico Troeger)\n"
                    "- Have a persistent setting on variable visibility \n"
                    "  (Enrico Troeger)\n"
                    "- Enable/partially automate opening the debugger in another \n"
                    "  terminal (Anton Barkovsky)\n"
                    "- Make sidebar scrollable with j/k (Clayton Craft)\n"
                    "- Bug fixes.\n"

                    "\nChanges in version 2018.1:\n\n"
                    "- Bug fixes.\n"

                    "\nChanges in version 2017.1.4:\n\n"
                    "- Bug fixes.\n"

                    "\nChanges in version 2017.1.3:\n\n"
                    "- Add handling of safely_stringify_for_pudb to allow custom \n"
                    "  per-type stringification.\n"
                    "- Add support for custom shells.\n"
                    "- Better support for 2-wide characters in the var view.\n"
                    "- Bug fixes.\n"

                    "\nChanges in version 2017.1.2:\n\n"
                    "- Bug fixes.\n"

                    "\nChanges in version 2017.1.1:\n\n"
                    "- IMPORTANT: 2017.1 and possibly earlier versions had a \n"
                    "  bug with exponential growth of shell history for the \n"
                    "  'classic' shell, which (among other problems) could lead\n"
                    "  to slow startup of the classic shell. Check the file\n\n"
                    "  ~/.config/pudb/shell-history\n\n"
                    "  for size (and useful content) and delete/trim as needed.\n"

                    "\nChanges in version 2017.1:\n\n"
                    "- Many, many bug fixes (thank you to all who contributed!)\n"

                    "\nChanges in version 2016.2:\n\n"
                    "- UI improvements for disabled breakpoints.\n"
                    "- Bug fixes.\n"

                    "\nChanges in version 2016.1:\n\n"
                    "- Fix module browser on Py3.\n"

                    "\nChanges in version 2015.4:\n\n"
                    "- Support for (somewhat rudimentary) remote debugging\n"
                    "  through a telnet connection.\n"
                    "- Fix debugging of generated code in Python 3.\n"

                    "\nChanges in version 2015.3:\n\n"
                    "- Disable set_trace lines from the UI (Aaron Meurer)\n"
                    "- Better control over attribute visibility (Ned Batchelder)\n"

                    "\nChanges in version 2015.2:\n\n"
                    "- ptpython support (P. Varet)\n"
                    "- Improved rxvt support (Louper Rouch)\n"
                    "- More keyboard shortcuts in the command line"
                    "(Alex Sheluchin)\n"

                    "\nChanges in version 2015.1:\n\n"
                    "- Add solarized theme (Rinat Shigapov)\n"
                    "- More keyboard shortcuts in the command line"
                    "(Alexander Corwin)\n"

                    "\nChanges in version 2014.1:\n\n"
                    "- Make prompt-on-quit optional (Mike Burr)\n"
                    "- Make tab completion in the built-in shell saner\n"
                    "- Fix handling of unicode source\n"
                    "  (reported by Morten Nielsen and Buck Golemon)\n"

                    "\nChanges in version 2013.5.1:\n\n"
                    "- Fix loading of saved breakpoint conditions "
                    "(Antoine Dechaume)\n"
                    "- Fixes for built-in command line\n"
                    "- Theme updates\n"

                    "\nChanges in version 2013.5:\n\n"
                    "- Add command line window\n"
                    "- Uses curses display driver when appropriate\n"

                    "\nChanges in version 2013.4:\n\n"
                    "- Support for debugging generated code\n"

                    "\nChanges in version 2013.3.5:\n\n"
                    "- IPython fixes (Aaron Meurer)\n"
                    "- Py2/3 configuration fixes (Somchai Smythe)\n"
                    "- PyPy fixes (Julian Berman)\n"

                    "\nChanges in version 2013.3.4:\n\n"
                    "- Don't die if curses doesn't like what stdin/out are\n"
                    "  connected to.\n"

                    "\nChanges in version 2013.3.3:\n\n"
                    "- As soon as pudb is loaded, you can break to the debugger by\n"
                    "  evaluating the expression 'pu.db', where 'pu' is a new \n"
                    "  'builtin' that pudb has rudely shoved into the interpreter.\n"

                    "\nChanges in version 2013.3.2:\n\n"
                    "- Don't attempt to do signal handling if a signal handler\n"
                    "  is already set (Fix by Buck Golemon).\n"

                    "\nChanges in version 2013.3.1:\n\n"
                    "- Don't ship {ez,distribute}_setup at all.\n"
                    "  It breaks more than it helps.\n"

                    "\nChanges in version 2013.3:\n\n"
                    "- Switch to setuptools as a setup helper.\n"

                    "\nChanges in version 2013.2:\n\n"
                    "- Even more bug fixes.\n"

                    "\nChanges in version 2013.1:\n\n"
                    "- Ctrl-C will now break to the debugger in a way that does\n"
                    "  not terminate the program\n"
                    "- Lots of bugs fixed\n"

                    "\nChanges in version 2012.3:\n\n"
                    "- Python 3 support (contributed by Brad Froehle)\n"
                    "- Better search box behavior (suggested by Ram Rachum)\n"
                    "- Made it possible to go back and examine state from "
                    "'finished' window. (suggested by Aaron Meurer)\n"

                    "\nChanges in version 2012.2.1:\n\n"
                    "- Don't touch config files during install.\n"

                    "\nChanges in version 2012.2:\n\n"
                    "- Add support for BPython as a shell.\n"
                    "- You can now run 'python -m pudb script.py' on Py 2.6+.\n"
                    "  '-m pudb.run' still works--but it's four "
                    "keystrokes longer! :)\n"

                    "\nChanges in version 2012.1:\n\n"
                    "- Work around an API change in IPython 0.12.\n"

                    "\nChanges in version 2011.3.1:\n\n"
                    "- Work-around for bug in urwid >= 1.0.\n"

                    "\nChanges in version 2011.3:\n\n"
                    "- Finer-grained string highlighting "
                    "(contributed by Aaron Meurer)\n"
                    "- Prefs tweaks, instant-apply, top-down stack "
                    "(contributed by Aaron Meurer)\n"
                    "- Size changes in sidebar boxes (contributed by Aaron Meurer)\n"
                    "- New theme 'midnight' (contributed by Aaron Meurer)\n"
                    "- Support for IPython 0.11 (contributed by Chris Farrow)\n"
                    "- Support for custom stringifiers "
                    "(contributed by Aaron Meurer)\n"
                    "- Line wrapping in variables view "
                    "(contributed by Aaron Meurer)\n"

                    "\nChanges in version 2011.2:\n\n"
                    "- Fix for post-mortem debugging (contributed by 'Sundance')\n"

                    "\nChanges in version 2011.1:\n\n"
                    "- Breakpoints saved between sessions\n"
                    "- A new 'dark vim' theme\n"
                    "(both contributed by Naveen Michaud-Agrawal)\n"

                    "\nChanges in version 0.93:\n\n"
                    "- Stored preferences (no more pesky IPython prompt!)\n"
                    "- Themes\n"
                    "- Line numbers (optional)\n")
            from pudb.settings import save_config
            save_config(CONFIG)
            self.run_edit_config()

        try:
            if toplevel is None:
                toplevel = self.top

            self.size = self.screen.get_cols_rows()

            self.quit_event_loop = False

            while not self.quit_event_loop:
                canvas = toplevel.render(self.size, focus=True)
                self.screen.draw_screen(self.size, canvas)
                keys = self.screen.get_input()

                for k in keys:  # pylint: disable=not-an-iterable
                    if k == "window resize":
                        self.size = self.screen.get_cols_rows()
                    else:
                        try:
                            toplevel.keypress(self.size, k)
                        except Exception:
                            self.show_internal_exc_dlg(sys.exc_info())

            return self.quit_event_loop
        finally:
            self.quit_event_loop = prev_quit_loop

    # }}}

    # {{{ debugger-facing interface

    def interaction(self, exc_tuple: OptExcInfo | None, show_exc_dialog: bool = True):
        self.current_exc_tuple = exc_tuple

        from pudb import VERSION
        caption = [(None,
            f"PuDB {VERSION} - ?:help  n:next  s:step into  b:breakpoint  "
            "!:python command line")]

        if self.debugger.post_mortem:
            if show_exc_dialog and exc_tuple is not None:
                self.show_exception_dialog(exc_tuple)

            caption.extend([
                (None, " "),
                ("header warning", "[POST-MORTEM MODE]")
                ])
        elif exc_tuple is not None:
            caption.extend([
                (None, " "),
                ("header warning", "[PROCESSING EXCEPTION - hit 'e' to examine]")
                ])

        self.caption.set_text(caption)
        self.event_loop()

    def set_source_code_provider(self,
                source_code_provider: SourceCodeProvider,
                force_update: bool = False):
        if self.source_code_provider != source_code_provider or force_update:
            self.source[:] = source_code_provider.get_lines(self)
            self.source_code_provider = source_code_provider
            self.current_line = None

    def show_line(self, line, source_code_provider=None):
        """Updates the UI so that a certain line is currently in view."""

        changed_file = False
        if source_code_provider is not None:
            changed_file = self.source_code_provider != source_code_provider
            self.set_source_code_provider(source_code_provider)

        line -= 1
        if line >= 0 and line < len(self.source):
            self.source_list.focus_position = line
            if changed_file:
                self.source_list.set_focus_valign("middle")

    def set_current_line(self, line: int, source_code_provider: SourceCodeProvider):
        """Updates the UI to show the line currently being executed."""

        if self.current_line is not None:
            self.current_line.set_current(False)

        self.show_line(line, source_code_provider)

        line -= 1
        if line >= 0 and line < len(self.source):
            self.current_line = self.source[line]
            self.current_line.set_current(True)

    def update_var_view(self, locals=None, globals=None, focus_index=None):
        if locals is None:
            locals = self.debugger.curframe.f_locals
        if globals is None:
            globals = self.debugger.curframe.f_globals

        from pudb.var_view import make_var_view
        self.locals[:] = make_var_view(
                self.get_frame_var_info(read_only=True),
                locals, globals)
        if focus_index is not None:
            # Have to set the focus _after_ updating the locals list, as there
            # appears to be a brief moment while resetting the list when the
            # list is empty but urwid will attempt to set the focus anyway,
            # which causes problems.
            try:
                self.var_list._w.focus_position = focus_index
            except IndexError:
                # sigh oh well we tried
                pass


    def _format_fname(self, fname):
        from os.path import basename, dirname
        name = basename(fname)

        if name == "__init__.py":
            name = "..."+dirname(fname)[-10:]+"/"+name
        return name


    def update_stack(self):
        def make_frame_ui(i, frame_lineno):
            frame, lineno = frame_lineno

            code = frame.f_code

            class_name = None
            if code.co_argcount and code.co_varnames[0] == "self":
                try:
                    class_name = frame.f_locals["self"].__class__.__name__
                except Exception:
                    from pudb.lowlevel import ui_log
                    message = "Failed to determine class name"
                    ui_log.exception(message)
                    class_name = f"!! {message} !!"

            return StackFrame(i == self.debugger.curindex,
                    code.co_name, class_name,
                    self._format_fname(code.co_filename), lineno)

        frame_uis = [make_frame_ui(i, fl)
                for i, fl in enumerate(self.debugger.stack)]
        if CONFIG["current_stack_frame"] == "top":
            frame_uis = frame_uis[::-1]
        elif CONFIG["current_stack_frame"] == "bottom":
            pass
        else:
            raise ValueError("invalid value for 'current_stack_frame' pref")

        self.stack_walker[:] = frame_uis

    def update_cmdline_win(self):
        self.set_cmdline_state(not CONFIG["hide_cmdline_win"])

    # }}}


@dataclass(frozen=True)
class OnButtonEventLoopResultSetter:
    ui: DebuggerUI
    res: object

    def __call__(self, btn: urwid.Button):
        self.ui.quit_event_loop = self.res


@dataclass(frozen=True)
class ResultSettingEventHandler:
    ui: DebuggerUI
    res: object

    def __call__(self, w: urwid.Widget, size: UrwidSize, key: str):
        self.ui.quit_event_loop = self.res

# vim: foldmethod=marker:expandtab:softtabstop=4
