"""Exercise opt-in checkpoints through a native Windows debugger session."""
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest


NOTICE = b'Restoring a replay checkpoint reruns the script from the start in a separate process.'


@unittest.skipUnless(sys.platform == 'win32', 'Native Windows Python required')
class ReplayTests(unittest.TestCase):
    def test_ready_file_retries_transient_windows_access_errors(self):
        from unittest.mock import patch
        from replay_session import ReadJson
        with patch('replay_session.time.sleep') as wait:
            with patch.object(Path, 'read_text', side_effect=[PermissionError(), '{"error": null}']):
                self.assertEqual(ReadJson('ready.json'), {'error': None})
                wait.assert_called_once_with(0.01)
            with patch.object(Path, 'read_text', side_effect=PermissionError()) as read:
                with self.assertRaises(PermissionError):
                    ReadJson('ready.json')
                self.assertEqual(read.call_count, 7)

    @contextmanager
    def Session(self, script, cwd=None):
        launcher = Path(__file__).resolve().with_name('portable_ipdb.py')
        env = dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1')
        process = subprocess.Popen([sys.executable, str(launcher), '--plain', '--checkpoint-replay', str(script)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, cwd=cwd)
        output = bytearray()

        # readline() cannot see an interactive prompt until its trailing newline.
        def DrainBytes():
            descriptor = process.stdout.fileno()
            try:
                while True:
                    chunk = os.read(descriptor, 8192)
                    if not chunk:
                        return
                    output.extend(chunk)
            except OSError:
                pass

        reader = threading.Thread(target=DrainBytes, daemon=True)
        reader.start()
        start = 0

        def Wait(*markers):
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if all(marker in output[start:] for marker in markers):
                    return bytes(output[start:])
                if process.poll() is not None:
                    reader.join(1)
                    break
                time.sleep(0.01)
            self.fail('Missing {!r}: {!r}'.format(markers, bytes(output)))

        def Command(line, *markers):
            nonlocal start
            start = len(output)
            process.stdin.write(line + b'\n')
            process.stdin.flush()
            return Wait(b'ipdb>', *markers)

        try:
            Wait(b'ipdb>')
            yield Command, output
            process.stdin.write(b'q\n')
            process.stdin.flush()
            self.assertEqual(process.wait(timeout=10), 0)
            reader.join(2)
        finally:
            if process.poll() is None:
                process.stdin.close()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            reader.join(2)
            if not process.stdin.closed:
                process.stdin.close()
            process.stdout.close()

    def test_replay_restores_multiple_checkpoints_and_notifies_once_per_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'sample loop.py'
            script.write_text('value = 11\nvalue = 16\nvalue = 23\nprint(value)\n')
            with self.Session(script) as (command, output):
                command(b'n')
                command(b'checkpoint', NOTICE, b'Replay checkpoint 1 created')
                command(b'n')
                self.assertNotIn(NOTICE, command(b'checkpoint', b'Replay checkpoint 2 created'))
                command(b'n')
                for number, value in ((1, b'11'), (2, b'16'), (1, b'11')):
                    command(('restart {}'.format(number)).encode(),
                            ('Restored replay checkpoint {}'.format(number)).encode())
                    command(b'p value', value + b'\r\n')
                command(b'r')
                command(b'n')
                self.assertNotIn(NOTICE, command(b'checkpoint', b'Replay checkpoint 1 created'))
                self.assertEqual(output.count(NOTICE), 1)
            with self.Session(script) as (command, output):
                command(b'n')
                command(b'checkpoint', NOTICE, b'Replay checkpoint 1 created')
                self.assertEqual(output.count(NOTICE), 1)

    def test_plot_snapshots_respect_replay_expression_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'sample.py'
            script.write_text('values = [1, 2]\nvalues.append(3)\nprint(values)\n')
            with self.Session(script, directory) as (command, _):
                command(b'n')
                command(b'checkpoint', b'Replay checkpoint 1 created')
                command(b'plot values.append(9)', b'read-only')
                command(b'plot values', b'Plot saved to')
                command(b'n')
                command(b'pl values[:]', b'Plot saved to')
                command(b'restart 1', b'Restored replay checkpoint 1')
                command(b'p values', b'[1, 2]\r\n')
                command(b'plot values', b'Plot saved to')
                self.assertEqual(len(list((Path(directory) / 'ipdCache').glob('plot-*.html'))), 3)

    def test_edited_source_keeps_the_original_frame_and_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'sample.py'
            script.write_text('value = 11\nvalue = 16\nprint(value)\n')
            with self.Session(script) as (command, _):
                command(b'n')
                command(b'checkpoint', b'Replay checkpoint 1 created')
                command(b'n')
                script.write_text('value = 91\nvalue = 92\nprint(value)\n')
                command(b'restart 1', b'The saved source changed')
                command(b'p value', b'16\r\n')
                command(b'info checkpoints', b'1  ')

    def test_reload_displays_same_size_edit_with_unchanged_timestamp(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'Sample.py'
            script.write_text('value = 14\nprint(value)\n')
            stamp = script.stat()
            with self.Session(script) as (command, _):
                command(b'b 2', b'Breakpoint 1')
                command(b'c', b'Breakpoint 1 hit')
                command(b'checkpoint', b'Replay checkpoint 1 created')
                script.write_text('value = 76\nprint(value)\n')
                os.utime(script, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                self.assertIn(b'value = 76', command(b'r'))
                command(b'i checkpoints', b'No checkpoints')
                command(b'c', b'Breakpoint 1 hit')
                command(b'p value', b'76\r\n')

    def test_step_stops_at_a_checkpointable_function_line(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'sample.py'
            script.write_text('def helper(value):\n    offset = 2\n    return value + offset\nresult = helper(31)\n')
            with self.Session(script) as (command, _):
                command(b'n')
                self.assertNotIn(b'--Call--', command(b's'))
                command(b'bt', b'#0 helper at ', b'sample.py:2')
                command(b'checkpoint', b'Replay checkpoint 1 created')
                command(b'n')
                command(b'restart 1', b'Restored replay checkpoint 1')
                command(b'p value', b'31\r\n')

    def test_restores_distinct_iterations_at_the_same_conditional_breakpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'ReplayCase'
            root.mkdir()
            script = root / 'SampleCase.py'
            location = str(Path(root.name) / script.name).encode('ascii') + b':4'
            script.write_text('def collect():\n'
                              '    values = []\n'
                              '    for value in range(4):\n'
                              '        values.append(value)\n'
                              '    return values\n'
                              'result = collect()\n'
                              'print(result)\n')
            with self.Session(script) as (command, _):
                command(b'b 4 if value >= 1', b'Breakpoint 1', location)
                command(b'c', b'value >= 1')
                command(b'up')
                command(b'checkpoint', NOTICE, b'innermost script frame')
                command(b'frame 0')
                self.assertNotIn(NOTICE, command(b'checkpoint', b'Replay checkpoint 1 created'))
                command(b'c', b'value >= 1')
                command(b'checkpoint', b'Replay checkpoint 2 created')
                command(b'restart 1', b'Restored replay checkpoint 1')
                command(b'p values', b'[0]\r\n')
                command(b'restart 2', b'Restored replay checkpoint 2')
                command(b'p values', b'[0, 1]\r\n')
                command(b'info breakpoints', b'value >= 1', location)
                command(b'bt', b'#0 collect at ', location)
