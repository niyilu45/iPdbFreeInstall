"""Variable plots, Matplotlib main-thread events and nonblocking show."""
import importlib.util
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock
from plot_events import GuiPrompt, OpenPlot, PatchPyplot, PlotData, SavePlot


def ReadPlot(path):
    content = path.read_text(encoding='utf-8')
    return json.loads(content.split('<script id="data" type="application/json">', 1)[1].split('</script>', 1)[0])


class VariablePlotTests(unittest.TestCase):
    def test_plot_expressions_and_overlay(self):
        frame = sys._getframe()
        a, b = (1, 2, -1), [3, None, float('nan')]
        self.assertEqual(PlotData(frame, 'a[1:]')['rows'], [[2, -1]])
        self.assertEqual(PlotData(frame, '(1, 2, 3)')['rows'], [[1, 2, 3]])
        self.assertEqual(PlotData(frame, 'max(a[1], a[2])')['rows'], [[2]])
        data = PlotData(frame, 'range(3), [a, b]')
        self.assertEqual(data['names'], ['a', 'b'])
        self.assertEqual(data['rows'], [[1, 2, -1], [3, None, None]])
        self.assertEqual(data['x'], [0, 1, 2])
        self.assertEqual(data['xLabel'], 'range(3)')
        self.assertEqual(a, (1, 2, -1))

    def test_numeric_arrays_do_not_require_numpy_in_the_debugger(self):
        calls = []
        def Signal():
            calls.append(1)
            return types.SimpleNamespace(tolist=lambda: [[1, 2], [3, 4]])
        data = PlotData(sys._getframe(), 'Signal()')
        self.assertEqual(data['rows'], [[1, 2], [3, 4]])
        self.assertEqual(calls, [1])
        self.assertEqual(data['names'], ['Row 0', 'Row 1'])
        self.assertIsNone(data['x'])

    @unittest.skipUnless(importlib.util.find_spec('numpy'), 'NumPy required')
    def test_numpy_matrix_and_slice(self):
        import numpy as np
        samples = np.arange(6).reshape(2, 3)
        frame = sys._getframe()
        self.assertEqual(PlotData(frame, 'samples')['rows'], [[0, 1, 2], [3, 4, 5]])
        self.assertEqual(PlotData(frame, 'samples[:, 1]')['rows'], [[1, 4]])
        self.assertEqual(PlotData(frame, 'samples[0, :], samples[1, :]')['x'], [0, 1, 2])

    def test_rejects_invalid_data(self):
        for expression in ('[]', '[1], [2, 3]', '[[1], [2, 3]]', '[[[1]]]', '"name"',
                           '[None]', '[float("inf")]', '[float("nan")], [1]', '1, 2, 3'):
            with self.subTest(expression=expression), self.assertRaises(ValueError):
                PlotData(sys._getframe(), expression)

    def test_standalone_html_and_independent_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            data = PlotData(sys._getframe(), 'len("</script>")')
            one = SavePlot(data, directory)
            two = SavePlot(data, directory)
            self.assertNotEqual(one, two)
            self.assertEqual(one.parent, Path(directory) / 'ipdCache')
            self.assertEqual(ReadPlot(one), data)
            self.assertIn(r'\u003c/script>', one.read_text(encoding='utf-8'))

    def test_browser_only_opens_for_interactive_sessions(self):
        with mock.patch('plot_events.sys.platform', 'win32'), mock.patch('os.startfile', create=True) as start, \
                mock.patch('sys.stdin.isatty', return_value=True) as tty, mock.patch.dict(os.environ, {'IPDB_PLOT_OPEN': '1'}):
            OpenPlot('one.html')
            tty.return_value = False
            OpenPlot('two.html')
            tty.return_value = True
            os.environ['IPDB_PLOT_OPEN'] = '0'
            OpenPlot('three.html')
            start.assert_called_once_with('one.html')

    def test_plain_command_uses_selected_frame_and_keeps_debugger_paused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'waveform.py'
            script.write_text('def Sample():\n    signal = [7, 8]\n    return signal\n'
                              'signal = [2, 3]\nt = [0, 0.5]\nSample()\n')
            launcher = Path(__file__).resolve().with_name('portable_ipdb.py')
            commands = ['b 3', 'c', 'plot', 'plot missing_name', 'plot []', 'plot t signal',
                        'p signal', 'up', 'pl signal', 'p signal', 'q', '']
            result = subprocess.run([sys.executable, '-B', str(launcher), '--plain', str(script)],
                cwd=directory, input='\n'.join(commands), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                universal_newlines=True, timeout=30, env=dict(os.environ, IPYTHONDIR=directory, IPY_TEST_SIMPLE_PROMPT='1'))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('Usage: plot', result.stdout)
            self.assertIn('NameError', result.stdout)
            self.assertIn('no samples', result.stdout)
            self.assertIn('[7, 8]', result.stdout)
            self.assertIn('[2, 3]', result.stdout)
            self.assertEqual(result.stdout.count('Plot saved to'), 2, result.stdout)
            plots = sorted((ReadPlot(p) for p in (root / 'ipdCache').glob('plot-*.html')), key=lambda p: p['source'])
            self.assertEqual([p['rows'] for p in plots], [[[7, 8]], [[2, 3]]])
            self.assertEqual([p['x'] for p in plots], [[0, .5], None])


class PlotTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec('matplotlib'), 'Matplotlib required')
    def test_agg_save_and_restart_close_old_figures(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'plot.py'
            script.write_text('import matplotlib\nmatplotlib.use("Agg")\nimport matplotlib.pyplot as plt\nplt.plot([0, 1])\nplt.savefig({!r})\npaused = 1\n'.format(str(root / 'plot.png')))
            commands = ['b 6', 'c', 'r', '!print("OLD_FIGURES", __import__("matplotlib.pyplot", fromlist=["get_fignums"]).get_fignums())', 'q', '']
            result = subprocess.run([sys.executable, '-B', str(Path(__file__).with_name('portable_ipdb.py')), '--plain', str(script)],
                input='\n'.join(commands), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                timeout=30, env=dict(os.environ, IPYTHONDIR=directory, MPLCONFIGDIR=directory, IPY_TEST_SIMPLE_PROMPT='1'))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('OLD_FIGURES []', result.stdout)
            self.assertTrue((root / 'plot.png').exists())

    @unittest.skipUnless(sys.platform == 'win32' and importlib.util.find_spec('matplotlib'), 'Windows Matplotlib required')
    def test_windows_tk_events_at_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script, marker, ready = root / 'plot.py', root / 'events', root / 'ready'
            lines = ['import matplotlib', 'matplotlib.use("TkAgg")', 'import matplotlib.pyplot as plt',
                     'import threading', 'fig, ax = plt.subplots()', 'ax.plot([0, 1], [1, 0])',
                     'def Tick():',
                     '    with open({!r}, "a") as stream: stream.write(str(threading.current_thread() is threading.main_thread()) + "\\n")'.format(str(marker)),
                     '    if __import__("os").path.exists({!r}):'.format(str(root / 'close-request')),
                     '        plt.close(fig)',
                     '        open({!r}, "w").write("closed")'.format(str(root / 'closed')),
                     'timer = fig.canvas.new_timer(interval=100)', 'timer.add_callback(Tick)', 'timer.start()',
                     'plt.show()', 'open({!r}, "w").write("ready")'.format(str(ready)),
                     'paused = 1', 'plt.close("all")', 'print("PLOT_DONE")']
            script.write_text('\n'.join(lines) + '\n')
            log = (root / 'output.log').open('w')
            process = subprocess.Popen([sys.executable, '-B', str(Path(__file__).with_name('portable_ipdb.py')), '--plain', str(script)],
                stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, universal_newlines=True,
                env=dict(os.environ, IPYTHONDIR=directory, IPY_TEST_SIMPLE_PROMPT='1'))
            try:
                process.stdin.write('b {}\nc\n'.format(lines.index('paused = 1') + 1)); process.stdin.flush()
                deadline = time.monotonic() + 20
                while not ready.exists() and time.monotonic() < deadline and process.poll() is None:
                    time.sleep(0.05)
                self.assertTrue(ready.exists(), (root / 'output.log').read_text(errors='replace'))
                count = len(marker.read_text().splitlines()) if marker.exists() else 0
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if marker.exists() and len(marker.read_text().splitlines()) >= count + 3:
                        break
                    time.sleep(0.05)
                events = marker.read_text().splitlines() if marker.exists() else []
                self.assertGreaterEqual(len(events), count + 3)
                self.assertEqual(set(events), {'True'})
                (root / 'close-request').write_text('close')
                deadline = time.monotonic() + 5
                while not (root / 'closed').exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue((root / 'closed').exists(), 'GUI close did not run while paused')
                process.communicate('c\nq\n', timeout=15)
                output = (root / 'output.log').read_text(errors='replace')
                self.assertEqual(process.returncode, 0, output)
                self.assertIn('PLOT_DONE', output)
            finally:
                if process.poll() is None:
                    process.terminate(); process.wait(timeout=10)
                process.stdin.close(); log.close()

    def test_show_preserves_explicit_block(self):
        original = mock.Mock()
        module = types.SimpleNamespace(show=original)
        PatchPyplot(module)
        module.show()
        original.assert_called_with(block=False)
        module.show(block=True)
        original.assert_called_with(block=True)

    def test_prompt_pumps_on_calling_thread(self):
        import threading
        ids = []
        def Prompt():
            time.sleep(0.1)
            return 'next'
        with mock.patch('plot_events.Pump', side_effect=lambda: ids.append(threading.get_ident())):
            self.assertEqual(GuiPrompt(Prompt), 'next')
        self.assertTrue(ids)
        self.assertEqual(set(ids), {threading.get_ident()})

    @unittest.skipUnless(sys.platform.startswith('linux') and os.environ.get('DISPLAY') and importlib.util.find_spec('matplotlib'), 'Linux Matplotlib desktop required')
    def test_real_gui_events_at_readline_prompt(self):
        import pty
        import select
        for backend in ('TkAgg', 'Qt5Agg'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                marker = root / 'events'
                script = root / 'plot.py'
                lines = [
                    'import matplotlib', 'matplotlib.use({!r})'.format(backend),
                    'import matplotlib.pyplot as plt', 'import threading',
                    'fig, ax = plt.subplots()', 'ax.plot([0, 1], [0, 1])',
                    'def Tick():',
                    '    with open({!r}, "a") as stream: stream.write(str(threading.current_thread() is threading.main_thread()) + "\\n")'.format(str(marker)),
                    '    if __import__("os").path.exists({!r}):'.format(str(root / 'close-request')),
                    '        plt.close(fig)',
                    '        open({!r}, "w").write("closed")'.format(str(root / 'closed')),
                    'timer = fig.canvas.new_timer(interval=100)', 'timer.add_callback(Tick)', 'timer.start()',
                    'plt.show()', 'paused = 1', 'plt.close("all")', 'print("PLOT_DONE")']
                script.write_text('\n'.join(lines) + '\n')
                master, slave = pty.openpty()
                process = subprocess.Popen([sys.executable, '-B', str(Path(__file__).with_name('portable_ipdb.py')), '--plain', str(script)],
                    stdin=slave, stdout=slave, stderr=slave,
                    env=dict(os.environ, TERM='xterm', IPYTHONDIR=directory))
                output = bytearray()
                def Wait(needle):
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline:
                        if select.select([master], [], [], 0.05)[0]:
                            try:
                                output.extend(os.read(master, 65536))
                            except OSError:
                                break
                            if needle in re.sub(br'\x1b\[[0-?]*[ -/]*[@-~]', b'', bytes(output)):
                                return
                        if process.poll() is not None:
                            break
                    self.fail(bytes(output[-3000:]))
                try:
                    Wait(b'ipdb>')
                    output.clear()
                    os.write(master, ('b {}\n'.format(lines.index('paused = 1') + 1)).encode())
                    Wait(b'Breakpoint')
                    output.clear()
                    os.write(master, b'c\n')
                    Wait(b'paused = 1')
                    count = len(marker.read_text().splitlines()) if marker.exists() else 0
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if marker.exists() and len(marker.read_text().splitlines()) >= count + 3:
                            break
                        time.sleep(0.05)
                    events = marker.read_text().splitlines() if marker.exists() else []
                    self.assertGreaterEqual(len(events), count + 3, 'GUI timer stalled at the input prompt')
                    self.assertEqual(set(events), {'True'}, 'GUI events must run on the main thread')
                    (root / 'close-request').write_text('close')
                    deadline = time.monotonic() + 5
                    while not (root / 'closed').exists() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue((root / 'closed').exists(), 'GUI close did not run while paused')
                    output.clear()
                    os.write(master, b'c\n')
                    Wait(b'PLOT_DONE')
                    os.write(master, b'q\n')
                    process.wait(timeout=10)
                    self.assertEqual(process.returncode, 0)
                finally:
                    if process.poll() is None:
                        process.terminate(); process.wait(timeout=10)
                    os.close(master); os.close(slave)


if __name__ == '__main__':
    unittest.main()
