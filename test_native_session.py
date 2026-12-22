"""Drive the Python and native prompts against a real C/C++ shared library."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import unittest


PYTHON = 'ipdb>'
NATIVE = '(gdb)'
PROMPT = re.compile(rb'(ipdb>|\(gdb\))\s*$')


def BuildExample(root):
    library = 'filter.dll' if sys.platform == 'win32' else 'filter.so'
    # The opening brace and first assignment share a line so that either
    # an entry-address stop or a symbolic function stop has one source line.
    (root / 'filter.c').write_text(
        'extern int ScaleInCpp(int);\n'
        '#ifdef _WIN32\n'
        '__declspec(dllexport)\n'
        '#endif\n'
        'int FilterSample(int sample) { int shifted = sample + 1;\n'
        '    int output = ScaleInCpp(shifted);\n'
        '    return output;\n'
        '}\n')
    (root / 'scale.cpp').write_text(
        'extern "C" int ScaleInCpp(int x) { int scaled = 2 * x;\n'
        '    return scaled;\n'
        '}\n')
    (root / 'demo.py').write_text(
        'import ctypes, os\n'
        'lib = ctypes.CDLL(os.path.abspath({!r}))\n'
        'result = lib.FilterSample(20)\n'
        'print("RESULT", result)\n'.format(library))
    flags = ['-g', '-O0']
    if sys.platform != 'win32':
        flags.append('-fPIC')
    link = ['-static-libgcc', '-static-libstdc++'] if sys.platform == 'win32' else ['-Wl,-Bsymbolic']
    subprocess.check_call(['gcc'] + flags + ['-c', 'filter.c'], cwd=str(root), timeout=30)
    subprocess.check_call(['g++'] + flags + ['-shared', 'filter.o', 'scale.cpp', '-o', library] + link,
                          cwd=str(root), timeout=30)


def BuildExtension(root):
    include = Path(sysconfig.get_path('include'))
    if not (include / 'Python.h').is_file():
        raise unittest.SkipTest('CPython development headers required')
    (root / 'wrapped.c').write_text(
        '#include <Python.h>\n'
        'static PyObject *NativeDouble(PyObject *self, PyObject *arg) {\n'
        '    long value = PyLong_AsLong(arg);\n'
        '    return PyLong_FromLong(value * 2);\n'
        '}\n'
        'static PyMethodDef methods[]={{"twice",NativeDouble,METH_O,NULL},{NULL,NULL,0,NULL}};\n'
        'static struct PyModuleDef module={PyModuleDef_HEAD_INIT,"wrapped",NULL,-1,methods};\n'
        'PyMODINIT_FUNC PyInit_wrapped(void) { return PyModule_Create(&module); }\n')
    args = ['gcc', '-g', '-O0', '-shared', '-I', str(include), 'wrapped.c']
    if sys.platform == 'win32':
        library = Path(sys.base_prefix) / 'libs' / 'python{}{}.lib'.format(*sys.version_info)
        if not library.is_file():
            raise unittest.SkipTest('CPython import library required')
        args.extend([str(library), '-o', 'wrapped.pyd'])
    else:
        args.extend(['-fPIC', '-o', 'wrapped.so'])
    subprocess.check_call(args, cwd=str(root), timeout=30)
    (root / 'demo.py').write_text(
        'import wrapped\nvalue = wrapped.twice(21)\nprint("PY_RESULT", value)\n')


@unittest.skipUnless(sys.platform == 'win32' or sys.platform.startswith('linux'), 'Windows or Linux required')
@unittest.skipUnless(all(shutil.which(tool) for tool in ('gcc', 'g++', 'gdb')), 'GCC, G++ and GDB required')
class NativeSessionTests(unittest.TestCase):
    @contextmanager
    def Session(self, build=BuildExample, options=()):
        with tempfile.TemporaryDirectory(prefix='ipdb native ') as directory:
            self.root = Path(directory).resolve()
            build(self.root)
            self.state = self.root / 'state.json'
            launcher = Path(__file__).resolve().with_name('portable_ipdb.py')
            env = dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory,
                       IPDB_VIM_STATE=str(self.state), HOME=directory, USERPROFILE=directory)
            process = subprocess.Popen(
                [sys.executable, '-B', '-S', str(launcher), '--plain', '--native'] + list(options) + ['demo.py'],
                cwd=directory, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            chunks = queue.Queue()
            transcript = bytearray()

            def Drain():
                try:
                    while True:
                        data = os.read(process.stdout.fileno(), 8192)
                        if not data:
                            return
                        chunks.put(data)
                finally:
                    chunks.put(b'')

            reader = threading.Thread(target=Drain, daemon=True)
            reader.start()

            def Command(line, prompt=PYTHON):
                if line is not None:
                    transcript.extend(('>> ' + line + '\n').encode())
                    process.stdin.write((line + '\n').encode())
                    process.stdin.flush()
                start = len(transcript)
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    try:
                        data = chunks.get(timeout=max(0, deadline - time.monotonic()))
                    except queue.Empty:
                        break
                    if not data:
                        break
                    transcript.extend(data)
                    match = PROMPT.search(transcript, start)
                    if match:
                        self.assertEqual(match.group(1).decode(), prompt, transcript.decode(errors='replace'))
                        return transcript[start:match.start()].decode(errors='replace')
                self.fail('Missing {} after {!r}\n{}'.format(prompt, line, transcript.decode(errors='replace')))

            try:
                Command(None)
                self.Location('demo.py', 1)
                yield Command
                process.stdin.write(b'q\n')
                process.stdin.flush()
                self.assertEqual(process.wait(timeout=15), 0, transcript.decode(errors='replace'))
            finally:
                process.stdin.close()
                if process.poll() is None:
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                reader.join(2)
                process.stdout.close()

    def Location(self, filename, *lines):
        location = json.loads(self.state.read_text(encoding='utf-8'))
        self.assertEqual(Path(location['file']).resolve(), self.root / filename, location)
        self.assertIn(location['line'], lines, location)

    def test_step_python_c_cpp_and_back_then_restart(self):
        with self.Session() as command:
            command('b 3')
            command('c')
            self.Location('demo.py', 3)
            command('s', NATIVE)
            self.Location('filter.c', 5)
            command('n', NATIVE)
            self.Location('filter.c', 6)
            self.assertRegex(command('p shifted', NATIVE), r'\b21\b')
            command('s', NATIVE)
            self.Location('scale.cpp', 1)
            trace = command('bt', NATIVE)
            self.assertIn('ScaleInCpp', trace)
            self.assertIn('FilterSample', trace)
            command('fin', NATIVE)
            self.Location('filter.c', 6, 7)
            command('c')
            self.Location('demo.py', 4)
            self.assertRegex(command('p result'), r'\b42\b')
            command('r')
            self.Location('demo.py', 1)
            command('c')
            self.Location('demo.py', 3)

    def test_cpp_breakpoint_before_library_load_then_python_breakpoint(self):
        with self.Session() as command:
            command('b scale.cpp:2')
            command('b 4')
            command('c', NATIVE)
            self.Location('scale.cpp', 2)
            self.assertRegex(command('p scaled', NATIVE), r'\b42\b')
            command('c')
            self.Location('demo.py', 4)
            self.assertRegex(command('p result'), r'\b42\b')

    def test_restart_at_native_breakpoint_and_manage_it_from_python(self):
        with self.Session() as command:
            self.assertIn('N1', command('b scale.cpp:2 if x == 21'))
            command('c', NATIVE)
            self.Location('scale.cpp', 2)
            self.assertNotIn('RESULT 42', command('r'))
            self.Location('demo.py', 1)
            command('dis N1')
            self.assertIn('N1 [disabled]', command('i b'))
            command('en N1')
            self.assertIn('N1 [enabled]', command('i b'))
            command('b 4')
            command('c', NATIVE)
            command('c')
            self.Location('demo.py', 4)
            command('d N1')
            self.assertNotIn('N1', command('i b'))

    def test_native_restart_after_step_then_python_next(self):
        with self.Session() as command:
            command('b 3')
            command('c')
            command('s', NATIVE)
            self.assertNotIn('RESULT 42', command('r'))
            self.Location('demo.py', 1)
            command('c')
            self.Location('demo.py', 3)
            command('n')
            self.Location('demo.py', 4)
            self.assertRegex(command('p result'), r'\b42\b')

    def test_extension_with_a_different_c_function_name(self):
        with self.Session(BuildExtension) as command:
            command('n')
            command('s', NATIVE)
            self.Location('wrapped.c', 2, 3)
            self.assertIn('NativeDouble', command('bt', NATIVE))
            command('n', NATIVE)
            self.Location('wrapped.c', 4)
            self.assertRegex(command('p value', NATIVE), r'\b21\b')
            command('fin')
            self.Location('demo.py', 3)
            self.assertRegex(command('p value'), r'\b42\b')

    def test_extension_restart_without_a_python_breakpoint(self):
        with self.Session(BuildExtension) as command:
            command('b wrapped.c:4')
            command('c', NATIVE)
            self.Location('wrapped.c', 4)
            self.assertNotIn('PY_RESULT 42', command('r'))
            self.Location('demo.py', 1)
            command('d N1')
            self.assertIn('No breakpoints', command('i b'))
            command('b 3')
            command('c')
            self.assertEqual(command('p __import__("sys").getprofile() is None').strip(), 'True')

    def test_library_checkpoints_are_independent_and_keep_the_python_caller_paused(self):
        with self.Session(options=['--checkpoint-replay']) as command:
            command('b 3')
            command('b 4')
            command('c')
            self.assertIn('Replay checkpoint 1 created', command('checkpoint'))
            command('b scale.cpp:2 if x == 21')
            command('s', NATIVE)
            command('n', NATIVE)
            self.Location('filter.c', 6)
            self.assertIn('Native checkpoint 1 created', command('checkpoint', NATIVE))
            command('c', NATIVE)
            self.Location('scale.cpp', 2)
            self.assertIn('Native checkpoint 2 created', command('checkpoint', NATIVE))
            for number, filename, line, expression, value in (
                    (1, 'filter.c', 6, 'shifted', 21), (2, 'scale.cpp', 2, 'scaled', 42),
                    (1, 'filter.c', 6, 'shifted', 21)):
                output = command('restart {}'.format(number), NATIVE)
                self.assertIn('Restored native checkpoint {}'.format(number), output)
                self.Location(filename, line)
                self.assertIn('= {}'.format(value), command('p ' + expression, NATIVE))
            saved = command('i checkpoints', NATIVE)
            self.assertIn('FilterSample', saved)
            self.assertIn('ScaleInCpp', saved)
            self.assertNotIn('demo.py', saved)
            deleted = command('d checkpoint 1-3', NATIVE)
            self.assertIn('No native checkpoint 3', deleted)
            self.assertIn('No native checkpoints', command('i checkpoints', NATIVE))
            command('c', NATIVE)
            command('c')
            self.Location('demo.py', 4)
            self.assertEqual(command('p result').strip(), '42')
            self.assertIn('demo.py:3', command('i checkpoints'))
            self.assertIn('Restored replay checkpoint 1', command('restart 1'))
            self.Location('demo.py', 3)
            self.assertIn('N1 [enabled] scale.cpp:2 if x == 21', command('i b'))

    def test_library_changed_source_keeps_stop_and_r_resets_both_counters(self):
        with self.Session(options=['--checkpoint-replay']) as command:
            command('b scale.cpp:2')
            command('checkpoint')
            command('c', NATIVE)
            self.Location('scale.cpp', 2)
            self.assertIn('Native checkpoint 1 created', command('checkpoint', NATIVE))
            path = self.root / 'scale.cpp'
            original = path.read_bytes()
            path.write_bytes(original + b'\n')
            self.assertIn('changed', command('restart 1', NATIVE))
            self.assertIn('= 42', command('p scaled', NATIVE))
            path.write_bytes(original)
            self.assertNotIn('RESULT 42', command('r'))
            self.Location('demo.py', 1)
            self.assertIn('No checkpoints', command('i checkpoints'))
            self.assertIn('Replay checkpoint 1 created', command('checkpoint'))
            command('c', NATIVE)
            self.assertIn('No native checkpoints', command('i checkpoints', NATIVE))
            message = command('checkpoint', NATIVE)
            self.assertIn('Native checkpoint 1 created', message)
            self.assertNotIn('Restoring a native replay checkpoint', message)
            command('r')

    def test_replayed_temporary_library_breakpoint_only_stops_once(self):
        def TwoCalls(root):
            BuildExample(root)
            script = root / 'demo.py'
            script.write_text(script.read_text().replace('print("RESULT", result)',
                'other = lib.FilterSample(22)\nprint(result, other)'))

        with self.Session(TwoCalls, options=['--checkpoint-replay']) as command:
            command('b 5')
            command('tbreak scale.cpp:2')
            command('c', NATIVE)
            command('checkpoint', NATIVE)
            self.assertIn('Restored native checkpoint 1', command('restart 1', NATIVE))
            command('c')
            self.Location('demo.py', 5)
            self.assertNotIn('N1', command('i b'))
            self.assertIn('(42, 46)', command('p (result, other)'))


if __name__ == '__main__':
    unittest.main()
