"""Reusable Python stops in a single-threaded Linux process attached to GDB."""
import atexit
import os
import re

import checkpoints
from native_debug import GdbError, Receive, Tell


# Older GDBs mark the active row with a star. Newer versions also have
# an Active column and optionally qualify every ID with its inferior.
ROW = re.compile(r'^\s*(\*)?\s*(\d+(?:\.\d+)?)\s+(?:([yn])\s+)?process\s+\d+\b')


def Table(console):
    rows = {}
    for line in console('info checkpoints').splitlines():
        match = ROW.match(line)
        if match:
            star, number, active = match.groups()
            rows[number] = bool(star or active == 'y')
    return rows


def Freeze(console, before):
    # MI does not always print a checkpoint ID on successful creation.
    console('checkpoint')
    added = [key for key, active in Table(console).items() if key not in before and not active]
    if len(added) != 1:
        raise GdbError('GDB did not report a unique new Linux checkpoint.')
    return added[0]


class SnapshotTable:
    """Lives outside the inferior so that restoring a stop cannot rewind the index."""
    def __init__(self):
        self.entries = {}
        self.next_id = 1
        self.retired = set()

    def Drop(self, console, number):
        console('delete checkpoint ' + self.entries[number]['id'])
        del self.entries[number]

    def Apply(self, console, request):
        action = request['action']
        if action == 'python-create':
            if len(self.entries) >= 8:
                raise GdbError('At most 8 live checkpoints; delete one first')
            before = Table(console) if self.entries or self.retired else {}
            saved = Freeze(console, before)
            number = self.next_id
            self.entries[number] = dict(id=saved, file=request['file'], line=request['line'])
            self.next_id += 1
            return number
        if action == 'python-reset':
            for number in list(self.entries):
                self.Drop(console, number)
            for checkpoint in list(self.retired):
                console('delete checkpoint ' + checkpoint)
                self.retired.remove(checkpoint)
            self.next_id = 1
            return
        number = request.get('number')
        if number not in self.entries:
            raise GdbError('Unknown checkpoint {}'.format(number))
        if action == 'python-delete':
            self.Drop(console, number)
            return
        if action != 'python-restart':
            raise GdbError('Unknown Python checkpoint action')

        # GDB restart makes the selected process live. Fork a replacement
        # immediately, before continuing it, to keep the original stop reusable.
        before = Table(console)
        old = [key for key, active in before.items() if active]
        target = self.entries[number]['id']
        if len(old) != 1 or before.get(target) is not False:
            raise GdbError('The Linux checkpoint list has changed unexpectedly.')
        console('restart ' + target)
        try:
            self.entries[number]['id'] = Freeze(console, before)
        except GdbError:
            console('restart ' + old[0])
            raise
        try:
            console('delete checkpoint ' + old[0])
        except GdbError:
            # The handoff succeeded. Retry cleanup at the next reset.
            self.retired.add(old[0])
        return number


def SnapshotRequest(session, request):
    """Handle a stopped worker, publishing one response before GDB resumes it."""
    if not hasattr(session, 'python_snapshots'):
        session.python_snapshots = SnapshotTable()
    table = session.python_snapshots
    reply = {'entries': table.entries, 'restored': request['action'] == 'python-restart'}
    try:
        reply['number'] = table.Apply(session.Console, request)
    except GdbError as error:
        reply['error'] = str(error)
    reply['next_id'] = table.next_id
    Tell(session.directory, 'python-snapshot', reply)


class PythonSnapshots:
    def __init__(self, directory, request):
        self.directory = directory
        self.request = request
        self.entries = {}
        self.next_id = 1
        self.owner = os.getpid()

    def Send(self, action, **kwargs):
        self.request('python-' + action, **kwargs)
        # A restart resumes the old Create call with a different process ID.
        self.owner = os.getpid()
        reply = Receive(self.directory, 'python-snapshot', timeout=1)
        self.entries = {int(key): value for key, value in reply['entries'].items()}
        self.next_id = reply['next_id']
        if 'error' in reply:
            raise ValueError(reply['error'])
        return reply

    def Create(self, debugger):
        if len(self.entries) >= 8:
            raise ValueError('At most 8 live checkpoints; delete one first')
        checkpoints.CheckSingleThread()
        frame = debugger.curframe
        reply = self.Send('create', file=frame.f_code.co_filename, line=frame.f_lineno)
        if reply['restored']:
            checkpoints.PublishRestore(debugger, reply['number'])
        else:
            debugger.message('Checkpoint {} created'.format(reply['number']))

    def Restart(self, number):
        if number not in self.entries:
            raise ValueError('Unknown checkpoint {}'.format(number))
        checkpoints.CheckSingleThread()
        self.Send('restart', number=number)

    def Delete(self, number):
        self.Send('delete', number=number)

    def Reset(self):
        if self.next_id != 1:
            self.Send('reset')

    def Cleanup(self):
        if self.owner == os.getpid():
            self.Reset()


def InstallSnapshots(directory, request, _pdb_class):
    # Keep the standard ipdb checkpoint commands, including range deletion.
    manager = PythonSnapshots(directory, request)
    checkpoints.Manager = manager
    atexit.register(manager.Cleanup)
