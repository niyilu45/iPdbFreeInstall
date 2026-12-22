"""Step into a foreground executable launched by a direct subprocess call."""
import ast
import linecache
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys

from native_debug import GdbError, Tell
from native_mi import Quote
from replay_session import ReadJson
from native_replay import NewGdb, ReplaySession


_FUNCTIONS = {name: getattr(subprocess, name) for name in ('run', 'call', 'check_call')}
_PATH_TYPES = (str, type(Path()))
_armed = None


def DirectCall(frame):
    """Match the statement itself. Never evaluate its arguments to identify a launch."""
    filename = frame.f_code.co_filename
    line = frame.f_lineno
    try:
        try:
            tree = ast.parse(linecache.getline(filename, line).strip())
            if len(tree.body) != 1:
                return None
            statement = tree.body[0]
        except SyntaxError:
            tree = ast.parse(''.join(linecache.getlines(filename)))
            statements = [node for node in ast.walk(tree)
                          if isinstance(node, ast.stmt) and node.lineno == line]
            if len(statements) != 1:
                return None
            statement = statements[0]
    except (SyntaxError, ValueError, RecursionError, OSError):
        return None
    if not isinstance(statement, (ast.Expr, ast.Assign, ast.AnnAssign, ast.Return)):
        return None
    call = statement.value
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
        return None
    owner, name = call.func.value, call.func.attr
    if not isinstance(owner, ast.Name) or name not in _FUNCTIONS:
        return None
    scope = frame.f_locals
    if type(scope) is not dict or scope.get(owner.id, frame.f_globals.get(owner.id)) is not subprocess:
        return None
    if getattr(subprocess, name) is not _FUNCTIONS[name]:
        return None
    # A nested launch from this same source line would consume the one-shot
    # handler before the outer call. Let Python step through ambiguous calls.
    for node in ast.walk(call):
        if node is call or not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr == name:
            return None
        if isinstance(node.func, ast.Name):
            alias = node.func.id
            if scope.get(alias, frame.f_globals.get(alias)) is _FUNCTIONS[name]:
                return None
    options = ('args', 'cwd', 'check') if name == 'run' else ('args', 'cwd')
    if len(call.args) > 1 or any(keyword.arg not in options for keyword in call.keywords):
        return None
    return name


def Target(args, cwd):
    if cwd is not None and type(cwd) not in _PATH_TYPES:
        return None
    if type(args) in _PATH_TYPES:
        if sys.platform == 'win32' and type(args) is str and ' ' in args:
            return None
        args = [args]
    if type(args) not in (list, tuple) or not args:
        return None
    if any(type(item) not in _PATH_TYPES for item in args):
        return None
    argv = list(map(str, args))
    if any('\r' in item or '\n' in item or '\0' in item for item in argv):
        return None
    # Don't replace PATH resolution, shell scripts or interpreter invocations.
    path = Path(argv[0])
    if sys.platform == 'win32':
        if path.suffix.lower() != '.exe':
            return None
    else:
        if '/' not in argv[0]:
            return None
        if cwd is not None:
            path = Path(cwd) / path
    try:
        if not path.is_file() or not os.access(str(path), os.X_OK):
            return None
        header = b'MZ' if sys.platform == 'win32' else b'\x7fELF'
        with path.open('rb') as stream:
            if stream.read(len(header)) != header:
                return None
    except OSError:
        return None
    return path.absolute(), argv[1:]


def Output(data):
    # Match an ordinary inherited child stdout, even if Python redirected sys.stdout.
    while data:
        try:
            count = os.write(1, data)
        except OSError:
            return
        if not count:
            return
        data = data[count:]


