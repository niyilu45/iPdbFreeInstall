"""Drive system GDB outside the Python worker so a native stop cannot freeze its UI."""
import json
import mmap
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from native_mi import Quote, Transport
from replay_session import ReadJson, SessionFile


def Tell(directory, name, value):
    temporary = directory / (name + '.tmp')
    temporary.write_text(json.dumps(value), encoding='ascii')
    SessionFile(temporary.replace, directory / name)


def ControlFlag(directory, create=False):
    # A one-byte shared flag keeps filesystem checks off hot C call paths.
    with (directory / 'interrupt').open('w+b' if create else 'r+b') as stream:
        if create:
            stream.write(b'\0')
            stream.flush()
        return mmap.mmap(stream.fileno(), 1)


def Receive(directory, name, timeout=20):
    path = directory / name
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError('Native debugger timed out waiting for ' + name)
        time.sleep(0.01)
    data = ReadJson(path)
    SessionFile(path.unlink)
    return data


def ReadCommand(prompt):
    if sys.stdin.isatty():
        return input(prompt)
    # Two processes share the terminal. Do not buffer the other prompt's input.
    print(prompt, end='', flush=True)
    line = bytearray()
    while True:
        char = os.read(sys.stdin.fileno(), 1)
        if not char and not line:
            raise EOFError
        if not char or char == b'\n':
            return line.decode(sys.stdin.encoding or 'utf-8', 'replace').rstrip('\r')
        line.extend(char)


def Say(message):
    if message:
        print(message.rstrip(), flush=True)


class GdbError(Exception):
    pass


