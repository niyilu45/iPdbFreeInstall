"""Portable variable plots and main-thread event handling for Matplotlib."""
import ctypes
import cmd
import importlib.abc
import importlib.machinery
import os
import sys
import threading


def PlotExpressions(argument):
    """Split only at a top-level comma, preserving slices and function calls."""
    import io
    import tokenize

    depth = 0
    separator = None
    for token in tokenize.generate_tokens(io.StringIO(argument).readline):
        if token.type != tokenize.OP:
            continue
        if token.string in '([{':
            depth += 1
        elif token.string in ')]}':
            depth -= 1
        elif token.string == ',' and depth == 0:
            if separator is not None:
                raise ValueError('Usage: plot Y or plot X, Y. Use plot [a, b] to overlay signals.')
            separator = token.start[1]
    if separator is None:
        return None, argument
    x, y = argument[:separator].strip(), argument[separator + 1:].strip()
    if not x or not y:
        raise ValueError('Usage: plot Y or plot X, Y')
    return x, y


def PlotValues(value):
    # NumPy arrays and scalars expose tolist(). Importing NumPy here would
    # start native threads in some scripts using fork checkpoints.
    convert = getattr(value, 'tolist', None)
    return convert() if callable(convert) else value


def PlotSeries(value, axis):
    import math

    values = value if isinstance(value, (list, tuple, range)) else (value,)
    if not values:
        raise ValueError('{} has no samples'.format(axis))
    points = []
    for sample in values:
        if sample is None and axis == 'Y':
            points.append(None)
            continue
        if isinstance(sample, (str, bytes, complex)):
            raise ValueError('{} requires real numbers'.format(axis))
        try:
            number = float(sample)
        except (TypeError, ValueError, OverflowError):
            raise ValueError('{} requires a one-dimensional series of real numbers'.format(axis))
        if not math.isfinite(number):
            if axis == 'X':
                raise ValueError('X coordinates must be finite')
            number = None
        points.append(number)
    return points


def PlotData(frame, argument):
    import ast

    x_label, y_label = PlotExpressions(argument)

    def Evaluate(expression):
        return PlotValues(eval(expression, frame.f_globals, frame.f_locals))

    x = PlotSeries(Evaluate(x_label), 'X') if x_label else None
    y = Evaluate(y_label)
    first = PlotValues(y[0]) if isinstance(y, (list, tuple)) and y else None
    names = [y_label]
    if isinstance(first, (list, tuple, range)):
        rows = [PlotSeries(first, 'Y')]
        rows.extend(PlotSeries(PlotValues(row), 'Y') for row in y[1:])
        names = ['Row {}'.format(i) for i in range(len(rows))]
        # Keep labels for an explicit overlay without evaluating it again.
        expression = ast.parse(y_label, mode='eval').body
        if isinstance(expression, (ast.List, ast.Tuple)) and all(isinstance(e, ast.Name) for e in expression.elts):
            names = [e.id for e in expression.elts]
    else:
        rows = [PlotSeries(y, 'Y')]
    count = len(rows[0])
    if any(len(row) != count for row in rows):
        raise ValueError('All signal rows must have the same length')
    if x is not None and len(x) != count:
        raise ValueError('X and Y lengths differ ({} and {})'.format(len(x), count))
    if not any(point is not None for row in rows for point in row):
        raise ValueError('No finite Y values to plot')
    return {'label': y_label, 'xLabel': x_label or 'Sample index', 'x': x, 'rows': rows, 'names': names,
            'source': '{}:{}'.format(os.path.basename(frame.f_code.co_filename), frame.f_lineno)}


def SavePlot(data, directory):
    import json
    from pathlib import Path
    import tempfile

    template = Path(__file__).with_name('plot_view.html').read_text(encoding='utf-8')
    header, footer = template.split('<!--PLOT_DATA-->')
    # A label is arbitrary Python source and could contain a closing script tag.
    payload = json.dumps(data, allow_nan=False, separators=(',', ':')).replace('<', r'\u003c')
    folder = Path(directory) / 'ipdCache'
    folder.mkdir(parents=True, exist_ok=True)
    output = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', prefix='plot-', suffix='.html',
                                         dir=str(folder), delete=False)
    try:
        with output:
            output.write(header)
            output.write(payload)
            output.write(footer)
    except BaseException:
        try:
            os.unlink(output.name)
        except OSError:
            pass
        raise
    return Path(output.name)


