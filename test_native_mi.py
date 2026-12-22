"""GDB/MI parser, transport and optional real debugger integration tests."""
from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from native_mi import Parse, Quote, Transport


@contextmanager
def Session(arguments, cwd=None):
    process = subprocess.Popen(arguments, cwd=cwd, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        yield Transport(process)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        process.stdin.close()
        process.stdout.close()


class ParserTests(unittest.TestCase):
    def test_nested_fields_and_named_lists(self):
        kind, fields = Parse('17^done,stack=[frame={level="0",args=[{name="x",value="19"}]},'
                             'frame={level="1",args=[]}],ids=["i1","i2"]\r\n')
        self.assertEqual(kind, '^done')
        self.assertEqual(fields['stack'][0]['frame']['args'], [{'name': 'x', 'value': '19'}])
        self.assertEqual(fields['stack'][1]['frame'], {'level': '1', 'args': []})
        self.assertEqual(fields['ids'], ['i1', 'i2'])
        self.assertEqual(Parse('5*stopped,reason="exited-normally"'),
                         ('*stopped', {'reason': 'exited-normally'}))
        self.assertEqual(Parse('=library-loaded,id="a.dll"'), ('=library-loaded', {'id': 'a.dll'}))
        self.assertEqual(Parse('42^done'), ('^done', {}))

    def test_legacy_cpp_breakpoint_locations(self):
        value = 'bkpt={number="1",addr="<MULTIPLE>"},{number="1.1"},{number="1.2"}'
        _, fields = Parse('3^done,' + value)
        self.assertEqual(fields['bkpt']['number'], '1')
        self.assertEqual(fields['bkpt']['locations'], [{'number': '1.1'}, {'number': '1.2'}])
        _, table = Parse('4^done,BreakpointTable={body=[' + value + ']}')
        self.assertEqual(table['BreakpointTable']['body'], [fields])

    def test_stream_escapes_and_argument_quoting(self):
        for prefix in '~@&':
            value = 'C:\\build dir\\test.cpp "\u03c0"\t\n\r\0'
            quoted = Quote(value)
            self.assertNotIn('\n', quoted)
            self.assertEqual(Parse(prefix + quoted), (prefix, value))
        self.assertEqual(Parse(r'~"a\303\251 \317\200 \xC3\xA9\n"'), ('~', 'a\u00e9 \u03c0 \u00e9\n'))

    def test_unrecognized_lines_are_preserved(self):
        for raw in ('(gdb) ', 'startup message', '1^done,bkpt={', '^done,value="truncated',
                    '=thread-created,missing', '~"abc" trailing', '*stopped,frame={x=[{}'):
            self.assertEqual(Parse(raw), ('', raw))


class TransportTests(unittest.TestCase):
    def test_target_bytes_and_unterminated_output_before_records(self):
        fixture = r'''
import sys
assert input() == "1-exec-run"
sys.stdout.buffer.write(
    b'1^running\n(gdb) \r\nhello\n@"\\377\\000\\n"\r\n'
    b'no new line 42~"thread exited\\n"\r\n'
    b'19=thread-group-exited,id="i1"\r\n'
    b'end*stopped,reason="exited-normally"\n')
'''
        with Session([sys.executable, '-B', '-S', '-u', '-c', fixture]) as mi:
            output = []
            mi.output = output.append
            self.assertEqual(mi.Command('-exec-run')[0], '^running')
            self.assertEqual(mi.Wait(3)['reason'], 'exited-normally')
            self.assertEqual(b''.join(output), b'hello\n\xff\x00\nno new line 4219end')

    def test_early_and_late_stops_only_console_and_eof(self):
        fixture = r'''
import sys
assert input() == "1-exec-next"
print('*stopped,reason="first"')
print('~"one\\n"')
print('@"target output"')
print('&"diagnostics"')
print('~"two"')
print('8^error,msg="wrong token"')
print('1^running')
print('*stopped,reason="second"')
assert input() == "2-fail"
print('2^error,msg="bad"')
'''
        with Session([sys.executable, '-B', '-S', '-u', '-c', fixture]) as mi:
            self.assertEqual(mi.Command('-exec-next'), ('^running', {}, 'one\ntwo'))
            self.assertEqual(mi.Wait(0), {'reason': 'first'})
            self.assertEqual(mi.Wait(3), {'reason': 'second'})
            self.assertEqual(mi.Command('-fail'), ('^error', {'msg': 'bad'}, ''))
            with self.assertRaises(EOFError):
                mi.Wait(3)
            with self.assertRaises(EOFError):
                mi.Command('-exec-continue')

    def test_blocked_input_and_wait_timeouts(self):
        with Session([sys.executable, '-B', '-S', '-c', 'import time; time.sleep(10)']) as mi:
            with self.assertRaises(ValueError):
                mi.Command('-one\n-two')
            with self.assertRaises(TimeoutError):
                mi.Wait(0.01)
            with self.assertRaises(TimeoutError):
                mi.Command('-test ' + 'x' * 1048576, timeout=0.1)

    @unittest.skipUnless(shutil.which('gdb') and shutil.which('gcc'), 'GDB and GCC required')
    def test_real_gdb_breakpoint_evaluate_step_and_exit(self):
        with tempfile.TemporaryDirectory(prefix='ipdb mi ') as directory:
            root = Path(directory)
            source = root / 'helper.c'
            source.write_text('#include <stdio.h>\nint main(void)\n{\n    int x = 19;\n'
                              '    int y = x + 2;\n    printf("value=%d", y);\n'
                              '    return y - 21;\n}\n')
            binary = root / 'sample program.exe'
            subprocess.check_call(['gcc', '-g', '-O0', str(source), '-o', str(binary)],
                                  cwd=directory, timeout=20)
            with Session(['gdb', '--interpreter=mi2', '-nx', '-q'], directory) as mi:
                self.assertEqual(mi.Command('-file-exec-and-symbols ' + Quote(str(binary)))[0], '^done')
                self.assertEqual(mi.Command('-break-insert ' + Quote('helper.c:5'))[0], '^done')
                output = []
                mi.output = output.append
                self.assertEqual(mi.Command('-exec-run')[0], '^running')
                stop = mi.Wait(10)
                self.assertEqual(stop['reason'], 'breakpoint-hit')
                self.assertEqual(stop['frame']['line'], '5')
                self.assertEqual(mi.Command('-data-evaluate-expression x')[1]['value'], '19')
                self.assertEqual(mi.Command('-exec-next')[0], '^running')
                self.assertEqual(mi.Wait(10)['frame']['line'], '6')
                self.assertEqual(mi.Command('-exec-continue')[0], '^running')
                self.assertEqual(mi.Wait(10)['reason'], 'exited-normally')
                self.assertEqual(b''.join(output), b'value=21')
                self.assertEqual(mi.Command('-gdb-exit')[0], '^exit')


if __name__ == '__main__':
    unittest.main()
