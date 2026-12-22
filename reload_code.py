"""Reload project Python imports on an explicit debugger restart."""
import importlib
import importlib.abc
import importlib.machinery
from contextlib import contextmanager, ExitStack
import gc
import linecache
import os
from pathlib import Path
import sys
import ast
import bdb
import tokenize
import pdb
import atexit
import signal
import threading
import types
from functools import partial
import weakref
from traceback import format_exception_only, print_exc


class ExitCallbacks:
    """Keep each debuggee run's exit callbacks separate from the launcher."""
    def __init__(self):
        self.entries = []
        self.register = atexit.register
        self.unregister = atexit.unregister

    def Register(self, function, *args, **kwargs):
        self.entries.append((function, args, kwargs))
        return function

    def Unregister(self, function):
        self.entries[:] = [entry for entry in self.entries if entry[0] != function]
        self.unregister(function)

    def Start(self):
        atexit.register = self.Register
        atexit.unregister = self.Unregister

    def Finish(self, execute):
        try:
            if execute:
                while self.entries:
                    function, args, kwargs = self.entries.pop()
                    try:
                        function(*args, **kwargs)
                    except BaseException:
                        import traceback
                        traceback.print_exc()
        finally:
            self.entries.clear()
            atexit.register = self.register
            atexit.unregister = self.unregister


class SerialPorts:
    """Release Windows pySerial handles opened during this debuggee run."""
    def __init__(self):
        self.preexisting = {id(port): weakref.ref(port) for port in self.OpenPorts()}

    @staticmethod
    def OpenPorts():
        if sys.platform != 'win32':
            return ()
        backend = sys.modules.get('serial.serialwin32')
        serial = getattr(backend, 'Serial', None)
        if not isinstance(serial, type):
            return ()
        # Discover live instances even if the debuggee kept them in a
        # traceback, imported module, or cycle. Do not import pySerial ourselves.
        return [port for port in gc.get_objects()
                if serial in type(port).__mro__ and getattr(port, 'is_open', False)]

    def Close(self, debugger):
        for port in self.OpenPorts():
            previous = self.preexisting.get(id(port))
            if previous is not None and previous() is port:
                continue
            try:
                port.close()
            except Exception as error:
                debugger.error('Could not close serial port {!r}: {}'.format(port.port, error))


def ReadSource(filename):
    with tokenize.open(filename) as stream:
        return stream.read().splitlines(True)


def SetScriptPath(filename):
    """Set the search path slot using the interpreter's script path rules."""
    resolve = os.path.abspath if os.name == 'nt' else os.path.realpath
    filename = resolve(filename)
    directory = os.path.dirname(filename)
    if sys.path[:1] != [directory]:
        # IPython may already have prepended a virtual environment or the
        # launcher. Keep those paths available after promoting the script.
        sys.path[:] = [directory] + [entry for entry in sys.path if entry != directory]
    return filename


def DisplayPath(filename):
    """Recover filesystem casing for Windows paths in debugger output."""
    if sys.platform != 'win32' or filename.startswith('<'):
        return filename
    try:
        resolved = Path(filename).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return filename
    if not os.path.isabs(filename):
        try:
            return os.path.relpath(resolved, Path.cwd().resolve())
        except (OSError, RuntimeError, ValueError):
            pass
    return str(resolved)


def SyntaxLocation(error):
    filename = error.filename
    if isinstance(filename, str) and Path(filename).is_file():
        return filename, max(1, error.lineno or 1)


def StatementIndex(lines, indexes):
    key = tuple(lines)
    if key not in indexes:
        try:
            tree = ast.parse(''.join(lines))
        except (SyntaxError, ValueError, RecursionError):
            indexes[key] = None
            return None
        scopes = {}

        pending = [(tree, ())]
        while pending:
            node, scope = pending.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                scope = scope + (node.name,)
            if hasattr(node, 'lineno'):
                scopes[node.lineno] = scope
            pending.extend((child, scope) for child in reversed(list(ast.iter_child_nodes(node))))
        positions = {}
        for number, text in enumerate(lines, 1):
            positions.setdefault((scopes.get(number), text.strip()), []).append(number)
        indexes[key] = (scopes, positions)
    return indexes[key]