def OpenPlot(path):
    if os.environ.get('IPDB_PLOT_OPEN') == '0' or not getattr(sys.stdin, 'isatty', lambda: False)():
        return
    if sys.platform == 'win32':
        os.startfile(str(path))
    elif sys.platform == 'darwin' or os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'):
        import subprocess
        opener = 'open' if sys.platform == 'darwin' else 'xdg-open'
        subprocess.Popen([opener, str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)


def Plot(self, argument):
    """plot Y  |  plot X, Y  |  plot [a, b]

    Plot a numeric expression in the selected frame using the local browser.
    Each row of a 2-D value is a signal. Files stay in ipdCache.
    plot samples[:100]       Plot the first 100 samples.
    plot time, values[0]     Plot one signal against a time axis.
    plot [left, right]       Overlay two signals.
    """
    if not argument.strip():
        self.error('Usage: plot Y or plot X, Y')
        return
    try:
        data = PlotData(self.curframe, argument.strip())
        directory = getattr(self, '_portable_launch_directory', None) or os.getcwd()
        path = SavePlot(data, directory)
    except Exception as error:
        self.error('{}: {}'.format(type(error).__name__, error))
        return
    self.message('Plot saved to {}'.format(path))
    try:
        OpenPlot(path)
    except OSError as error:
        self.message('Could not open the browser ({}). Open the saved file to view the plot.'.format(error))


def Pump():
    if threading.current_thread() is not threading.main_thread():
        return
    helpers = sys.modules.get('matplotlib._pylab_helpers')
    if helpers is None:
        return
    for manager in list(helpers.Gcf.get_all_fig_managers()):
        try:
            canvas = manager.canvas
            if canvas.figure.stale:
                canvas.draw_idle()
            canvas.flush_events()
        except Exception as error:
            if not getattr(manager, '_portable_event_error', False):
                manager._portable_event_error = True
                print('[ipdb] Figure event processing failed: {}'.format(error), file=sys.stderr)


def PatchPyplot(module):
    if getattr(module.show, '_portable_nonblocking', False) is True:
        return
    original = module.show
    def Show(*args, **kwargs):
        if not args and 'block' not in kwargs:
            kwargs['block'] = False
        return original(*args, **kwargs)
    Show._portable_nonblocking = True
    Show.__doc__ = original.__doc__
    module.show = Show


class PlotLoader(importlib.abc.Loader):
    def __init__(self, original):
        self.original = original

    def create_module(self, spec):
        return self.original.create_module(spec) if hasattr(self.original, 'create_module') else None

    def exec_module(self, module):
        self.original.exec_module(module)
        PatchPyplot(module)


class PlotFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname != 'matplotlib.pyplot':
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is not None and hasattr(spec.loader, 'exec_module'):
            spec.loader = PlotLoader(spec.loader)
        return spec


def GuiPrompt(prompt):
    result = []
    def Read():
        try:
            result.append((True, prompt()))
        except BaseException as error:
            result.append((False, error))
    worker = threading.Thread(target=Read, daemon=True)
    worker.start()
    interrupted = False
    while worker.is_alive():
        try:
            Pump()
            worker.join(0.03)
        except KeyboardInterrupt:
            if not interrupted:
                print('[ipdb] Input interrupted. Press Enter if the prompt is still waiting.', file=sys.stderr)
            interrupted = True
    if interrupted:
        raise KeyboardInterrupt
    success, value = result[0]
    if not success:
        raise value
    return value


def Install():
    if os.environ.get('IPDB_PLOT_EVENTS') == '0':
        return
    from IPython.core.debugger import Pdb
    if getattr(Pdb, '_portable_plot_events', False):
        return
    Pdb._portable_plot_events = True
    sys.meta_path.insert(0, PlotFinder())
    if 'matplotlib.pyplot' in sys.modules:
        PatchPyplot(sys.modules['matplotlib.pyplot'])
    original = Pdb.cmdloop

    @ctypes.CFUNCTYPE(ctypes.c_int)
    def InputHook():
        try:
            Pump()
        except BaseException:
            pass
        return 0

    def CommandLoop(self, intro=None):
        if 'matplotlib.pyplot' not in sys.modules or threading.current_thread() is not threading.main_thread():
            return original(self, intro)
        Pump()
        if sys.platform == 'win32' or not sys.stdin.isatty():
            import builtins
            missing = object()
            previous_input = getattr(cmd, 'input', missing)
            reader = builtins.input if previous_input is missing else previous_input
            cmd.input = lambda prompt='': GuiPrompt(lambda: reader(prompt))
            try:
                return original(self, intro)
            finally:
                if previous_input is missing:
                    del cmd.input
                else:
                    cmd.input = previous_input
        try:
            slot = ctypes.c_void_p.in_dll(ctypes.pythonapi, 'PyOS_InputHook')
        except ValueError:
            return original(self, intro)
        previous = slot.value
        address = ctypes.cast(InputHook, ctypes.c_void_p).value
        slot.value = address
        try:
            return original(self, intro)
        finally:
            if slot.value == address:
                slot.value = previous
    Pdb.cmdloop = CommandLoop

    from IPython.terminal.debugger import TerminalPdb
    original_terminal = TerminalPdb.cmdloop
    def TerminalLoop(self, intro=None):
        if 'matplotlib.pyplot' not in sys.modules or threading.current_thread() is not threading.main_thread():
            return original_terminal(self, intro)
        self.preloop()
        if intro:
            self.stdout.write(str(intro) + '\n')
        stop = False
        while not stop:
            if self.cmdqueue:
                line = self.cmdqueue.pop(0)
            else:
                if getattr(self, '_ptcomp', None) is not None:
                    self._ptcomp.ipy_completer.namespace = self.curframe_locals
                    self._ptcomp.ipy_completer.global_namespace = self.curframe.f_globals
                if getattr(self, 'pt_app', None) is not None:
                    prompt = getattr(self, '_prompt', None) or self.pt_app.prompt
                else:
                    prompt = lambda: input(self.prompt)
                try:
                    line = GuiPrompt(prompt)
                except EOFError:
                    line = 'EOF'
            line = self.precmd(line)
            stop = self.postcmd(self.onecmd(line), line)
        self.postloop()
    TerminalPdb.cmdloop = TerminalLoop
