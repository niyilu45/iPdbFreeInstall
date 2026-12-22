"""Linux process snapshots in the mixed debugger, with a portable controller test."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from native_debug import GdbError
from native_snapshots import PythonSnapshots, SnapshotRequest, SnapshotTable, Table


class FakeGdb:
    def __init__(self):
        self.current = '0'
        self.pids = {self.current: 987}
        self.counter = 0
        self.error = False

    def Console(self, command):
        if command == 'checkpoint':
            if self.error:
                raise GdbError('Could not fork')
            self.counter += 1
            self.pids[str(self.counter)] = 987 + self.counter
        elif command == 'info checkpoints':
            if len(self.pids) == 1:
                return 'No checkpoints.\n'
            return ''.join('{} {} process {} at 0x10\n'.format(
                '*' if key == self.current else ' ', key, pid) for key, pid in self.pids.items())
        elif command.startswith('restart '):
            self.current = command.split()[-1]
            assert self.current in self.pids
        elif command.startswith('delete checkpoint '):
            key = command.split()[-1]
            assert key != self.current
            del self.pids[key]
        else:
            raise AssertionError(command)
        return ''


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.gdb = FakeGdb()
        self.table = SnapshotTable()

    def Apply(self, action, **kwargs):
        return self.table.Apply(self.gdb.Console, dict(action='python-' + action, **kwargs))

    def test_qualified_ids_and_active_column(self):
        rows = Table(lambda command: '   Id Active Target Id Frame\n'
                     '* 1.0 y      process 982   main\n'
                     '  1.3 n      process 987   helper\n')
        self.assertEqual(rows, {'1.0': True, '1.3': False})

    def test_checkpoints_survive_repeated_restores(self):
        self.Apply('create', file='demo.py', line=1)
        self.Apply('create', file='demo.py', line=2)
        for number in (1, 2, 1, 1):
            saved = self.table.entries[number]['id']
            self.Apply('restart', number=number)
            self.assertEqual(self.gdb.current, saved)
            self.assertEqual(len(self.gdb.pids), 3)
            self.assertEqual(set(self.table.entries), {1, 2})
            self.assertNotEqual(self.table.entries[number]['id'], saved)
        self.Apply('delete', number=1)
        self.assertEqual(self.Apply('create', file='demo.py', line=3), 3)
        self.Apply('reset')
        self.assertEqual(len(self.gdb.pids), 1)
        self.assertEqual(self.Apply('create', file='new.py', line=2), 1)

    def test_failed_restore_rolls_back(self):
        self.Apply('create', file='demo.py', line=3)
        self.gdb.error = True
        with self.assertRaisesRegex(GdbError, 'Could not fork'):
            self.Apply('restart', number=1)
        self.assertEqual(self.gdb.current, '0')
        self.assertEqual(self.table.entries[1]['id'], '1')
        self.gdb.error = False
        self.Apply('restart', number=1)
        self.assertEqual(self.gdb.current, '1')

    @patch('checkpoints.CheckSingleThread')
    def test_worker_handoff_publishes_saved_stop_and_current_index(self, check):
        with tempfile.TemporaryDirectory() as directory:
            self.gdb.directory = Path(directory)

            def Request(action, **data):
                SnapshotRequest(self.gdb, dict(action=action, **data))

            frame = SimpleNamespace(f_code=SimpleNamespace(co_filename='demo.py'), f_lineno=1)
            debugger = SimpleNamespace(curframe=frame, stack=[(frame, 1)], curindex=0,
                                       print_stack_entry=Mock(), message=Mock())
            worker = PythonSnapshots(self.gdb.directory, Request)
            self.gdb.error = True
            with self.assertRaisesRegex(ValueError, 'Could not fork'):
                worker.Create(debugger)
            self.assertFalse(worker.entries)
            self.gdb.error = False
            worker.Create(debugger)
            debugger.message.assert_called_with('Checkpoint 1 created')
            frame.f_lineno = 2
            worker.Create(debugger)
            # A restarted clone resumes its own Create call, seeing a fresh
            # reply and all checkpoints added after it was first frozen.
            worker.request = lambda *a, **kw: Request('python-restart', number=1)
            worker.entries = {}
            worker.Create(debugger)
            debugger.message.assert_called_with('Restored checkpoint 1')
            debugger.print_stack_entry.assert_called_with((frame, 1))
            self.assertEqual(worker.entries[2]['line'], 2)
            self.assertEqual(worker.next_id, 3)
            self.assertEqual(check.call_count, 4)
            worker.request = Request
            worker.Delete(1)
            worker.Delete(2)
            worker.Cleanup()
            self.assertEqual(worker.next_id, 1)
            self.assertEqual(len(self.gdb.pids), 1)


@unittest.skipUnless(sys.platform.startswith('linux') and os.getenv('IPDB_TEST_NATIVE_SNAPSHOTS') == '1',
                     'Opt-in Linux GDB process checkpoint test')
class NativeLinuxTests(unittest.TestCase):
    def test_restoring_a_python_call_keeps_the_native_breakpoint(self):
        from test_native_session import NativeSessionTests, NATIVE
        session = NativeSessionTests()
        with session.Session() as command:
            command('b 3')
            command('b 4')
            command('c')
            self.assertIn('Checkpoint 1 created', command('checkpoint'))
            command('b scale.cpp:2')
            command('c', NATIVE)
            command('c')
            session.Location('demo.py', 4)
            self.assertIn('Checkpoint 2 created', command('checkpoint'))
            for number, line in ((1, 3), (2, 4), (1, 3)):
                message = command('restart {}'.format(number))
                self.assertIn('Restored checkpoint {}'.format(number), message)
                session.Location('demo.py', line)
                self.assertIn('N1', command('i b'))
            command('c', NATIVE)
            command('c')
            command('r')
            self.assertIn('No checkpoints', command('i checkpoints'))
            self.assertIn('Checkpoint 1 created', command('checkpoint'))


if __name__ == '__main__':
    unittest.main()