class ChildSession(ReplaySession):
    def SaveBreakpoints(self, show=False):
        # Child-local IDs and locations must not replace the parent's table.
        pass

    def ResumeForControl(self):
        # This session owns the child. GDB can quit while it is stopped.
        pass

    def Clone(self):
        candidate = NewGdb(type(self), self.directory, self.cwd)
        try:
            candidate.Prepare(self.executable, self.arguments, self.cwd, self.records)
            return candidate
        except BaseException:
            candidate.Close()
            raise

    def Prepare(self, executable, arguments, cwd=None, records=None):
        self.cwd = cwd
        self.arguments = arguments
        self.Call('-file-exec-and-symbols ' + Quote(executable.as_posix()))
        if arguments:
            if sys.platform == 'win32':
                text = subprocess.list2cmdline(arguments)
            else:
                text = ' '.join(shlex.quote(value) for value in arguments)
            self.Console('set args ' + text)
        # Share the terminal directly when possible. With piped I/O, GDB also
        # forwards inferior output on its MI pipe.
        if (sys.platform != 'win32' and sys.stdin.isatty() and sys.stdout.isatty()
                and not (self.directory / 'replay-enabled').is_file()):
            self.Call('-inferior-tty-set ' + Quote(os.ttyname(sys.stdin.fileno())))
        else:
            self.mi.output = Output
        if records is None:
            try:
                records = ReadJson(self.directory / 'breaks')
            except FileNotFoundError:
                records = []
        self.records = records
        self.RestoreBreakpoints(records)
        self.temporary = {record['number'] for record in records if record['temporary']}
        main = self.Call('-break-insert -t main')[0]['bkpt']
        if not main.get('line'):
            raise GdbError('No source line for main. Build the executable with -g -O0.')
        self.step_id = main['number']
        self.StartReplay(executable)

    def Execute(self):
        self.Call('-exec-run')
        consumed = []
        while True:
            event = self.mi.Wait()
            reason = event.get('reason', '')
            if reason == 'exited-signalled':
                return -int(getattr(signal, event.get('signal-name', ''), 1))
            if reason.startswith('exited'):
                return int(event.get('exit-code', '0'), 8)
            number = event.get('bkptno')
            if number in self.temporary:
                self.temporary.remove(number)
                consumed.append(number)
                Tell(self.directory, 'consumed', consumed)
            self.Prompt(event)
            if (self.directory / 'control').is_file():
                return 0


def DebugChild(debugger, directory, target, cwd):
    executable, arguments = target
    launched = False
    try:
        session = NewGdb(ChildSession, directory, cwd)
        try:
            session.Prepare(executable, arguments, cwd)
            launched = True
            return session.Execute()
        finally:
            session.Close()
    except (OSError, GdbError, EOFError, ValueError) as error:
        if launched:
            # Once the executable may have run, never repeat its side effects.
            raise RuntimeError('Child debugger failed: {}'.format(error)) from error
        debugger.error('Cannot step into {}: {}. Running normally.'.format(executable, error))
        return None


def CancelChild():
    global _armed
    if _armed is not None:
        name, wrapper, _, _ = _armed
        _armed = None
        if getattr(subprocess, name) is wrapper:
            setattr(subprocess, name, _FUNCTIONS[name])


def StepChild(debugger, frame, directory):
    """Intercept only the next call from this exact Python frame and line."""
    global _armed
    CancelChild()
    name = DirectCall(frame)
    if not name:
        return False
    original = _FUNCTIONS[name]

    def Invoke(*args, **kwargs):
        current = _armed
        caller = sys._getframe(1)
        if (not current or current[1] is not Invoke or caller is not current[2]
                or caller.f_lineno != current[3]):
            return original(*args, **kwargs)
        CancelChild()
        if len(args) > 1 or (args and 'args' in kwargs):
            return original(*args, **kwargs)
        command = args[0] if args else kwargs.get('args')
        cwd = kwargs.get('cwd')
        target = Target(command, cwd)
        if target is None:
            return original(*args, **kwargs)
        # Keep the debugger's own subprocess and pipe frames out of IPython's
        # frame caches. On Windows retaining a write handle prevents EOF.
        trace = sys.gettrace()
        sys.settrace(None)
        try:
            code = DebugChild(debugger, directory, target, cwd)
        finally:
            sys.settrace(trace)
        if code is None:
            return original(*args, **kwargs)
        if code and (name == 'check_call' or kwargs.get('check')):
            raise subprocess.CalledProcessError(code, command)
        if name == 'run':
            return subprocess.CompletedProcess(command, code)
        return code

    _armed = name, Invoke, frame, frame.f_lineno
    setattr(subprocess, name, Invoke)
    return True
