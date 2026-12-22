"""Check that continue optimization preserves debugger stop semantics."""
import inspect
import io
from pathlib import Path
import sys
import tempfile
import unittest
import portable_ipdb
from IPython.core.debugger import Pdb


def Workload():
    total = 0
    for number in range(10):
        total += number
    return total


class Runner(Pdb):
    def __init__(self, step=False):
        super().__init__(stdout=io.StringIO())
        self.stops = []
        self.step_once = step
        self.traces = []

    def user_line(self, frame):
        self.stops.append((frame.f_lineno, frame.f_locals.get('number')))
        if self.step_once:
            self.step_once = False
            self.set_next(frame)
        else:
            self.set_continue()
            self.traces.append(sys.gettrace())


class SpeedTests(unittest.TestCase):
    def test_disabled_breakpoints_do_not_keep_tracing(self):
        debugger = Runner()
        self.addCleanup(debugger.clear_all_breaks)
        line = inspect.getsourcelines(Workload)[1] + 3
        debugger.set_break(__file__, line)
        entry = debugger.get_breaks(__file__, line)[0]
        entry.disable()
        debugger._portable_displays = {1: {'enabled': True, 'expression': 'total'}}
        self.assertEqual(debugger.runcall(Workload), 45)
        self.assertEqual(debugger.traces, [None])
        self.assertIn(entry, debugger.get_breaks(__file__, line))
        entry.enable()
        debugger.stops = []
        self.assertEqual(debugger.runcall(Workload), 45)
        self.assertGreater(len(debugger.stops), 1)

    def test_deleted_breakpoints_do_not_keep_tracing(self):
        debugger = Runner()
        line = inspect.getsourcelines(Workload)[1] + 3
        debugger.set_break(__file__, line)
        debugger.clear_all_breaks()
        self.assertEqual(debugger.runcall(Workload), 45)
        self.assertEqual(debugger.traces, [None])

    def test_conditional_breakpoint(self):
        debugger = Runner()
        self.addCleanup(debugger.clear_all_breaks)
        line = inspect.getsourcelines(Workload)[1] + 3
        self.assertIsNone(debugger.set_break(__file__, line, cond='number == 4'))
        self.assertEqual(debugger.runcall(Workload), 45)
        self.assertEqual(debugger.stops[1:], [(line, 4)])

    def test_temporary_breakpoint_and_ignore_count(self):
        debugger = Runner()
        self.addCleanup(debugger.clear_all_breaks)
        line = inspect.getsourcelines(Workload)[1] + 3
        debugger.set_break(__file__, line, temporary=True)
        debugger.get_breaks(__file__, line)[0].ignore = 2
        self.assertEqual(debugger.runcall(Workload), 45)
        self.assertEqual(debugger.stops[1:], [(line, 2)])
        self.assertFalse(debugger.get_breaks(__file__, line))

    def test_next_and_continue_without_breakpoints(self):
        debugger = Runner(step=True)
        self.assertEqual(debugger.runcall(Workload), 45)
        self.assertEqual(len(debugger.stops), 2)
        self.assertEqual(debugger.stops[1][0], debugger.stops[0][0] + 1)
        self.assertEqual(debugger.traces, [None])


