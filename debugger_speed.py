"""Keep stepping and continuing focused on visible debugger stops."""
import opcode


_FOR_OPS = {opcode.opmap['FOR_ITER'], opcode.opmap['GET_ANEXT']}


def IsForIteration(frame):
    # A backward jump to the iterator generates a line event even if the
    # entire body is on the same line. Inspect the running code, not a
    # possibly edited file. Python 3.6 through 3.12 use two-byte instructions.
    code = frame.f_code.co_code
    offset = frame.f_lasti
    while code[offset] == opcode.EXTENDED_ARG:
        offset += 2
    return code[offset] in _FOR_OPS


def Install():
    from IPython.core.debugger import Pdb
    if getattr(Pdb, '_portable_speed', False):
        return
    Pdb._portable_speed = True
    original = Pdb.stop_here
    original_continue = Pdb.set_continue
    original_next = Pdb.set_next
    original_line = Pdb.dispatch_line

    def Next(self, frame):
        original_next(self, frame)
        self._portable_next_line = frame.f_lineno
        # An ordinary breakpoint on the starting line must not trap n on
        # every iteration. Keep explicit conditions and hit controls active.
        self._portable_check_iteration = bool(self.breaks) and any(
            entry.enabled and (entry.cond or entry.temporary or entry.ignore)
            for entry in self.get_breaks(frame.f_code.co_filename, frame.f_lineno))

    def IterationBreak(self, frame):
        if not self._portable_check_iteration:
            return False
        # bdb checks breakpoints in insertion order. An unconditional entry
        # must not hide a later condition on the same line. Scope the mask
        # to this one check so calls and later continues see all breakpoints.
        plain = [entry for entry in self.get_breaks(frame.f_code.co_filename, frame.f_lineno)
                 if entry.enabled and not (entry.cond or entry.temporary or entry.ignore)]
        try:
            for entry in plain:
                entry.disable()
            return self.break_here(frame)
        finally:
            for entry in plain:
                entry.enable()

    def DispatchLine(self, frame):
        # Only filter line events. Exceptions, returns, Ctrl+C and stops in
        # callees keep the debugger's regular dispatch paths.
        if (self.stopframe is frame and self.stoplineno == 0 and self.returnframe is None
                and frame.f_lineno == getattr(self, '_portable_next_line', None)
                and IsForIteration(frame)):
            if not IterationBreak(self, frame):
                return self.trace_dispatch
        return original_line(self, frame)

    def Continue(self):
        import bdb
        enabled = any(entry.enabled
                      for filename, lines in self.breaks.items()
                      for line in lines
                      for entry in bdb.Breakpoint.bplist.get((filename, line), ()))
        if enabled or not self.breaks:
            return original_continue(self)
        # Native bdb only removes tracing when its breakpoint map is empty.
        # Keep disabled entries available for the next interactive stop.
        saved = self.breaks
        self.breaks = {}
        try:
            return original_continue(self)
        finally:
            self.breaks = saved

    def StopHere(self, frame):
        # Bdb cannot stop by stepping in continue mode. Breakpoint evaluation
        # still happens in dispatch_line/break_here, including conditions,
        # ignore counts and temporary breakpoints. Keep all stepping paths.
        if self.stopframe is self.botframe and self.stopframe is not None and self.stoplineno == -1:
            return False
        return original(self, frame)

    Pdb.stop_here = StopHere
    Pdb.set_continue = Continue
    Pdb.set_next = Next
    Pdb.dispatch_line = DispatchLine