def Relocate(old, new, line, indexes=None):
    """Only retain a location when the original statement can be identified."""
    if not 1 <= line <= len(old):
        return None
    if old == new:
        return line
    if indexes is None:
        indexes = {}
    before = StatementIndex(old, indexes)
    after = StatementIndex(new, indexes)
    if before is None or after is None:
        return None
    old_scopes, old_positions = before
    _, new_positions = after
    target = (old_scopes.get(line), old[line - 1].strip())
    candidates = new_positions.get(target, ())
    originals = old_positions[target]
    if len(candidates) == 1 and len(originals) > 1:
        return None
    if len(candidates) == 1:
        return candidates[0]
    # Repeated statements require matching neighboring source as evidence.
    matches = []
    for candidate in candidates:
        score = sum(1 for offset in (-2, -1, 1, 2)
                    if 0 <= line - 1 + offset < len(old)
                    and 0 <= candidate - 1 + offset < len(new)
                    and old[line - 1 + offset].strip()
                    and old[line - 1 + offset].strip() == new[candidate - 1 + offset].strip())
        matches.append((score, candidate))
    matches.sort(reverse=True)
    if matches and matches[0][0] >= 2 and (len(matches) == 1 or matches[0][0] > matches[1][0]):
        return matches[0][1]
    return None


def RefreshBreakpoints(debugger):
    # Keep snapshots local to one refresh. Breakpoints in the same file may
    # have been created against different revisions of its source.
    sources, indexes = {}, {}
    for breakpoint in bdb.Breakpoint.bpbynumber[1:]:
        if breakpoint is None or not hasattr(breakpoint, '_portable_source'):
            continue
        if breakpoint.file not in sources:
            try:
                sources[breakpoint.file] = ReadSource(breakpoint.file)
            except (OSError, SyntaxError, UnicodeError):
                sources[breakpoint.file] = None
        new = sources[breakpoint.file]
        line = None if new is None else Relocate(breakpoint._portable_source, new, breakpoint.line, indexes)
        if line is None:
            breakpoint.disable()
            debugger.message('Breakpoint {} disabled: original source cannot be uniquely located in {}. Set it again after reviewing the edit.'.format(breakpoint.number, DisplayPath(breakpoint.file)))
            continue
        if line != breakpoint.line:
            previous = breakpoint.line
            key = (breakpoint.file, previous)
            bdb.Breakpoint.bplist[key].remove(breakpoint)
            if not bdb.Breakpoint.bplist[key]:
                del bdb.Breakpoint.bplist[key]
            breakpoint.line = line
            breakpoint.func_first_executable_lineno = None
            bdb.Breakpoint.bplist.setdefault((breakpoint.file, line), []).append(breakpoint)
            debugger.message('Breakpoint {} moved: {}:{} -> {}'.format(breakpoint.number, DisplayPath(breakpoint.file), previous, line))
        breakpoint._portable_source = new
    debugger.breaks = {}
    for filename, line in bdb.Breakpoint.bplist:
        debugger.breaks.setdefault(filename, []).append(line)


def Within(filename, root):
    try:
        Path(filename).resolve().relative_to(root)
        return True
    except (OSError, RuntimeError, ValueError, TypeError):
        return False


def RemoveRunCallbacks(debugger, previous):
    # gc.collect() runs before the new script starts. A hook left by the old
    # script could wait for workers that no longer exist, or run again on
    # every restart. Leave pre-existing and external library hooks alone.
    def Owned(callback):
        if any(callback is item for item in previous):
            return False
        while isinstance(callback, partial):
            callback = callback.func
        if isinstance(callback, types.MethodType):
            callback = callback.__func__
        elif not isinstance(callback, types.FunctionType):
            callback = getattr(type(callback), '__call__', None)
        if not isinstance(callback, types.FunctionType):
            return False
        if callback.__globals__ is getattr(sys.modules.get('__main__'), '__dict__', None):
            return True
        return (callback.__module__ not in debugger._portable_initial_modules
                and Within(callback.__code__.co_filename, debugger._portable_project_root))

    gc.callbacks[:] = [item for item in gc.callbacks if not Owned(item)]