class Session:
    def __init__(self, process, directory):
        self.mi = Transport(process)
        self.directory = directory
        self.images = {}
        self.step_id = None
        self.last = ''
        self.Call('-gdb-set pagination off')
        self.Call('-gdb-set confirm off')
        self.Call('-gdb-set print thread-events off')
        self.Call('-gdb-set breakpoint pending on')

    def Call(self, command):
        kind, fields, output = self.mi.Command(command)
        if kind == '^error':
            raise GdbError(fields.get('msg', 'GDB rejected the command'))
        return fields, output

    def Console(self, command):
        return self.Call('-interpreter-exec console ' + Quote(command))[1]

    def SymbolFiles(self, images):
        # Some MinGW GDB builds have no XML support and never see DLL events.
        for path, address in images.items():
            if self.images.get(path) == address:
                continue
            if not os.path.isfile(path) or '\n' in path or '\r' in path:
                continue
            try:
                if 'No symbol matches' in self.Console('info symbol ' + hex(address)):
                    self.Console('add-symbol-file {} {}'.format(Quote(Path(path).as_posix()), hex(address)))
                self.images[path] = address
            except GdbError as error:
                Say('[ipdb] Cannot load symbols for {}: {}'.format(path, error))

    def Break(self, location, condition='', temporary=False, announce=True):
        flags = '-t ' if temporary else ''
        if condition:
            flags += '-c ' + Quote(condition) + ' '
        data, _ = self.Call('-break-insert ' + flags + '-f ' + Quote(location))
        bp = data['bkpt']
        if not temporary and announce:
            Say('Native breakpoint N{} at {}{}'.format(bp['number'], location,
                ' (pending library load)' if bp.get('pending') else ''))
        return bp

    def ClearStep(self):
        if self.step_id:
            try:
                self.Call('-break-delete ' + self.step_id)
            except GdbError:
                pass
            self.step_id = None

    def SaveBreakpoints(self, show=False):
        # Keep numeric IDs local to each GDB. Prefix them when shown in ipdb.
        table = self.Call('-break-list')[0]['BreakpointTable']
        records = []
        for item in table.get('body', []):
            bp = item.get('bkpt', {})
            number = bp.get('number')
            location = bp.get('original-location')
            if not number or number == self.step_id or not location:
                continue
            condition = bp.get('cond', '')
            enabled = bp.get('enabled') == 'y'
            records.append(dict(number=number, location=location, condition=condition,
                                temporary=bp.get('disp') == 'del', enabled=enabled))
            if show:
                Say('N{} [{}] {}{}{}'.format(number, 'enabled' if enabled else 'disabled',
                    location, ' if ' + condition if condition else '',
                    ' (pending library load)' if bp.get('pending') else ''))
        Tell(self.directory, 'breaks', records)

    def BreakpointsChanged(self):
        self.SaveBreakpoints()

    def RestoreBreakpoints(self, records):
        # A replay candidate has a new GDB. Keep the native IDs even if the
        # user deleted some lower IDs since saving the Python checkpoint.
        previous = 0
        for item in records:
            number = int(item['number'])
            if number <= previous or number - previous > 10000:
                raise GdbError('Cannot restore native breakpoint numbering.')
            for _ in range(previous + 1, number):
                gap = self.Break('__ipdb_unused_breakpoint__', temporary=True)
                self.Call('-break-delete ' + gap['number'])
            bp = self.Break(item['location'], item['condition'], item['temporary'], announce=False)
            if bp['number'] != item['number']:
                raise GdbError('Native breakpoint ID changed during replay.')
            if not item['enabled']:
                self.Call('-break-disable ' + bp['number'])
            previous = number
        self.SaveBreakpoints()

    def ResumeForControl(self):
        with ControlFlag(self.directory) as flag:
            flag[0] = 1
        self.Call('-exec-continue')

    def CheckpointCommand(self, word, args, frame):
        if (len(word) >= 2 and 'checkpoint'.startswith(word)
                or len(word) >= 3 and 'restart'.startswith(word)
                or word in ('d', 'delete', 'i', 'info') and args.startswith('ch')):
            raise GdbError('Library checkpoints need --native --checkpoint-replay and a replayable ctypes call.')
        return False

    def Request(self):
        request = Receive(self.directory, 'request')
        try:
            self.SymbolFiles(request.get('images', {}))
            action = request['action']
            self.ClearStep()
            if action.startswith('python-'):
                from native_snapshots import SnapshotRequest
                SnapshotRequest(self, request)
            elif action == 'restore':
                self.RestoreBreakpoints(request['records'])
                Tell(self.directory, 'restore-result', None)
            elif action == 'step':
                name, address, _ = request['target']
                info = self.Console('info line *' + hex(address))
                if 'No line number' in info or 'No symbol' in info:
                    raise GdbError('No source lines for {}. Build the library with -g -O0.'.format(name))
                symbol = self.Console('info symbol ' + hex(address)).partition(' in section ')[0].strip()
                bp = self.Break(symbol or name, temporary=True)
                self.step_id = bp['number']
                if bp.get('pending'):
                    self.ClearStep()
                    self.step_id = self.Break('*' + hex(address), temporary=True)['number']
            elif action == 'break':
                self.Break(request['location'], request['condition'], request['temporary'])
            elif action == 'manage':
                self.Call('-break-{} {}'.format(request['operation'], request['numbers']))
            if action in ('break', 'manage', 'list', 'snapshot', 'cleanup'):
                self.SaveBreakpoints(show=action == 'list')
        except (GdbError, ValueError, OSError) as error:
            if request['action'] == 'restore':
                Tell(self.directory, 'restore-result', str(error))
            else:
                Say('[ipdb] ' + str(error))
        self.Call('-exec-continue')

    def Location(self, frame):
        filename = frame.get('fullname') or frame.get('file')
        line = int(frame.get('line', 0))
        path = os.environ.get('IPDB_VIM_STATE')
        if path and filename and line and os.path.isfile(filename):
            from source_vim import Publish
            try:
                Publish(path, filename, line)
                return
            except OSError as error:
                Say('[ipdb] Vim source sync failed: {}'.format(error))
        if filename and line:
            import linecache
            Say('{} at {}:{}\n{}'.format(frame.get('func', '?'), filename, line,
                                          linecache.getline(filename, line).strip()))
        else:
            Say('{} at {} (no source)'.format(frame.get('func', '?'), frame.get('addr', '?')))

    def Prompt(self, event):
        self.event = event
        frame = event.get('frame', {})
        reason = event.get('reason')
        number = event.get('bkptno')
        if number and number == self.step_id:
            self.step_id = None
        elif number:
            Say('Native breakpoint N{} hit'.format(number))
        elif reason == 'signal-received':
            Say('GDB stopped on {}'.format(event.get('signal-name', 'signal')))
        elif reason in ('end-stepping-range', 'function-finished') and (
                not frame.get('line') or frame.get('func', '').startswith(('ffi_call', 'cfunction_vectorcall_'))
                or (reason == 'function-finished' and frame.get('func', '').startswith(
                    ('_PyEval_', '_PyObject_', 'PyObject_', 'PyCFunction_')))):
            # The native call returned to libffi or the CPython interpreter.
            self.Call('-exec-continue')
            return
        self.Location(frame)
        actions = {'s': 'step', 'step': 'step', 'n': 'next', 'next': 'next',
                   'fin': 'finish', 'finish': 'finish', 'c': 'continue', 'cont': 'continue',
                   'continue': 'continue'}
        while True:
            try:
                line = ReadCommand('(gdb) ').strip() or self.last
            except EOFError:
                line = 'q'
            except KeyboardInterrupt:
                Say('^C')
                continue
            if not line:
                continue
            self.last = line
            word, _, args = line.partition(' ')
            args = args.strip()
            try:
                if self.CheckpointCommand(word, args, frame):
                    self.last = ''
                    continue
                if word in actions and not args:
                    self.Call('-exec-' + actions[word])
                    return
                if word in ('r', 'run', 'q', 'quit'):
                    Tell(self.directory, 'control', 'run' if word in ('r', 'run') else 'quit')
                    Say('[ipdb] Returning to Python to ' + ('restart.' if word in ('r', 'run') else 'quit.'))
                    self.ResumeForControl()
                    return
                if word in ('i', 'info'):
                    line = 'info ' + args
                elif word.split('/')[0] not in ('p', 'print', 'x', 'bt', 'backtrace', 'where',
                        'f', 'frame', 'up', 'down', 'l', 'list', 'b', 'break', 'tbreak', 'd',
                        'delete', 'dis', 'disable', 'en', 'enable', 'condition', 'whatis', 'ptype',
                        'display', 'undisplay', 'help', 'h', 'thread', 'disassemble'):
                    raise GdbError('Use s, n, fin, c, p, bt, b, info, frame, r or q.')
                elif word in ('d', 'dis', 'en', 'enable', 'delete', 'disable'):
                    operation = {'d': 'delete', 'dis': 'disable', 'en': 'enable'}.get(word, word)
                    if not args:
                        raise GdbError('Specify a native breakpoint number.')
                    line = operation + ' ' + args.replace('N', '')
                Say(self.Console(line))
                if word in ('b', 'break', 'tbreak', 'd', 'delete', 'dis', 'disable', 'en', 'enable', 'condition'):
                    self.BreakpointsChanged()
                if word in ('f', 'frame', 'up', 'down', 'thread'):
                    self.Location(self.Call('-stack-info-frame')[0]['frame'])
            except (GdbError, ValueError) as error:
                Say('*** ' + str(error))

    def Run(self, pid):
        stop = None
        activation = None
        if os.environ.get('IPDB_REPLAY_SESSION'):
            stop = Path(os.environ['IPDB_REPLAY_SESSION']) / ('stop-' + os.environ['IPDB_REPLAY_WORKER'])
            if os.environ.get('IPDB_REPLAY_TARGET'):
                activation = stop.with_name('activate-' + os.environ['IPDB_REPLAY_WORKER'])
        self.Call('-target-attach ' + str(pid))
        self.mi.Wait(15)
        self.Console('handle SIGINT nostop noprint pass')
        self.Call('-exec-continue')
        Tell(self.directory, 'ready', True)
        while True:
            try:
                event = self.mi.Wait(0.2 if stop is not None else None)
            except TimeoutError:
                if stop is not None and stop.exists():
                    return 1
                continue
            except KeyboardInterrupt:
                # The foreground Python worker receives the terminal interrupt.
                continue
            reason = event.get('reason', '')
            if reason.startswith('exited'):
                return int(event.get('exit-code', '0'), 8) if reason != 'exited-signalled' else 1
            if event.get('signal-name') == 'SIGTRAP' and (self.directory / 'request').is_file():
                self.Request()
            elif (self.directory / 'control').exists() and reason == 'breakpoint-hit':
                self.Call('-exec-continue')
            elif activation is not None and not activation.exists():
                # An unverified candidate must never consume terminal input.
                raise GdbError('Unexpected native stop during Python checkpoint replay.')
            else:
                self.Prompt(event)


