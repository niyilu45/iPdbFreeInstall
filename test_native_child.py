"""Stepping from Python into a real foreground subprocess."""
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from native_child import CancelChild, ChildSession, StepChild
from native_replay import NewGdb


class DetectionTests(unittest.TestCase):
    def test_only_the_requested_call_is_intercepted(self):
        self.addCleanup(CancelChild)
        original = subprocess.run
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'example.py'
            script.write_text(
                'sp.run(argv, shell=True)\n'
                'sp.run(argv, stdout=sp.PIPE)\n'
                'sp.run(argv, timeout=5)\n'
                'sp.run([sp.run(argv).args[0]])\n'
                'sp.Popen(argv)\n'
                'result = sp.run(BuildArgs())\n')
            frame = SimpleNamespace(f_code=SimpleNamespace(co_filename=str(script)),
                                    f_locals={'sp': subprocess}, f_globals={})
            for line in range(1, 6):
                frame.f_lineno = line
                self.assertFalse(StepChild(None, frame, Path(directory)))
            frame.f_lineno = 6
            self.assertTrue(StepChild(None, frame, Path(directory)))
            wrapper = subprocess.run
            # Another frame using the same API keeps its streams and does not
            # consume the original request. An abandoned request can be cancelled.
            result = subprocess.run([sys.executable, '-c', 'print(42)'], stdout=subprocess.PIPE, timeout=10)
            self.assertEqual(result.stdout.strip(), b'42')
            self.assertIs(subprocess.run, wrapper)
            CancelChild()
            self.assertIs(subprocess.run, original)