class FreshSource(importlib.machinery.SourceFileLoader):
    def get_code(self, fullname):
        # Avoid timestamp/size collisions when a file is saved twice in a second.
        return self.source_to_code(self.get_data(self.path), self.path)


class ProjectFinder(importlib.abc.MetaPathFinder):
    def __init__(self, root, protected):
        self.root, self.protected = root, protected

    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.protected:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec and isinstance(spec.loader, importlib.machinery.SourceFileLoader) and Within(spec.origin, self.root):
            spec.loader = FreshSource(fullname, spec.origin)
            return spec
        return None


def DropProjectModules(debugger):
    root = debugger._portable_project_root
    protected = debugger._portable_initial_modules
    removed = []
    for name, module in list(sys.modules.items()):
        if name in protected or module is None:
            continue
        filename = getattr(module, '__dict__', {}).get('__file__')
        if filename and Within(filename, root) and str(filename).endswith(('.py', '.pyc')):
            removed.append((name, module))
    for name, module in sorted(removed, key=lambda entry: entry[0].count('.'), reverse=True):
        if sys.modules.get(name) is not module:
            continue
        sys.modules.pop(name, None)
        parent, separator, child = name.rpartition('.')
        parent_module = sys.modules.get(parent)
        if separator and getattr(parent_module, '__dict__', {}).get(child) is module:
            delattr(parent_module, child)


def RefreshSourceFinders():
    # A global invalidate_caches() re-reads packages.zip once per imported
    # subpackage. Only directory lookups and cached misses affect .py edits.
    for path, finder in list(sys.path_importer_cache.items()):
        if finder is None or (isinstance(path, str) and not os.path.isabs(path)):
            sys.path_importer_cache.pop(path, None)
        elif isinstance(finder, importlib.machinery.FileFinder):
            finder.invalidate_caches()


def ReportSlowReload(thread, stream):
    # Avoid reading source or acquiring import locks on a stalled restart.
    frame = sys._current_frames().get(thread)
    locations = []
    while frame is not None and len(locations) < 4:
        code = frame.f_code
        locations.append('{}:{} in {}'.format(os.path.basename(code.co_filename),
                                              frame.f_lineno, code.co_name))
        frame = frame.f_back
    if locations:
        try:
            print('[ipdb] Slow reload at ' + ' <- '.join(locations), file=stream, flush=True)
        except (OSError, ValueError):
            pass


def StopReloadNotice(debugger):
    timer = getattr(debugger, '_portable_reload_notice', None)
    if timer is not None:
        debugger._portable_reload_notice = None
        timer.cancel()
        # Checkpoint snapshots require a single-threaded process at the prompt.
        timer.join(timeout=0.25)


def Refresh(debugger):
    pyplot = sys.modules.get('matplotlib.pyplot')
    if pyplot is not None and getattr(pyplot.show, '_portable_nonblocking', False) is True:
        # Old GUI timers must not call into the reset __main__ namespace.
        pyplot.close('all')
    DropProjectModules(debugger)
    previous = getattr(debugger, '_portable_project_finder', None)
    if previous in sys.meta_path:
        sys.meta_path.remove(previous)
    finder = ProjectFinder(debugger._portable_project_root, debugger._portable_initial_modules)
    debugger._portable_project_finder = finder
    sys.meta_path.insert(0, finder)
    RefreshSourceFinders()
    RefreshBreakpoints(debugger)
    linecache.clearcache()
    from checkpoints import Manager
    Manager.Reset()


