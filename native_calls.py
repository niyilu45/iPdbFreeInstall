"""Python half of an opt-in mixed ipdb/GDB session."""
import ctypes
import importlib.machinery
import os
from pathlib import Path
import pdb
import re
import signal
import sys
import threading

from native_debug import ControlFlag, ReadCommand, Receive, Tell
from native_child import CancelChild, StepChild
from native_symbols import LoadedImages, StepTarget
from replay_session import ReadJson


SOURCE = re.compile(r'^(.+\.(?:c|cc|cp|cpp|cxx|h|hh|hpp|hxx|inl|ipp|cu):[1-9]\d*)(?:,\s*(.+))?$', re.I)


def InstallNative(directory):
    from IPython.core.debugger import Pdb

    owner = os.getpid()
    lock = threading.RLock()
    # MinGW needs the interpreter's unwind information to step over API calls.
    # Other DLLs present before user code starts belong to the launcher.
    images = {name: address for name, address in LoadedImages().items()
              if not os.path.basename(name).lower().startswith('python')}
    pending = False
    has_breaks = False
    enabled = False
    active = None
    replay = (directory / 'replay-enabled').exists()
    control = directory / 'control'
    interrupt = ControlFlag(directory, create=True)
    if sys.platform == 'win32':
        kernel = ctypes.WinDLL('kernel32')
        stop = kernel.DebugBreak
        stop.restype = None
        attached = kernel.IsDebuggerPresent

    def Request(action, **data):
        nonlocal has_breaks, enabled, owner
        if os.getpid() != owner:
            return
        with lock:
            if sys.platform == 'win32' and not attached():
                raise RuntimeError('GDB is no longer attached')
            if sys.platform.startswith('linux'):
                with open('/proc/self/status', encoding='ascii', errors='replace') as status:
                    if not any(line.split()[1] != '0' for line in status if line.startswith('TracerPid:')):
                        raise RuntimeError('GDB is no longer attached')
            Tell(directory, 'request', dict(data, action=action))
            if sys.platform == 'win32':
                stop()
            else:
                signal.pthread_kill(threading.get_ident(), signal.SIGTRAP)
            if action.startswith('python-'):
                owner = os.getpid()
            if action == 'restore':
                error = Receive(directory, 'restore-result')
                if error:
                    raise ValueError(error)
            if action in ('break', 'manage', 'list', 'snapshot', 'cleanup', 'restore', 'python-create'):
                try:
                    records = ReadJson(directory / 'breaks')
                except FileNotFoundError:
                    records = []
                has_breaks = bool(records)
                enabled = any(item['enabled'] for item in records)
                return records

    def NewImages(loaded=None):
        current = LoadedImages(loaded)
        new = {name: address for name, address in current.items() if images.get(name) != address}
        images.update(new)
        return new

    def Control(debugger):
        interrupt[0] = 0
        if Receive(directory, 'control') == 'quit':
            debugger.do_quit('')
            return True
        if replay:
            from replay_checkpoints import LoadSource
            debugger._portable_replay_next_source = LoadSource(debugger.mainpyfile, mixed=True)
        try:
            debugger.do_run('')
        except pdb.Restart:
            # A restart from a traced call must bypass pdb.user_exception.
            sys.settrace(None)
            raise
        return False

    def CheckReturn():
        if interrupt[0] and active is not None and threading.current_thread() is threading.main_thread():
            if Control(active):
                import bdb
                raise bdb.BdbQuit

    def ExtensionReturn(frame, event, function):
        # A continue without Python breakpoints normally disables tracing.
        # Catch a native r/q as a PyCFunction returns, before the next line.
        if event in ('c_return', 'c_exception') and interrupt[0]:
            CheckReturn()

    def StopWatching():
        if sys.getprofile() is ExtensionReturn:
            sys.setprofile(None)

    original_load = ctypes.CDLL.__init__

    def Load(library, *args, **kwargs):
        original_load(library, *args, **kwargs)
        # CDLL creates a distinct function type for each library. Honor a
        # native r/q at the ABI boundary even when Python tracing is off.
        call = library._FuncPtr.__call__

        def Invoke(function, *values, **options):
            if (replay and active is not None and (pending or enabled)
                    and sys._getframe(1).f_code.co_filename == active.mainpyfile):
                # Keep the Python caller suspended throughout all native
                # restarts. Only the verified final scalar crosses back.
                from native_library import DebugLibrary
                trace = sys.gettrace()
                sys.settrace(None)
                try:
                    result = DebugLibrary(directory, library, function, values, options, pending)
                finally:
                    sys.settrace(trace)
                ConsumeTemporary()
                if control.is_file() and Control(active):
                    import bdb
                    raise bdb.BdbQuit
                return result
            result = call(function, *values, **options)
            CheckReturn()
            return result

        library._FuncPtr.__call__ = Invoke
        if sys.platform == 'win32':
            Loaded(library)

    ctypes.CDLL.__init__ = Load

    if sys.platform == 'win32':
        # GDB built without XML misses DLL events. Publish new image bases
        # while returning from the loader, before the first exported call.
        original_exec = importlib.machinery.ExtensionFileLoader.exec_module

        def Loaded(module):
            if has_breaks:
                with lock:
                    additions = NewImages(module)
                    if additions:
                        Request('images', images=additions)

        def Execute(loader, module):
            original_exec(loader, module)
            Loaded(module)

        importlib.machinery.ExtensionFileLoader.exec_module = Execute

    original_break = Pdb.do_break
    original_info = Pdb.do_info
    original_step = Pdb.do_step
    original_loop = Pdb._cmdloop

    def Break(self, argument, temporary=0):
        match = SOURCE.fullmatch(argument.strip())
        if not match:
            result = original_break(self, argument, temporary)
            if not argument.strip() and has_breaks:
                Request('list')
            return result
        location, condition = match.groups()
        if os.name == 'nt':
            location = location.replace('\\', '/')
        Request('break', images=NewImages(), location=location, condition=condition, temporary=bool(temporary))

    def Info(self, argument):
        if has_breaks and argument in ('b', 'break', 'breakpoints'):
            result = Break(self, '')
            if not has_breaks and not self.get_all_breaks():
                self.message('No breakpoints')
            return result
        return original_info(self, argument)

    def Manage(original, operation):
        def Change(self, argument):
            if not re.match(r'^[Nn]\d', argument.strip()):
                return original(self, argument)
            from gdb_commands import ParseIds
            try:
                ids = ParseIds(re.sub(r'[nN](?=\d)', '', argument))
                Request('manage', operation=operation, numbers=' '.join(map(str, ids)))
            except ValueError as error:
                self.error(str(error))
        return Change

    def Step(self, argument):
        nonlocal pending
        if argument.strip() not in ('', '1'):
            return original_step(self, argument)
        target = StepTarget(self.curframe)
        if target:
            if not replay:
                Request('step', target=target, images=NewImages())
            pending = True
            return self.do_next('')
        if StepChild(self, self.curframe, directory):
            if has_breaks:
                Request('snapshot')
            return self.do_next('')
        return original_step(self, argument)

    def ConsumeTemporary():
        if (directory / 'consumed').is_file():
            ids = Receive(directory, 'consumed')
            if ids:
                Request('manage', operation='delete', numbers=' '.join(map(str, ids)))

    def CommandLoop(self):
        nonlocal pending, active
        StopWatching()
        active = self
        CancelChild()
        ConsumeTemporary()
        if pending:
            pending = False
            Request('cleanup')
        if control.is_file() and Control(self):
            return True
        result = original_loop(self)
        if (not replay and enabled and not pending and not getattr(self, '_portable_timing_enabled', False)
                and sys.getprofile() is None and threading.current_thread() is threading.main_thread()):
            sys.setprofile(ExtensionReturn)
        return result

    original_run = Pdb.run

    def Run(self, *args, **kwargs):
        nonlocal active
        try:
            return original_run(self, *args, **kwargs)
        finally:
            StopWatching()
            CancelChild()
            active = None

    if replay:
        original_restart = Pdb.do_restart
        shared = Path(os.environ['IPDB_REPLAY_SESSION'])

        def Restart(self, argument):
            if argument.strip():
                # Native breakpoints belong to the live session, independently
                # of the Python checkpoint selected for this handoff.
                Tell(shared, 'native-breaks', Request('snapshot'))
            return original_restart(self, argument)

        def RestoreNative(self):
            records = ReadJson(shared / 'native-breaks')
            if records:
                Request('restore', records=records, images=NewImages())

        Pdb.do_restart = Restart
        Pdb._portable_restore_native = RestoreNative
    elif sys.platform.startswith('linux'):
        from native_snapshots import InstallSnapshots
        InstallSnapshots(directory, Request, Pdb)

    Pdb.do_break = Pdb.do_b = Break
    Pdb.do_info = Info
    Pdb.do_step = Pdb.do_s = Step
    Pdb.do_clear = Pdb.do_d = Manage(Pdb.do_clear, 'delete')
    Pdb.do_enable = Manage(Pdb.do_enable, 'enable')
    Pdb.do_disable = Manage(Pdb.do_disable, 'disable')
    Pdb.run = Run
    Pdb._cmdloop = CommandLoop
    if not sys.stdin.isatty():
        import cmd
        cmd.input = ReadCommand