@unittest.skipUnless(sys.platform == 'win32' or sys.platform.startswith('linux'), 'Windows or Linux required')
@unittest.skipUnless(shutil.which('gcc') and shutil.which('gdb'), 'GCC and GDB required')
class NativeChildTests(unittest.TestCase):
    def RunCommands(self, commands, mixed=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'data').mkdir()
            (root / 'data' / 'marker').write_text('test')
            (root / 'worker.c').write_text(
                '#include <stdio.h>\n'
                'int main(int argc, char **argv)\n'
                '{\n'
                '    FILE *file = fopen("marker", "r");\n'
                '    int found = file != NULL;\n'
                '    if (file) fclose(file);\n'
                '    printf("CHILD=%d %d <%s><%s><%s><%s>\\n", found, argc, argv[1], argv[2], argv[3], argv[4]);\n'
                '    return 19;\n'
                '}\n')
            name = 'worker test.exe' if sys.platform == 'win32' else 'worker test'
            subprocess.check_call(['gcc', '-g', '-O0', 'worker.c', '-o', name], cwd=directory, timeout=30)
            args = [str(root / name), 'two words', 'a&b', '', 'C:\\tests\\input']
            (root / 'entry.py').write_text(
                'import subprocess\n'
                'args = {!r}\n'
                'original = subprocess.run\n'
                'result = subprocess.run(args, cwd="data")\n'
                'print("RUN", result.returncode, result.args == args, original is subprocess.run)\n'
                'status = subprocess.call(args, cwd="data")\n'
                'print("CALL", status)\n'
                'try:\n'
                '    subprocess.check_call(args, cwd="data")\n'
                'except subprocess.CalledProcessError as error:\n'
                '    print("CHECK", error.returncode, error.cmd == args)\n'.format(args))
            launcher = Path(__file__).resolve().with_name('portable_ipdb.py')
            env = dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory, HOME=directory,
                       USERPROFILE=directory, IPDB_VIM_STATE=str(root / 'state.json'))
            command = [sys.executable, '-B', '-S', str(launcher), '--plain', '--native']
            if mixed:
                command.append('--checkpoint-replay')
                (root / 'entry.py').write_text(
                    'import subprocess\n'
                    'args = {!r}\n'
                    'print("PYTHON BEFORE")\n'
                    'result = subprocess.run(args, cwd="data")\n'
                    'print("RUN", result.returncode)\n'.format(args))
            result = subprocess.run(command + ['entry.py'],
                                    input=commands, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    universal_newlines=True, cwd=directory, env=env, timeout=45)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertNotIn('Traceback', result.stdout)
            return result.stdout

    def test_exit_code_argv_cwd_stdout_and_restored_calls(self):
        text = self.RunCommands('b 4\nb 6\nb 9\nc\ns\nn\np argc\nbt\nc\np result.returncode\n'
                                'c\ns\nc\nc\ns\nc\nc\nq\n')
        self.assertIn('worker.c:5', text)
        self.assertIn('main', text)
        self.assertEqual(text.count('CHILD=1 5 <two words><a&b><><C:\\tests\\input>'), 3, text)
        self.assertIn('RUN 19 True True', text)
        self.assertIn('CALL 19', text)
        self.assertIn('CHECK 19 True', text)

    def test_one_shot_child_breakpoint_and_restart_from_main(self):
        text = self.RunCommands('b 4\ntbreak worker.c:7\nc\ns\nc\np found\nc\n'
                                'r\nc\ns\nc\np result.returncode\nr\nc\ns\nr\nc\ns\nq\n')
        self.assertEqual(text.count('Native breakpoint N1 hit'), 1, text)
        self.assertEqual(text.count('CHILD=1'), 2, text)
        self.assertEqual(text.count('Reloading saved project source'), 3, text)

    def test_independent_python_and_child_checkpoints(self):
        text = self.RunCommands(
            'b 4\nb 5\nc\ncheckpoint\ns\ncheckpoint\nn\nn\ncheckpoint\n'
            'restart 1\nrestart 2\np found\ndelete checkpoint 1-3\ni checkpoints\nc\n'
            'i checkpoints\nrestart 1\ns\ncheckpoint\nc\nc\nq\n', mixed=True)
        self.assertEqual(text.count('PYTHON BEFORE'), 1, text)
        self.assertEqual(text.count('Native checkpoint 1 created'), 2, text)
        self.assertEqual(text.count('Restoring a native replay checkpoint'), 1, text)
        self.assertIn('Restored native checkpoint 1', text)
        self.assertIn('Restored native checkpoint 2', text)
        self.assertIn('No native checkpoint 3', text)
        self.assertIn('No native checkpoints', text)
        self.assertIn('Restored replay checkpoint 1', text)
        self.assertEqual(text.count('CHILD=1'), 2, text)
        self.assertIn('RUN 19', text)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows native replay guard')
    def test_windows_replay_requires_explicit_opt_in(self):
        text = self.RunCommands('b 4\nc\ns\ncheckpoint\nc\nq\n')
        self.assertIn('require --native --checkpoint-replay', text)
        self.assertEqual(text.count('CHILD=1'), 1, text)

    def Loop(self, commands, replay=True):
        with tempfile.TemporaryDirectory(prefix='ipdb loop ') as directory:
            root = Path(directory)
            source = root / 'loop.c'
            source.write_text(
                '#include <stdio.h>\n'
                'int main(void) {\n'
                '    int v = 1;\n'
                '    for (int i = 0; i < 3; ++i) {\n'
                '        v += 3;\n'
                '        printf("VALUE=%d\\n", v); fflush(stdout);\n'
                '    }\n'
                '    return v;\n'
                '}\n')
            subprocess.check_call(['gcc', '-g', '-O0', 'loop.c', '-o', 'loop.exe'], cwd=directory, timeout=30)
            if replay:
                (root / 'replay-enabled').touch()
            lines = iter(commands.splitlines())

            def Command(prompt):
                line = next(lines)
                if line == 'edit':
                    source.write_text(source.read_text() + '\n')
                    line = next(lines)
                return line

            session = NewGdb(ChildSession, root, directory)
            output, transcript = bytearray(), StringIO()
            try:
                session.Prepare(root / 'loop.exe', [], directory)
                session.mi.output = output.extend
                with mock.patch('native_debug.ReadCommand', Command), redirect_stdout(transcript):
                    self.assertEqual(session.Execute(), 10, transcript.getvalue())
            finally:
                session.Close()
            return transcript.getvalue(), output

    def test_replay_same_line_across_iterations_preserving_breakpoint_edits(self):
        text, output = self.Loop(
            'b loop.c:5\nc\ncheckpoint\nc\ncheckpoint\nc\np i\n'
            'd 2\nb loop.c:6 if i == 2\nrestart 1\np i\nrestart 2\np i\n'
            'checkpoint\nrestart 1\nrestart 3\nc\np i\nc\n')
        self.assertEqual(text.count('Restored native checkpoint 1'), 2, text)
        self.assertIn('Restored native checkpoint 3', text)
        self.assertIn('Native breakpoint N3 hit', text)
        self.assertRegex(text, r'\$1 = 0\b')
        self.assertRegex(text, r'\$1 = 1\b')
        # The user revisits the second iteration. Preparation in the candidate
        # process must not repeat the first iteration's output on the terminal.
        self.assertEqual(output.splitlines(), [b'VALUE=4', b'VALUE=7', b'VALUE=7', b'VALUE=10'])

    def test_consumed_temporary_breakpoint_stays_deleted(self):
        text, _ = self.Loop('checkpoint\ntbreak loop.c:5\nc\nrestart 1\ni b\nc\n')
        self.assertIn('Restored native checkpoint 1', text)
        self.assertEqual(text.count('Native breakpoint N2 hit'), 1, text)

    def test_bad_replay_and_source_edit_preserve_the_current_child(self):
        text, _ = self.Loop(
            'b loop.c:5\nc\np v = 7\ncheckpoint\np v = 1\nn\nrestart 1\np v\n'
            'edit\nrestart 1\np v\nd 2\nc\n')
        self.assertIn('different stack frames or scalar values', text)
        self.assertIn('source changed', text)
        self.assertEqual(text.count(' = 4'), 2, text)
        self.assertNotIn('Restored native checkpoint', text)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux GDB required')
    def test_native_process_checkpoint_is_reusable(self):
        text, _ = self.Loop(
            'b loop.c:5\nc\ncheckpoint\nc\ncheckpoint\nrestart 1\np i\n'
            'restart 2\np i\nrestart 1\np i\nd checkpoint 1-2\nd 2\nc\n', replay=False)
        self.assertEqual(text.count('Restored native checkpoint 1'), 2, text)
        self.assertEqual(text.count(' = 0'), 2, text)
        self.assertIn(' = 1', text)


if __name__ == '__main__':
    unittest.main()
