"""Independent checkpoints for an owned native inferior while Python waits."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from native_debug import GdbError, Say, Session


def CloseGdb(process):
    try:
        if process.poll() is None:
            try:
                process.stdin.write(b'-gdb-exit\n')
                process.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
                process.wait(timeout=3)
    finally:
        process.stdin.close()
        process.stdout.close()


def NewGdb(cls, directory, cwd=None):
    gdb = shutil.which(os.environ.get('IPDB_GDB') or 'gdb')
    if not gdb:
        raise GdbError('Cannot find GDB on PATH or via IPDB_GDB.')
    command = [os.path.abspath(gdb), '-q', '-nx', '-iex', 'set auto-load off', '--interpreter=mi2']
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == 'win32' else 0
    process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, bufsize=0, creationflags=flags)
    try:
        return cls(process, directory)
    except BaseException:
        CloseGdb(process)
        raise


def Digest(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.digest()


def Frame(frame):
    return (frame.get('fullname') or frame.get('file'), frame.get('line'), frame.get('func'))


def Stop(event):
    return (event.get('reason'), event.get('bkptno'), Frame(event.get('frame', {})))


class ReplaySession(Session):
    """The session owns a standalone executable or an isolated call helper."""

    replay = False

    def Close(self):
        CloseGdb(self.mi.process)

    def Adopt(self, candidate):
        """Swap any extra process-specific resources after the MI handles swap."""

    def StartReplay(self, executable, force=False):
        self.replay = force or (self.directory / 'replay-enabled').is_file()
        if self.replay:
            self.checkpoints = {}
            self.next_checkpoint = 1
            self.executable = Path(executable)
            self.digest = Digest(self.executable)
            self.history = []
            self.edits = []
        elif sys.platform.startswith('linux'):
            from native_snapshots import SnapshotTable
            self.snapshots = SnapshotTable()
            self.checkpoints = self.snapshots.entries

    def Call(self, command):
        result = super().Call(command)
        if self.replay and command.startswith('-exec-'):
            self.history.append(('exec', command))
        return result

    def Console(self, command):
        result = super().Console(command)
        if self.replay:
            word = command.partition(' ')[0]
            if word in ('b', 'break', 'tbreak', 'delete', 'disable', 'enable', 'condition'):
                self.history.append(('console', command))
                self.edits.append(command)
            elif word in ('f', 'frame', 'up', 'down'):
                self.history.append(('console', command))
        return result

    def Prompt(self, event):
        if self.replay:
            self.history.append(('stop', Stop(event)))
            if (event.get('disp') == 'del' and event.get('bkptno') and
                    event['bkptno'] != self.step_id):
                # A consumed one-shot breakpoint stays deleted across restores.
                self.edits.append('delete ' + event['bkptno'])
        return super().Prompt(event)

    def Signature(self):
        stack = self.Call('-stack-list-frames 0 63')[0]['stack']
        frames = [Frame(item['frame']) for item in stack if item['frame'].get('line')]
        values = self.Call('-stack-list-variables --simple-values')[0]['variables']
        # Relocated addresses need not match between processes.
        scalars = [(item['name'], item.get('type'), item['value']) for item in values
                   if 'value' in item and '*' not in item.get('type', '')
                   and '&' not in item.get('type', '') and not item['value'].startswith('0x')]
        return frames, scalars

    def BreakpointTable(self):
        fields = ('number', 'original-location', 'disp', 'enabled', 'cond')
        table = self.Call('-break-list')[0]['BreakpointTable']
        return [tuple(item['bkpt'].get(key) for key in fields) for item in table.get('body', [])]

    def Save(self):
        if len(self.checkpoints) >= 8:
            raise GdbError('At most 8 native checkpoints. Delete one first.')
        frame = self.Call('-stack-info-frame')[0]['frame']
        path, line, function = Frame(frame)
        if not path or not line or frame.get('level') != '0':
            raise GdbError('Select native frame 0 at a source line before saving a checkpoint.')
        if self.replay:
            record = dict(file=path, line=line, source=Digest(path), signature=self.Signature(),
                          history=tuple(self.history), edits=len(self.edits))
            from replay_session import ReplayNotice
            ReplayNotice(Path(os.environ.get('IPDB_REPLAY_SESSION', self.directory)), Say, mixed=True)
            number = self.next_checkpoint
            self.checkpoints[number] = record
            self.next_checkpoint += 1
        else:
            number = self.Snapshot('create', file=path, line=line)
        self.checkpoints[number]['function'] = function
        Say('Native checkpoint {} created at {}:{}'.format(number, path, line))

    def RestoreReplay(self, record):
        if self.digest != Digest(self.executable) or record['source'] != Digest(record['file']):
            raise GdbError('Native executable or source changed since this checkpoint was created.')
        candidate = self.Clone()
        try:
            # Reproduce only navigation and breakpoint edits. A printed C
            # expression may invoke code and must never be re-evaluated here.
            candidate.mi.output = lambda data: None
            deadline = time.monotonic() + 20
            event = None
            for op, data in record['history']:
                if time.monotonic() >= deadline:
                    raise GdbError('Native checkpoint replay timed out.')
                if op == 'exec':
                    candidate.Call(data)
                elif op == 'console':
                    candidate.Console(data)
                else:
                    event = candidate.mi.Wait(max(0, deadline - time.monotonic()))
                    if Stop(event) != data:
                        raise GdbError('Native checkpoint replay reached a different source stop.')
            if event is None or candidate.Signature() != record['signature']:
                raise GdbError('Native checkpoint replay reached different stack frames or scalar values.')
            # Carry debugger edits forward without running past the saved stop.
            candidate.history = list(record['history'])
            for command in self.edits[record['edits']:]:
                candidate.Console(command)
            if candidate.BreakpointTable() != self.BreakpointTable():
                raise GdbError('Could not preserve the current native breakpoints.')
            candidate.mi.output = self.mi.output
            self.mi, candidate.mi = candidate.mi, self.mi
            self.Adopt(candidate)
            self.history = candidate.history
            self.event = event
            self.step_id = None
        finally:
            candidate.Close()

    def Snapshot(self, action, **details):
        if action != 'delete' and len(self.Call('-thread-info')[0]['threads']) != 1:
            raise GdbError('Native process checkpoints require a single-threaded executable.')
        return self.snapshots.Apply(self.Console, dict(action='python-' + action, **details))

    def CheckpointCommand(self, word, args, frame):
        args = args.strip()
        part = args.split(None, 1)
        query = (word in ('i', 'info', 'd', 'delete') and part and len(part[0]) >= 2
                 and 'checkpoints'.startswith(part[0]))
        if len(word) >= 3 and 'restart'.startswith(word):
            word = 'restart'
        if not query and word != 'restart' and (len(word) < 2 or not 'checkpoint'.startswith(word)):
            return False
        if not self.replay and not sys.platform.startswith('linux'):
            raise GdbError('Native replay checkpoints require --native --checkpoint-replay.')
        try:
            if word in ('i', 'info'):
                if not self.checkpoints:
                    Say('No native checkpoints')
                for number, record in sorted(self.checkpoints.items()):
                    Say('{} {} at {}:{}'.format(number, record['function'], record['file'], record['line']))
            elif word in ('d', 'delete'):
                from gdb_commands import ParseIds
                if len(part) < 2:
                    raise GdbError('Usage: delete checkpoint ID [ID-ID ...]')
                for number in ParseIds(part[1]):
                    if number not in self.checkpoints:
                        Say('No native checkpoint {}'.format(number))
                        continue
                    if self.replay:
                        del self.checkpoints[number]
                    else:
                        self.Snapshot('delete', number=number)
                    Say('Deleted native checkpoint {}'.format(number))
            elif word == 'restart':
                if not args.isdigit():
                    raise GdbError('Usage: restart ID')
                number = int(args)
                if number not in self.checkpoints:
                    raise GdbError('Unknown native checkpoint {}'.format(number))
                record = self.checkpoints[number]
                if self.replay:
                    self.RestoreReplay(record)
                else:
                    self.Snapshot('restart', number=number)
                Say('Restored native checkpoint {}'.format(number))
                self.Location(self.Call('-stack-info-frame')[0]['frame'])
            else:
                if args:
                    raise GdbError('Usage: checkpoint')
                self.Save()
        except (OSError, EOFError, subprocess.SubprocessError, KeyboardInterrupt) as error:
            raise GdbError('Native checkpoint failed: {}'.format(str(error) or 'cancelled'))
        return True