def ReleaseRunReferences(debugger):
    """Detach debugger references after a run, with no live prompt to preserve."""
    debugger.forget()
    debugger.curframe_locals = None
    debugger.botframe = debugger.stopframe = debugger.returnframe = None
    completer = getattr(getattr(debugger, '_ptcomp', None), 'ipy_completer', None)
    if completer is not None:
        completer.namespace = {}
        completer.global_namespace = {}
    for name in ('_cachable_skip', '_cached_one_parent_frame_debuggerskip'):
        clear = getattr(getattr(debugger, name, None), 'cache_clear', None)
        if clear is not None:
            clear()
    # The native runner resets __main__ before calling run() again.
    debugger._portable_collect_before_run = True


def CancelRepeats(debugger):
    debugger._portable_resume = None
    debugger.lastcmd = ''
    debugger.cmdqueue[:] = [command for command in debugger.cmdqueue if command.strip()]


@contextmanager
def DebuggerInterrupts(debugger):
    previous = None
    nosigint = debugger.nosigint

    def Pause(_signum, frame):
        CancelRepeats(debugger)
        if debugger.allow_kbdint or getattr(debugger, 'quitting', True) or debugger.botframe is None:
            raise KeyboardInterrupt
        frames = []
        current = frame
        while current is not None and current is not debugger.botframe:
            frames.append(current)
            current = current.f_back
        if current is None or not frames:
            raise KeyboardInterrupt
        # Continue can remove tracing. Bring it back on the live stack.
        debugger.set_step()
        for current in frames:
            current.f_trace = debugger.trace_dispatch
        sys.settrace(debugger.trace_dispatch)

    if not nosigint and threading.current_thread() is threading.main_thread():
        previous = signal.getsignal(signal.SIGINT)
        if previous is not None:
            signal.signal(signal.SIGINT, Pause)
            debugger.nosigint = True
    try:
        yield
    finally:
        if previous is not None and signal.getsignal(signal.SIGINT) is Pause:
            signal.signal(signal.SIGINT, previous)
        debugger.nosigint = nosigint


def RunDebugger():
    """Use the native ipdb launcher, with module mode on older Python."""
    from ipdb import __main__ as ipdb_main
    if hasattr(pdb.Pdb, '_run') or hasattr(pdb.Pdb, '_runmodule'):
        return ipdb_main.main()

    import getopt
    try:
        options, arguments = getopt.getopt(sys.argv[1:], 'mhc:', ['help', 'command='])
    except getopt.GetoptError:
        return ipdb_main.main()
    if any(option in ('-h', '--help') for option, _ in options):
        print(ipdb_main._usage.replace('Option -m is available only in Python 3.7 and later.\n\n', ''))
        return
    if not any(option == '-m' for option, _ in options):
        return ipdb_main.main()
    if not arguments:
        sys.exit('Usage: ipdb [-c command] -m module [arguments]')
    module = arguments[0]
    commands = [value for option, value in options if option in ('-c', '--command')]
    sys.argv = arguments
    sys.path.insert(0, os.getcwd())
    debugger = ipdb_main._init_pdb(commands=commands)
    while True:
        try:
            debugger._runmodule(module)
        except pdb.Restart:
            print('Restarting', module, 'with arguments:')
            print('\t' + ' '.join(sys.argv[1:]))
        except SystemExit as error:
            print('The program exited via sys.exit(). Exit status:', error.code)
        else:
            if debugger._user_requested_quit:
                return
            print('The program finished and will be restarted')