class NextTests(unittest.TestCase):
    def Debug(self, source, *commands):
        from reload_code import DebuggerInterrupts

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'loop.py'
            path.write_text(source)
            output = io.StringIO()
            debugger = Pdb(stdin=io.StringIO(), stdout=output)
            debugger.use_rawinput = False
            debugger.cmdqueue = list(commands) + ['q']
            try:
                with DebuggerInterrupts(debugger):
                    debugger.run(compile(source, str(path), 'exec'), {})
                return output.getvalue()
            finally:
                debugger.clear_all_breaks()

    def test_next_skips_repeated_line_even_from_a_breakpoint(self):
        source = ('total = 0\n'
                  'for i in range(5): total += i\n'
                  'result = total * 2\n'
                  'print(result)\n')
        for commands in (['n', 'n'], ['b 2', 'c', 'next'], ['n 2']):
            with self.subTest(commands=commands):
                text = self.Debug(source, *commands, 'bt', 'p total')
                self.assertIn('loop.py:3', text)
                self.assertRegex(text, r'(?m)^10\s*$')
        text = self.Debug(source, 'n', 'n 2', 'p result')
        self.assertRegex(text, r'(?m)^20\s*$')

    def test_step_and_conditional_breakpoints_still_stop_inside_the_loop(self):
        source = 'total = 0\nfor i in range(5): total += i\nprint(total)\n'
        text = self.Debug(source, 'n', 's', 'p (i, total)', 'n', 'p total')
        self.assertIn('(0, 0)', text)
        self.assertRegex(text, r'(?m)^10\s*$')
        text = self.Debug(source, 'n', 'b 2 if i == 2', 'n', 'p (i, total)', 'n', 'p total')
        self.assertIn('condition: i == 2', text)
        self.assertIn('(2, 3)', text)
        self.assertRegex(text, r'(?m)^10\s*$')

    def test_same_line_condition_is_not_hidden_by_an_ordinary_breakpoint(self):
        source = 'total = 0\nfor i in range(5): total += i\nprint(total)\n'
        text = self.Debug(source, 'b 2', 'c', 'tbreak 2 if i == 2', 'n', 'p (i, total)',
                          'c', 'p (i, total)', 'n', 'p total')
        self.assertIn('condition: i == 2', text)
        self.assertIn('(2, 3)', text)
        self.assertIn('(3, 6)', text)
        self.assertRegex(text, r'(?m)^10\s*$')

    def test_next_keeps_multiline_body_and_outer_loop_back_edge(self):
        source = ('total = 0\n'
                  'for outer in range(2):\n'
                  '    for inner in range(4): total += inner\n'
                  'print(total)\n')
        text = self.Debug(source, 'n', 'bt', 'n', 'bt', 'p total', 'n', 'bt', 'p (outer, total)')
        self.assertIn('loop.py:3', text)
        self.assertEqual(text.count('loop.py:2'), 2, text)
        self.assertIn('(0, 6)', text)

    def test_interrupt_cancels_counted_next_inside_the_loop(self):
        # Invoke the actual installed handler without signaling the test runner.
        source = ('import signal, sys\n'
                  'for i in range(8): i == 2 and signal.getsignal(signal.SIGINT)(signal.SIGINT, sys._getframe())\n'
                  'result = i\n'
                  'print(result)\n')
        text = self.Debug(source, 'n', 'n 3', 'p i', 'n', 'p i')
        self.assertRegex(text, r'(?m)^2\s*$')
        self.assertRegex(text, r'(?m)^7\s*$')

    def test_breakpoint_in_called_function_and_loop_exception(self):
        source = ('def Calculate(i):\n'
                  '    return 10 // (2 - i)\n'
                  'for i in range(4): value = Calculate(i)\n'
                  'print(value)\n')
        text = self.Debug(source, 'b 2 if i == 1', 'n', 'n', 'bt', 'p i')
        self.assertIn('condition: i == 1', text)
        self.assertIn('* #0 Calculate at ', text)
        text = self.Debug(source, 'n', 'n', 'p i')
        self.assertIn('ZeroDivisionError', text)
        self.assertRegex(text, r'(?m)^2\s*$')

    def test_empty_loop_comprehension_and_function_return(self):
        text = self.Debug('for i in []: pass\nvalues = [i for i in range(4)]\nprint(values)\n',
                          'n', 'n', 'bt', 'p values')
        self.assertIn('loop.py:3', text)
        self.assertRegex(text, r'(?m)^\[0, 1, 2, 3\]\s*$')
        text = self.Debug('def Run():\n    for i in range(4): pass\nRun()\n',
                          'n', 's', 'n', 'p i')
        self.assertIn('--Return--', text)
        self.assertRegex(text, r'(?m)^3\s*$')


if __name__ == '__main__':
    unittest.main()