def ForkWorker():
    # The Linux GDB process must be the worker's parent under normal ptrace
    # restrictions. Keep the original terminal separate from GDB's MI pipes.
    fds = [int(fd) for fd in sys.argv[2:5]]
    config = json.loads(sys.argv[5])
    parent = os.getpid()
    if os.fork() == 0:
        # The supervisor cannot waitpid() this grandchild. Do not leave it
        # reading the terminal if GDB fails or detaches unexpectedly.
        import ctypes
        pr_set_pdeathsig = 1
        if ctypes.CDLL(None).prctl(pr_set_pdeathsig, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:
            os._exit(1)
        for index, fd in enumerate(fds):
            os.dup2(fd, index)
        for fd in fds:
            os.close(fd)
        os.execv(sys.executable, config['worker'])
    for fd in fds:
        os.close(fd)
    os.setpgid(0, 0)
    os.environ['LC_ALL'] = 'C'
    os.execv(config['gdb'][0], config['gdb'])


def Launch(launcher, arguments):
    if sys.platform != 'win32' and not sys.platform.startswith('linux'):
        raise RuntimeError('Native debugging supports Windows and Linux.')
    gdb = shutil.which(os.environ.get('IPDB_GDB') or 'gdb')
    if not gdb:
        raise RuntimeError('Native debugging needs GDB on PATH or IPDB_GDB set to its executable.')
    if not arguments or arguments[0].startswith('-'):
        raise RuntimeError('Usage: ipdb --native script.py [arguments]')
    if sys.platform.startswith('linux') and sys.stdin.isatty():
        from terminal_keys import ConfigureReadline
        ConfigureReadline()
    options = ['-B', '-u'] + (['-S'] if sys.flags.no_site else [])
    worker = [sys.executable] + options + [str(launcher), '--plain', '--native'] + arguments
    gdb = [gdb, '-q', '-nx', '-iex', 'set auto-load off', '--interpreter=mi2']
    if not os.environ.get('IPDB_REPLAY_TARGET'):
        Say('[ipdb] Starting native debugging with ' + gdb[0])
    with tempfile.TemporaryDirectory(prefix='ipdb-native-') as root:
        directory = Path(root)
        if os.environ.get('IPDB_REPLAY_SESSION'):
            (directory / 'replay-enabled').touch()
        env = dict(os.environ, IPDB_NATIVE_WORKER=root)
        pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        child = None
        if sys.platform == 'win32':
            debugger = subprocess.Popen(gdb, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
                                        env=dict(os.environ, LC_ALL='C'), **pipes)
        else:
            fds = [os.dup(i) for i in range(3)]
            try:
                command = [sys.executable, '-B', __file__, '--fork'] + list(map(str, fds))
                command.append(json.dumps({'worker': worker, 'gdb': gdb}))
                debugger = subprocess.Popen(command, env=env, pass_fds=fds, **pipes)
            finally:
                for fd in fds:
                    os.close(fd)
        try:
            if sys.platform == 'win32':
                child = subprocess.Popen(worker, env=env)
            session = Session(debugger, directory)
            pid = Receive(directory, 'pid')
            if child and pid != child.pid:
                raise RuntimeError('Unexpected native worker PID')
            return session.Run(pid)
        finally:
            if child is not None and child.poll() is None and os.environ.get('IPDB_REPLAY_SESSION'):
                child.terminate()
                child.wait()
            if debugger.poll() is None:
                try:
                    debugger.stdin.write(b'-gdb-exit\n')
                    debugger.stdin.flush()
                    debugger.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    debugger.kill()
                    debugger.wait()
            debugger.stdin.close()
            debugger.stdout.close()
            if child is not None and child.poll() is None:
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    child.wait()


if __name__ == '__main__' and sys.argv[1:2] == ['--fork']:
    ForkWorker()
