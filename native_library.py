"""Isolate one opted-in scalar ctypes call while Python waits for its result."""
import ctypes
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import threading

from native_debug import GdbError, Tell
from native_mi import Quote
from native_symbols import ImagePath, LoadedImages
from replay_session import ReadJson


_SCALARS = {getattr(ctypes, 'c_' + name): 'c_' + name for name in (
    'byte', 'ubyte', 'short', 'ushort', 'int', 'uint', 'long', 'ulong',
    'longlong', 'ulonglong', 'float', 'double', 'bool', 'size_t', 'ssize_t')}


def Describe(library, function, values, options):
    """Copy declared numeric types and values, never addresses or callbacks."""
    if type(library) is not ctypes.CDLL or options or function.errcheck is not None:
        raise ValueError('Library replay requires a simple ctypes.CDLL export.')
    types = function.argtypes
    if types is None:
        types = [ctypes.c_int] * len(values)
    if len(types) != len(values) or any(kind not in _SCALARS for kind in types):
        raise ValueError('Library replay requires fixed scalar argument types.')
    if function.restype is not None and function.restype not in _SCALARS:
        raise ValueError('Library replay requires a scalar or void result.')
    if any(type(value) not in (bool, int, float) for value in values):
        raise ValueError('Library replay does not copy pointers, buffers or callbacks.')
    path = ImagePath(library)
    if not path or not os.path.isfile(path):
        raise ValueError('Library replay needs a local file path.')
    return dict(path=os.path.abspath(path), name=function.__name__, values=list(values),
                types=[_SCALARS[kind] for kind in types], result=_SCALARS.get(function.restype))


def Worker(root):
    spec = ReadJson(root / 'call')
    lib = ctypes.CDLL(spec['path'])
    function = lib[spec['name']]
    function.argtypes = [getattr(ctypes, name) for name in spec['types']]
    function.restype = getattr(ctypes, spec['result']) if spec['result'] else None
    address = ctypes.c_void_p.from_buffer_copy(function).value
    Tell(root, 'loaded', dict(images=LoadedImages(lib), address=address))
    if sys.platform == 'win32':
        ctypes.WinDLL('kernel32').DebugBreak()
    else:
        signal.pthread_kill(threading.get_ident(), signal.SIGTRAP)
    value = function(*spec['values'])
    Tell(root, 'result', value)


def LoadCall(session, spec, root):
    """Prepare the isolated worker before its first call to the user library."""
    Tell(root, 'call', spec)
    session.Call('-file-exec-and-symbols ' + Quote(Path(sys.executable).as_posix()))
    args = ['-S', '-B', '-u', Path(__file__).resolve().as_posix(), root.as_posix()]
    arguments = (subprocess.list2cmdline(args) if sys.platform == 'win32'
                 else ' '.join(shlex.quote(arg) for arg in args))
    session.Console('set args ' + arguments)
    session.Call('-exec-run')
    event = session.mi.Wait(12)
    if event.get('signal-name') != 'SIGTRAP' or not (root / 'loaded').is_file():
        raise GdbError('The isolated library worker did not reach the call entry.')
    loaded = ReadJson(root / 'loaded')
    session.SymbolFiles(loaded['images'])
    return loaded['address']


if __name__ == '__main__':
    Worker(Path(sys.argv[1]))
    sys.exit(0)


from native_replay import NewGdb, ReplaySession


class LibrarySession(ReplaySession):
    def Prepare(self, spec, step, records):
        self.spec, self.step, self.records = spec, step, records
        self.temp = tempfile.TemporaryDirectory(dir=str(self.directory), prefix='call-')
        address = LoadCall(self, spec, Path(self.temp.name))
        self.RestoreBreakpoints(records)
        self.temporary = {entry['number'] for entry in records if entry['temporary']}
        if step:
            bp = self.Break(spec['name'], temporary=True)
            if bp.get('pending'):
                self.Call('-break-delete ' + bp['number'])
                bp = self.Break('*' + hex(address), temporary=True)
            self.step_id = bp['number']
        self.StartReplay(spec['path'], force=True)

    def Clone(self):
        candidate = NewGdb(LibrarySession, self.directory)
        try:
            candidate.Prepare(self.spec, self.step, self.records)
            return candidate
        except BaseException:
            candidate.Close()
            raise

    def Adopt(self, candidate):
        self.temp, candidate.temp = candidate.temp, self.temp

    def Close(self):
        try:
            super().Close()
        finally:
            if hasattr(self, 'temp'):
                self.temp.cleanup()

    def SaveBreakpoints(self, show=False):
        # Only the main debugger owns the Python session's breakpoint table.
        pass

    def ResumeForControl(self):
        # r and q discard this isolated worker without running the rest of C.
        pass

    def Execute(self):
        from native_child import Output
        self.mi.output = Output
        self.Call('-exec-continue')
        consumed = []
        while True:
            event = self.mi.Wait()
            reason = event.get('reason', '')
            if reason.startswith('exited'):
                result = Path(self.temp.name) / 'result'
                if reason != 'exited-normally' or not result.exists():
                    raise GdbError('The isolated native call ended without a return value.')
                return ReadJson(result)
            number = event.get('bkptno')
            if number in self.temporary:
                self.temporary.remove(number)
                consumed.append(number)
                Tell(self.directory, 'consumed', consumed)
            self.Prompt(event)
            if (self.directory / 'control').is_file():
                return None


def DebugLibrary(directory, library, function, values, options, step):
    spec = Describe(library, function, values, options)
    try:
        records = ReadJson(directory / 'breaks')
    except FileNotFoundError:
        records = []
    session = NewGdb(LibrarySession, directory)
    try:
        session.Prepare(spec, step, records)
        return session.Execute()
    finally:
        session.Close()
