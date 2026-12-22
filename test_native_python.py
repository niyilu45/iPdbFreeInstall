"""Python replay isolates recorded native outcomes from the live C debugger."""
import os
import shutil
import subprocess
import sys
import unittest

from replay_state import MixedReplay, ValidateSource
import test_native_session as sessions


OPTIONS = ['--checkpoint-replay']


class ReplayValidationTests(unittest.TestCase):
    def test_replay_requires_explicit_mixed_mode_and_scalar_calls(self):
        script = (b'import ctypes, os\n'
                  b'lib = ctypes.CDLL(os.path.abspath("filter.dll"))\n'
                  b'lib.Filter.argtypes = [ctypes.c_int]\n'
                  b'lib.Filter.restype = ctypes.c_double\n')
        with self.assertRaises(ValueError):
            ValidateSource('sample.py', script)
        ValidateSource('sample.py', script + b'result = lib.Filter(1)\n', mixed=True)
        for statement in (
                'import sys', 'import os as x', 'from ctypes import CDLL',
                'ctypes.CDLL(None)', 'lib.Filter(None)', 'cb = lib.Filter',
                'lib.Filter.argtypes = [ctypes.c_void_p]', 'lib.Filter.restype = ctypes.py_object',
                'lib.Filter.errcheck = print', 'lib["Filter"](4)', 'lib.Filter(*[1])',
                'os.system("echo test")', 'open("file")', 'ctypes.memmove(0, 0, 0)',
                'import subprocess\nsubprocess.run(["value"], shell=True)',
                'import subprocess\nsubprocess.run(["value"], stdout=1)'):
            with self.subTest(statement=statement), self.assertRaises(ValueError):
                ValidateSource('sample.py', script + statement.encode('ascii'), mixed=True)

    def test_unsupported_dynamic_values_do_not_invoke_export(self):
        state = MixedReplay(None)
        for value in (None, b'hello', ['array'], 'text'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                state.Bind(2, 'lib.Filter', None, value)

    def test_recorded_results_match_arguments_and_preserve_double_bits(self):
        original = MixedReplay(None)
        original.Bind(2, 'lib.Filter', None, -0.0)
        original.Outcome(1.125)
        candidate = MixedReplay(original.calls)
        with self.assertRaisesRegex(ValueError, 'arguments changed'):
            candidate.Bind(2, 'lib.Filter', None, 0.0)
        invoke = candidate.Bind(2, 'lib.Filter', None, -0.0)
        self.assertEqual(candidate.Outcome(invoke(-0.0)), 1.125)
        candidate.Activate()


def BuildProcess(root):
    name = 'sample.exe' if sys.platform == 'win32' else 'sample'
    (root / 'sample.c').write_text(
        '#include <stdio.h>\n'
        'int main(int argc, char **argv) {\n'
        '    printf("CHILD %d\\n", argc);\n'
        '    return 19;\n'
        '}\n')
    subprocess.check_call(['gcc', '-g', '-O0', 'sample.c', '-o', name], cwd=str(root), timeout=30)
    (root / 'demo.py').write_text(
        'import subprocess\n'
        'args = {!r}\n'
        'result = subprocess.run(args=args, cwd=".")\n'
        'status = result.returncode\n'
        'print(status)\n'.format([str(root / name), 'argument']))


@unittest.skipUnless(sys.platform == 'win32' or sys.platform.startswith('linux'), 'Windows or Linux required')
@unittest.skipUnless(all(shutil.which(tool) for tool in ('gcc', 'g++', 'gdb')), 'GCC, G++ and GDB required')
class NativePythonTests(unittest.TestCase):
    def test_two_python_checkpoints_keep_live_native_breakpoints(self):
        fixture = sessions.NativeSessionTests()
        with fixture.Session(options=OPTIONS) as command:
            command('b 3')
            command('c')
            self.assertIn('Replay checkpoint 1 created', command('checkpoint'))
            command('b scale.cpp:2')
            command('s', sessions.NATIVE)
            fixture.Location('filter.c', 5)
            command('c', sessions.NATIVE)
            fixture.Location('scale.cpp', 2)
            command('c')
            fixture.Location('demo.py', 4)
            self.assertIn('Replay checkpoint 2 created', command('checkpoint'))
            command('dis N1')
            self.assertIn('Restored replay checkpoint 1', command('restart 1'))
            fixture.Location('demo.py', 3)
            self.assertIn('N1 [disabled]', command('i b'))
            command('en N1')
            self.assertIn('Restored replay checkpoint 2', command('restart 2'))
            fixture.Location('demo.py', 4)
            self.assertIn('N1 [enabled]', command('i b'))
            self.assertEqual(command('p result').strip(), '42')
            self.assertIn('1  ', command('i checkpoints'))
            command('r')
            self.assertIn('No checkpoints', command('i checkpoints'))
            self.assertIn('Replay checkpoint 1 created', command('checkpoint'))

    def test_subprocess_output_once_and_changed_binary_keeps_original_session(self):
        fixture = sessions.NativeSessionTests()
        with fixture.Session(BuildProcess, options=OPTIONS) as command:
            command('b 3')
            command('c')
            command('s', sessions.NATIVE)
            self.assertIn('CHILD 2', command('c'))
            fixture.Location('demo.py', 4)
            self.assertIn('Replay checkpoint 1 created', command('checkpoint'))
            command('n')
            text = command('restart 1')
            self.assertIn('Restored replay checkpoint 1', text)
            self.assertNotIn('CHILD 2', text)
            self.assertEqual(command('p result.returncode').strip(), '19')
            command('n')
            executable = fixture.root / ('sample.exe' if os.name == 'nt' else 'sample')
            with executable.open('ab') as stream:
                stream.write(b'\0')
            self.assertIn('arguments changed', command('restart 1'))
            self.assertEqual(command('p status').strip(), '19')
            self.assertIn('1  ', command('i checkpoints'))


if __name__ == '__main__':
    unittest.main()