def Install():
    from IPython.core.debugger import Pdb
    if getattr(Pdb, '_portable_reload', False):
        return
    Pdb._portable_reload = True
    original_run = Pdb.do_run
    original_run_code = Pdb.run
    original_set_break = Pdb.set_break
    original_interaction = Pdb.interaction
    original_cmdloop = Pdb._cmdloop
    original_exception = Pdb.user_exception
    original_sigint = Pdb.sigint_handler

    def Sigint(self, signum, frame):
        CancelRepeats(self)
        return original_sigint(self, signum, frame)

    def UserException(self, frame, exc_info):
        self._portable_resume = None
        return original_exception(self, frame, exc_info)

    def Interaction(self, *args, **kwargs):
        timing = getattr(self, '_portable_timing', None)
        owns_pause = timing is not None and timing.paused_at is None
        if owns_pause:
            timing.Pause()
        try:
            return original_interaction(self, *args, **kwargs)
        except pdb.Restart:
            # ipdb's post-mortem interaction is inside its exception handler,
            # outside the Restart handler used for normal traced execution.
            if getattr(self, '_portable_execution_active', False) or not hasattr(self, '_portable_project_root'):
                raise
            self.message('Reload requested; leaving post-mortem debugging.')
        finally:
            if owns_pause:
                timing.Resume()

    def RunCode(self, *args, **kwargs):
        if getattr(self, '_portable_collect_before_run', False):
            self._portable_collect_before_run = False
            gc.collect()
        return original_run_code(self, *args, **kwargs)

    def InteractiveCommands(self):
        prompt = self.cmdloop
        previous = vars(self).get('cmdloop')

        def Read(*args, **kwargs):
            try:
                return prompt(*args, **kwargs)
            except KeyboardInterrupt:
                CancelRepeats(self)
                raise

        # input() uses process streams even when pdb.message() uses the
        # debugger's own stdout. Never read commands from a script's file.
        streams = sys.stdin, sys.stdout, sys.stderr
        sys.stdin, sys.stdout, sys.stderr = getattr(self, '_portable_streams', streams)
        self.cmdloop = Read
        try:
            return original_cmdloop(self)
        finally:
            sys.stdin, sys.stdout, sys.stderr = streams
            if previous is None:
                del self.cmdloop
            else:
                self.cmdloop = previous

    def CommandLoop(self):
        StopReloadNotice(self)
        # Counted resume advances through actual debugger stops without faking keystrokes.
        allow_kbdint = self.allow_kbdint
        self.allow_kbdint = True
        try:
            repeat = getattr(self, '_portable_resume', None)
            if repeat is not None:
                command, remaining = repeat
                self._portable_resume = (command, remaining - 1) if remaining > 1 else None
                command(self, '')
                return
        except KeyboardInterrupt:
            CancelRepeats(self)
            self.message('--KeyboardInterrupt--')
        finally:
            self.allow_kbdint = allow_kbdint
        timing = getattr(self, '_portable_timing', None)
        if timing is None:
            return InteractiveCommands(self)
        from function_timing import UpdateTimingReport
        # Breakpoints with command lists can enter the prompt without interaction().
        owns_pause = timing.paused_at is None
        if owns_pause:
            timing.Pause()
        try:
            UpdateTimingReport(self, timing, allow_empty=timing.seen_prompt, announce=True)
            timing.seen_prompt = True
            return InteractiveCommands(self)
        finally:
            if owns_pause:
                timing.Resume()

    def SetBreak(self, filename, *args, **kwargs):
        before = bdb.Breakpoint.next
        result = original_set_break(self, filename, *args, **kwargs)
        for breakpoint in bdb.Breakpoint.bpbynumber[before:]:
            if breakpoint is not None:
                try:
                    cached = linecache.getlines(breakpoint.file)
                    breakpoint._portable_source = list(cached) if cached else ReadSource(breakpoint.file)
                except (OSError, UnicodeError):
                    pass
        return result

    def Restart(self, argument, timing):
        # Keep the live prompt available if a saved edit is temporarily invalid.
        filename = getattr(self, 'mainpyfile', None)
        if filename:
            try:
                compile(''.join(ReadSource(filename)), filename, 'exec')
            except (OSError, SyntaxError, UnicodeError) as error:
                self.error('Cannot reload saved source: {}'.format(error))
                sync = getattr(self, '_portable_vim_sync', None)
                location = SyntaxLocation(error) if isinstance(error, SyntaxError) else None
                if sync is not None and location is not None:
                    if hasattr(self, '_portable_syntax_location'):
                        self._portable_syntax_location = location
                    sync(*location)
                return
        try:
            return original_run(self, argument)
        except pdb.Restart:
            self._portable_reload_pending = True
            self._portable_timing_enabled = timing
            raise

    def Run(self, argument):
        """run [args...]: restart from saved source with function timing off."""
        return Restart(self, argument, False)

    def RunTimed(self, argument):
        """rtime [args...]: restart with function timing on. Alias: rt."""
        return Restart(self, argument, True)

    def ModuleFilename(name):
        spec = importlib.util.find_spec(name)
        return spec.origin if spec else None

    def LegacyRunModule(self, module):
        from runpy import _get_module_details
        _, spec, code = _get_module_details(module)
        self.mainpyfile = self.canonic(code.co_filename)
        self._wait_for_mainpyfile = True
        self._user_requested_quit = False
        sys.argv[0] = spec.origin
        import __main__
        namespace = vars(__main__)
        namespace.clear()
        namespace.update(__name__='__main__', __file__=spec.origin,
                         __package__=spec.parent, __spec__=spec, __loader__=spec.loader,
                         __cached__=spec.cached, __builtins__=__builtins__)
        self.run(code)

    def Wrap(original, source_filename, script_type=None):
        def Execute(self, target):
            serial_ports = SerialPorts()
            self._portable_streams = sys.stdin, sys.stdout, sys.stderr
            previous_callbacks = tuple(gc.callbacks)
            try:
                try:
                    return ExecuteRun(self, target, serial_ports)
                finally:
                    StopReloadNotice(self)
                    sys.stdin, sys.stdout, sys.stderr = self._portable_streams
                    RemoveRunCallbacks(self, previous_callbacks)
            except (pdb.Restart, SystemExit):
                raise
            except BaseException as error:
                # Handle the failure inside this run. The vendor restart loop
                # otherwise holds the traceback and its locals across reruns.
                print_exc()
                self.message('Uncaught exception. Entering post mortem debugging')
                self.message("Running 'cont' or 'step' will restart the program")
                self._user_requested_quit = False
                try:
                    self.interaction(None, error.__traceback__)
                finally:
                    serial_ports.Close(self)
                    ReleaseRunReferences(self)
                    if not (getattr(self, '_portable_reload_pending', False) or self._user_requested_quit):
                        DropProjectModules(self)

        def ExecuteRun(self, target, serial_ports):
            first_run = not hasattr(self, '_portable_initial_modules')
            if first_run:
                self._portable_initial_modules = set(sys.modules)
                self._portable_launch_directory = Path.cwd()
                self._portable_project_root = self._portable_launch_directory
                self._portable_initial_path = list(sys.path)
            else:
                # A script can append to sys.path on every invocation. Start
                # each run with the launcher's path, retaining list identity.
                sys.path[:] = self._portable_initial_path
            if script_type is not None and isinstance(target, script_type):
                # ipdb supplies the original argument on every run. Resolve it
                # from the launch directory even if the script changed cwd.
                filename = self._portable_launch_directory / getattr(target, 'orig', target)
                script = SetScriptPath(filename)
                if target != script:
                    target = script_type(script)
            if getattr(self, '_portable_reload_pending', False):
                timer = threading.Timer(2.0, ReportSlowReload, (threading.get_ident(), self.stdout))
                timer.name = 'ipdb-reload-notice'
                timer.daemon = True
                try:
                    timer.start()
                except RuntimeError:
                    pass
                else:
                    self._portable_reload_notice = timer
                # Modern pdb module targets cache their code on first access.
                # Refresh before resolving the new target in the native runner.
                Refresh(self)
                self._portable_reload_pending = False
                self.message('Reloading saved project source from {}'.format(self._portable_project_root))
            self._portable_execution_active = True
            callbacks = ExitCallbacks()
            callbacks.Start()
            completed = False
            abandoned = False
            self._portable_resume = None
            interrupts = ExitStack()
            timing = None

            try:
                if first_run:
                    filename = source_filename(target)
                    if filename:
                        self._portable_project_root = Path(filename).resolve().parent
                interrupts.enter_context(DebuggerInterrupts(self))
                if getattr(self, '_portable_timing_enabled', False):
                    from function_timing import FunctionTiming
                    candidate = FunctionTiming(self._portable_project_root)
                    try:
                        if candidate.Start():
                            timing = self._portable_timing = candidate
                    finally:
                        if timing is None:
                            candidate.profiler = None
                    if timing is None:
                        self.error('Function timing skipped because another profiler is active.')
                result = original(self, target)
                completed = True
                return result
            except SyntaxError as error:
                self._portable_resume = None
                location = SyntaxLocation(error)
                if location is None:
                    raise
                abandoned = True
                if not getattr(self, 'mainpyfile', None):
                    self.mainpyfile = self.canonic(location[0])
                    self._portable_project_root = Path(location[0]).resolve().parent
                if not hasattr(self, 'botframe'):
                    self.reset()
                self._user_requested_quit = False
                self._portable_syntax_location = location
                try:
                    serial_ports.Close(self)
                    self.message(''.join(format_exception_only(type(error), error)).rstrip())
                    self.message('Fix the source and use r to retry, or q to quit.')
                    return self.interaction(None, error.__traceback__)
                finally:
                    del self._portable_syntax_location
            except SystemExit as error:
                self._portable_resume = None
                # Keep the traceback frames alive while inspecting program exit.
                traceback = error.__traceback__
                callbacks.Finish(True)
                callbacks = None
                serial_ports.Close(self)
                self.message('Program requested exit: {!r}. Inspect the saved stack, r to rerun, or q to quit.'.format(error.code))
                self.interaction(None, traceback)
                completed = True
                if getattr(self, '_user_requested_quit', False):
                    return
                raise
            except KeyboardInterrupt as error:
                abandoned = True
                CancelRepeats(self)
                traceback = error.__traceback__
                serial_ports.Close(self)
                self.message('Program interrupted. Inspect the saved stack; use r to restart or q to quit.')
                return self.interaction(None, traceback)
            finally:
                interrupts.close()
                try:
                    if callbacks is not None:
                        callbacks.Finish(completed)
                finally:
                    self._portable_execution_active = False
                    restarting = getattr(self, '_portable_reload_pending', False)
                    quitting = getattr(self, '_user_requested_quit', False)
                    try:
                        if timing is not None:
                            timing.Stop()
                            self._portable_timing = None
                            if not (restarting or quitting):
                                from function_timing import ShowTiming, UpdateTimingReport
                                rows = UpdateTimingReport(self, timing, allow_empty=timing.report is not None)
                                if rows:
                                    self._portable_last_timing = (rows, timing.report)
                                    ShowTiming(self, rows=rows)
                    finally:
                        if timing is not None:
                            # Older cProfile builds do not expose the bound clock to GC.
                            timing.profiler = None
                        serial_ports.Close(self)
                        ReleaseRunReferences(self)
                        if (completed or abandoned) and not (restarting or quitting):
                            DropProjectModules(self)
        return Execute

    Pdb.do_run = Run
    Pdb.run = RunCode
    Pdb.do_rtime = Pdb.do_rt = RunTimed
    Pdb.set_break = SetBreak
    Pdb.interaction = Interaction
    Pdb.user_exception = UserException
    Pdb.sigint_handler = Sigint
    Pdb._cmdloop = CommandLoop
    Pdb.do_restart = Run
    if hasattr(Pdb, '_run'):
        Pdb._run = Wrap(Pdb._run, lambda target: target.filename, pdb._ScriptTarget)
    else:
        Pdb._runscript = Wrap(Pdb._runscript, lambda filename: filename, str)
        Pdb._runmodule = Wrap(getattr(Pdb, '_runmodule', LegacyRunModule), ModuleFilename)
