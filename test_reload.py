"""Real debugger restart after same-size, same-timestamp source edits."""
import ast
import bdb
import gc
import importlib.machinery
import os
import py_compile
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import re
from types import SimpleNamespace
from unittest import mock
from reload_code import (RefreshBreakpoints, RefreshSourceFinders, Relocate,
                         RemoveRunCallbacks)


class ReloadTests(unittest.TestCase):
    def test_reload_restores_the_prompt_and_keeps_program_streams_while_running(self):
        launcher = Path(__file__).with_name('portable_ipdb.py').resolve()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'redirect.py'
            script.write_text(
                'import sys, io\n'
                'sys.stdout = sys.stderr = open("result.txt", "a")\n'
                'sys.stdin = io.StringIO("PROGRAM_INPUT\\n")\n'
                'print(input(), flush=True)\n'
                'stopped = True\n')
            commands = 'b 4\nc\nn\nr\n!print("BACK_AT_ENTRY")\nc\nn\nq\n'
            result = subprocess.run([sys.executable, '-B', str(launcher), '--plain', str(script)],
                input=commands, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=directory,
                universal_newlines=True, timeout=30, env=dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1',
                IPYTHONDIR=directory, IPDB_VIM_STATE=str(root / 'state')))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('Reloading saved project source', result.stdout)
            self.assertIn('ipdb> BACK_AT_ENTRY', result.stdout)
            self.assertEqual((root / 'result.txt').read_text(), 'PROGRAM_INPUT\n' * 2)

    def test_repeated_restart_has_one_path_one_finder_and_no_old_gc_hooks(self):
        launcher = Path(__file__).with_name('portable_ipdb.py').resolve()
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'repeated.py'
            script.write_text(
                'import gc, sys, threading\n'
                'sys.path.append("run-only")\n'
                'def Hook(phase, info):\n    pass\n'
                'class Handler:\n    def __call__(self, phase, info):\n        pass\n'
                'gc.callbacks.extend([Hook, Handler()])\n'
                'stopped = True\n')
            entry = ("!print('AT_ENTRY', __import__('sys').path.count('run-only'), "
                     "sum(type(x).__name__ == 'ProjectFinder' for x in __import__('sys').meta_path), "
                     "sum(getattr(x, '__module__', None) == '__main__' for x in __import__('gc').callbacks), "
                     "sum(x.name == 'ipdb-reload-notice' for x in __import__('threading').enumerate()))\n")
            count = 15
            result = subprocess.run([sys.executable, '-B', str(launcher), '--plain', str(script)],
                input='b 9\nc\n' + ('r\n' + entry + 'c\n') * count + 'q\n',
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=directory, universal_newlines=True,
                timeout=30, env=dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(result.stdout.count('AT_ENTRY 0 1 0 0'), count, result.stdout)
            self.assertEqual(result.stdout.count('Breakpoint 1 hit'), count + 1, result.stdout)

    def test_run_callback_cleanup_preserves_preexisting_and_external_hooks(self):
        def Existing(phase, info):
            pass
        debugger = SimpleNamespace(_portable_project_root=Path(__file__).resolve().parent,
                                   _portable_initial_modules=set())
        def Local(phase, info):
            pass
        with mock.patch.object(gc, 'callbacks', [Existing, Local, os.getcwd]):
            RemoveRunCallbacks(debugger, [Existing])
            self.assertEqual(gc.callbacks, [Existing, os.getcwd])

    def test_reload_refreshes_directory_misses_without_rescanning_archives(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            finder = importlib.machinery.FileFinder(directory,
                (importlib.machinery.SourceFileLoader, ['.py']))
            self.assertIsNone(finder.find_spec('new_name'))
            stamp = root.stat()
            (root / 'new_name.py').write_text('ready = True\n')
            os.utime(directory, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            archive, missing = str(root / 'packages.zip'), str(root / 'missing')
            packed = mock.Mock()
            with mock.patch.dict(sys.path_importer_cache, {directory: finder, archive: packed, missing: None}):
                RefreshSourceFinders()
                self.assertNotIn(missing, sys.path_importer_cache)
                packed.invalidate_caches.assert_not_called()
                self.assertIsNotNone(finder.find_spec('new_name'))

    def test_many_breakpoints_share_one_read_and_one_parse_per_revision(self):
        old = ['v{} = 1\n'.format(i) for i in range(20)]
        new = ['# comment\n'] + old
        debugger = SimpleNamespace(message=mock.Mock())
        with mock.patch.object(bdb.Breakpoint, 'bpbynumber', [None]), \
                mock.patch.object(bdb.Breakpoint, 'bplist', {}), \
                mock.patch.object(bdb.Breakpoint, 'next', 1), \
                mock.patch('reload_code.ReadSource', return_value=new) as read, \
                mock.patch('reload_code.ast.parse', wraps=ast.parse) as parse:
            for line in range(1, len(old) + 1):
                bp = bdb.Breakpoint(__file__, line, cond='a == 1')
                bp._portable_source = list(old)
            RefreshBreakpoints(debugger)
            read.assert_called_once_with(__file__)
            self.assertEqual(parse.call_count, 2)
            for bp in bdb.Breakpoint.bpbynumber[1:]:
                self.assertEqual(bp.line, bp.number + 1)
                self.assertEqual(bp.cond, 'a == 1')
                self.assertEqual(bdb.Breakpoint.bplist[__file__, bp.line], [bp])

    def test_script_has_native_search_path_on_launch_and_restart(self):
        launcher = Path(__file__).with_name('portable_ipdb.py').resolve()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'Script Project'
            runtime = root / 'runtime'
            project.mkdir()
            runtime.mkdir()
            script = project / 'entry.py'
            script.write_text(
                'import os, sys\n'
                'from script_path_fixture import VALUE\n'
                'print("ENTRY_STATE", (sys.path[0], os.getcwd(), sys.argv[0], VALUE))\n'
                'os.chdir(sys.argv[1])\n'
                'sys.path[0] = "stale-search-path"\n'
                'finished = True\n')
            (project / 'script_path_fixture.py').write_text('VALUE = 1907\n')
            environment = dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory)
            for cwd, argument in ((project, script.name), (root, str(script.relative_to(root)))):
                with self.subTest(argument=argument):
                    launch_args = [argument, str(runtime)]
                    direct = subprocess.check_output([sys.executable, '-B'] + launch_args,
                        cwd=str(cwd), env=environment, universal_newlines=True, timeout=30).strip()
                    result = subprocess.run([sys.executable, '-B', str(launcher), '--plain'] + launch_args,
                        input='b 6\nc\nr\nc\nq\n', stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        universal_newlines=True, timeout=30, cwd=str(cwd), env=environment)
                    self.assertEqual(result.returncode, 0, result.stdout)
                    self.assertIn(direct, result.stdout)
                    self.assertIn('ENTRY_STATE ' + repr((str(project), str(runtime), argument, 1907)), result.stdout)
                    self.assertNotIn('Traceback', result.stdout)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows COM lifecycle')
    def test_releases_serial_port_on_crash_exit_return_and_restart(self):
        launcher = Path(__file__).with_name('portable_ipdb.py').resolve()
        for mode in ('crash', 'exit', 'return', 'restart'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                package = root / 'serial'
                package.mkdir()
                (package / '__init__.py').write_text('from .serialwin32 import Serial\n')
                (package / 'serialwin32.py').write_text(
                    'import builtins\n'
                    'class Serial:\n'
                    '    def __init__(self, port=None):\n'
                    '        self.port = port\n'
                    '        self.is_open = False\n'
                    '    def open(self):\n'
                    '        if getattr(builtins, "ipdb_serial_busy", False):\n'
                    '            raise OSError("PORT STILL BUSY")\n'
                    '        self.is_open = builtins.ipdb_serial_busy = True\n'
                    '        print("OPEN", self.port)\n'
                    '    def close(self):\n'
                    '        assert self.is_open\n'
                    '        self.is_open = builtins.ipdb_serial_busy = False\n'
                    '        print("CLOSED", self.port)\n')
                script = root / 'serial_sample.py'
                script.write_text(
                    'import atexit, builtins, sys\n'
                    'from serial import Serial\n'
                    'def Work():\n'
                    '    port = Serial("COM82")\n'
                    '    port.open()\n'
                    '    builtins.ipdb_last_port = port\n'
                    '    atexit.register(lambda: print("CALLBACK", port.is_open))\n'
                    '    if sys.argv[1] == "crash": raise RuntimeError("SERIAL CRASH")\n'
                    '    if sys.argv[1] == "exit": sys.exit(7)\n'
                    '    return 42\n'
                    'Work()\n')
                state = "!print('PORT_STATE', __import__('builtins').ipdb_last_port.is_open)"
                if mode == 'restart':
                    commands = ['b 10', 'c', state, 'r', state, 'c', 'q']
                elif mode in ('crash', 'exit'):
                    commands = ['c', state, 'r', 'c', state, 'q']
                else:
                    commands = ['c', state, 'c', 'q']
                result = subprocess.run([sys.executable, '-B', str(launcher), '--plain', str(script), mode],
                    input='\n'.join(commands) + '\n', stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    universal_newlines=True, timeout=30, cwd=directory,
                    env=dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory))
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(result.stdout.count('OPEN COM82'), 2, result.stdout)
                self.assertEqual(result.stdout.count('CLOSED COM82'), 2, result.stdout)
                self.assertIn('PORT_STATE False', result.stdout)
                self.assertNotIn('PORT STILL BUSY', result.stdout)
                if mode == 'restart':
                    self.assertIn('PORT_STATE True', result.stdout)
                if mode in ('exit', 'return'):
                    self.assertLess(result.stdout.index('CALLBACK True'), result.stdout.index('CLOSED COM82'))

    def test_completed_run_releases_project_module_and_cyclic_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'memory_fixture.py').write_text(
                'class Payload:\n    pass\n\nmodule_payload = Payload()\n')
            script = root / 'sample.py'
            script.write_text(
                'import builtins, gc, weakref\n'
                'import memory_fixture\n'
                'gc.disable()\n'
                'def Work():\n'
                '    local = memory_fixture.Payload()\n'
                '    local.cycle = local\n'
                '    builtins.ipdb_memory_refs = (weakref.ref(local), weakref.ref(memory_fixture.module_payload))\n'
                '    return 42\n'
                'print(Work())\n')
            launcher = Path(__file__).with_name('portable_ipdb.py').resolve()
            commands = ('b 8\nc\nn\nc\n'
                        "!print('RELEASED', [ref() is None for ref in __import__('builtins').ipdb_memory_refs])\n"
                        'i b\nq\n')
            result = subprocess.run([sys.executable, '-B', str(launcher), '--plain', str(script)],
                input=commands, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                universal_newlines=True, timeout=30, cwd=directory,
                env=dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('RELEASED [True, True]', result.stdout)
            self.assertIn('Breakpoint 1 hit', result.stdout)
            self.assertNotIn('No breakpoints', result.stdout)

    def test_post_mortem_releases_locals_after_leaving_the_prompt(self):
        launcher = Path(__file__).with_name('portable_ipdb.py').resolve()
        for action in ('c', 'r', 'q'):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as directory:
                script = Path(directory) / 'broken.py'
                script.write_text(
                    'import builtins, gc, weakref\n'
                    'gc.disable()\n'
                    'class Payload:\n    pass\n'
                    'def Work():\n'
                    '    payload = Payload()\n'
                    '    payload.value = 42\n'
                    '    payload.cycle = payload\n'
                    '    builtins.ipdb_memory_ref = weakref.ref(payload)\n'
                    '    raise RuntimeError("TEST_FAILURE")\n'
                    'Work()\n')
                commands = ["c", "!print('INSPECT', payload.value)", "bt", action]
                if action != 'q':
                    commands += ["!print('RELEASED', __import__('builtins').ipdb_memory_ref() is None)", "q"]
                result = subprocess.run([sys.executable, '-B', str(launcher), '--plain', str(script)],
                    input='\n'.join(commands) + '\n', stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    universal_newlines=True, timeout=30, cwd=directory,
                    env=dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory))
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertIn('INSPECT 42', result.stdout)
                self.assertIn('TEST_FAILURE', result.stdout)
                if action == 'q':
                    self.assertNotIn('will be restarted', result.stdout)
                else:
                    self.assertIn('RELEASED True', result.stdout)

    def test_rtime_reports_live_calls_and_r_retains_the_completed_report(self):
        launcher = Path(__file__).with_name('portable_ipdb.py').resolve()
        for command in ('rtime', 'rt'):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                launch_dir = root / 'launch'
                launch_dir.mkdir()
                runtime_dir = root / 'runtime'
                runtime_dir.mkdir()
                script = root / 'timed.py'
                script.write_text('raise RuntimeError("STALE_TIMING_SOURCE")\n')
                extras = '\n\n'.join('def Extra{:02d}():\n    return 1'.format(i) for i in range(23))
                calls = '\n'.join('    Extra{:02d}()'.format(i) for i in range(23))
                source = ('import os, time\nos.chdir({!r})\n\ndef TimedLeaf():\n    return 42\n\n'.format(str(runtime_dir))
                          + extras
                          + '\n\ndef TimedOuter():\n' + calls
                          + '\n    TimedLeaf()\n    value = TimedLeaf()\n    time.sleep(0.06)\n    return value\n\n'
                          + 'print("TIMED_WORKLOAD", TimedOuter())\n')
                breakpoint_line = source.splitlines().index('    time.sleep(0.06)') + 1
                breakpoint_report = root / 'breakpoint.callgrind'
                breakpoint_path = root / 'breakpoint-report-path.txt'
                commands = [
                    "!open({!r}, 'w').write({!r})".format(str(script), source),
                    command, 'tbreak {}'.format(breakpoint_line), 'c',
                    "!snapshot = next(__import__('pathlib').Path({!r}).glob('callgrind.out.*'))".format(str(launch_dir / 'ipdCache')),
                    "!open({!r}, 'w').write(str(snapshot))".format(str(breakpoint_path)),
                    "!open({!r}, 'wb').write(snapshot.read_bytes())".format(str(breakpoint_report)),
                    "!print('TIMING_DEFAULT')", 'i time',
                    "!print('TIMING_ALL')", 'i time all',
                    "!TimedLeaf()", "!print('TIMING_FILTERED')", 'i time Leaf',
                    "!print('TIMING_COMPLETE')", 'c',
                    "!print('TIMING_OFF')", 'r', 'c',
                    "!print('TIMING_RETAINED')", 'i time TimedLeaf', 'q', '',
                ]
                result = subprocess.run([sys.executable, '-B', str(launcher), '--plain', str(script)],
                    input='\n'.join(commands), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    universal_newlines=True, timeout=30, cwd=str(launch_dir),
                    env=dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory))
                output = re.sub(r'\x1b\[[0-9;]*m', '', result.stdout)
                self.assertEqual(result.returncode, 0, output)
                self.assertNotIn('Traceback', output)
                self.assertNotIn('RuntimeError: STALE_TIMING_SOURCE', output)

                def Section(start, end=None):
                    self.assertIn('TIMING_' + start, output)
                    content = output.split('TIMING_' + start, 1)[1]
                    if end is not None:
                        self.assertIn('TIMING_' + end, content)
                        content = content.split('TIMING_' + end, 1)[0]
                    return content

                default = Section('DEFAULT', 'ALL')
                all_functions = Section('ALL', 'FILTERED')
                self.assertIn('Function timing (', default)
                table_row = r'(?m)^[ \t]*\d+[ \t]+[0-9.]+[ \t]+[0-9.]+[ \t]+.*\([^()\n]+\)$'
                self.assertEqual(len(re.findall(table_row, default)), 20, default)
                self.assertEqual(len(set(re.findall(r'Extra\d\d', all_functions))), 23, all_functions)
                leaf_row = r'(?m)^\s*2\s+[0-9.]+\s+[0-9.]+\s+.*\(TimedLeaf\)\s*$'
                filtered = Section('FILTERED', 'COMPLETE')
                self.assertRegex(filtered, leaf_row)
                self.assertNotRegex(filtered, r'Extra\d\d')
                completed = Section('COMPLETE', 'OFF')
                self.assertIn('TIMED_WORKLOAD 42', completed)
                outer_row = re.search(r'(?m)^\s*1\s+[0-9.]+\s+([0-9.]+)\s+.*\(TimedOuter\)\s*$', completed)
                self.assertIsNotNone(outer_row, completed)
                self.assertGreaterEqual(float(outer_row.group(1)), 0.05, completed)
                untimed = Section('OFF', 'RETAINED')
                self.assertIn('TIMED_WORKLOAD 42', untimed)
                self.assertNotIn('Function timing (', untimed)
                retained = Section('RETAINED')
                self.assertIn('timing off', retained)
                self.assertRegex(retained, leaf_row)

                reports = re.findall(r'Callgrind report: ([^\r\n]+)', output)
                self.assertTrue(reports, output)
                self.assertEqual(len(set(reports)), 1, output)
                report_path = (launch_dir / reports[0].strip()).resolve()
                self.assertEqual(report_path.parent, (launch_dir / 'ipdCache').resolve())
                self.assertEqual(list(report_path.parent.glob('callgrind.out.*')), [report_path])
                self.assertEqual(Path(breakpoint_path.read_text()).resolve(), report_path)
                paused_report = breakpoint_report.read_text(encoding='utf-8')
                self.assertRegex(paused_report, r'(?m)^events:\s+Time\s*$')
                self.assertRegex(paused_report, r'(?m)^fn=TimedLeaf:\d+$')
                report = report_path.read_text(encoding='utf-8')
                self.assertNotEqual(paused_report, report)
                self.assertRegex(report, r'(?m)^events:\s+Time\s*$')
                self.assertRegex(report, r'(?m)^\d+ \d+$')
                outer = [section for section in re.split(r'(?m)^fn=', report)
                         if 'TimedOuter' in section.partition('\n')[0]]
                self.assertEqual(len(outer), 1, report)
                self.assertRegex(outer[0], r'(?m)^cfn=.*TimedLeaf(?::\d+)?\n(?:[^\n]+\n)*?calls=2\s+\d+')

    def test_exit_callbacks_run_once_in_reverse_order(self):
        for ending, commands in [('pass', 'c\nq\n'), ('sys.exit(7)', 'c\nc\nq\n')]:
            with self.subTest(ending=ending), tempfile.TemporaryDirectory() as directory:
                script = Path(directory) / 'callbacks.py'
                script.write_text('import atexit, sys\natexit.register(print, "FIRST_CALLBACK")\natexit.register(print, "LAST_CALLBACK")\n' + ending + '\n')
                launcher = Path(__file__).with_name('portable_ipdb.py').resolve()
                result = subprocess.run([sys.executable, '-B', str(launcher), '--plain', str(script)],
                    input=commands, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    universal_newlines=True, timeout=30,
                    env=dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory))
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(len(re.findall(r'(?m)^(?:ipdb> )?LAST_CALLBACK\s*$', result.stdout)), 1, result.stdout)
                self.assertEqual(len(re.findall(r'(?m)^FIRST_CALLBACK\s*$', result.stdout)), 1, result.stdout)
                self.assertLess(result.stdout.index('LAST_CALLBACK\nFIRST_CALLBACK'), result.stdout.index('FIRST_CALLBACK', result.stdout.index('LAST_CALLBACK\nFIRST_CALLBACK')))

    def test_exit_preserves_locals_and_allows_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'exit_sample.py'
            script.write_text('import sys\ndef work():\n    saved = 42\n    sys.exit(7)\nwork()\n')
            launcher = Path(__file__).with_name('portable_ipdb.py').resolve()
            result = subprocess.run([sys.executable, '-B', str(launcher), '--plain', str(script)],
                input='c\np saved\nbt\nr\nc\np saved\nq\n', stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, universal_newlines=True, timeout=30,
                env=dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(result.stdout.count('Program requested exit: 7'), 2, result.stdout)
            self.assertGreaterEqual(len(re.findall(r'(?m).*42\s*$', result.stdout)), 2, result.stdout)
            self.assertIn('sys.exit(7)', re.sub(r'\x1b\[[0-9;]*m', '', result.stdout))


    def test_restart_from_post_mortem_keeps_session(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'broken.py'
            script.write_text('raise ValueError("original failure")\n')
            commands = ["!print('SESSION_PID', __import__('os').getpid())", 'c',
                        "!open({!r}, 'w').write('print(\"RECOVERED\")\\n')".format(str(script)),
                        'r', "!print('SESSION_PID', __import__('os').getpid())", 'c', 'q', '']
            launcher = Path(__file__).with_name('portable_ipdb.py').resolve()
            result = subprocess.run([sys.executable, '-B', str(launcher), '--plain', str(script)],
                input='\n'.join(commands), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                universal_newlines=True, timeout=30, cwd=directory,
                env=dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('RECOVERED', result.stdout)
            self.assertNotIn('pdb.Restart', result.stdout)
            pids = re.findall(r'SESSION_PID (\d+)', result.stdout)
            self.assertEqual(len(pids), 2, result.stdout)
            self.assertEqual(pids[0], pids[1], result.stdout)

    def test_relocation_requires_unambiguous_source(self):
        old = 'def first():\n    value = 1\n    return value\ndef second():\n    return value\n'.splitlines(True)
        new = '# inserted\n\n' + ''.join(old)
        self.assertEqual(Relocate(old, new.splitlines(True), 3), 5)
        deleted = 'def first():\n    value = 1\ndef second():\n    return value\n'.splitlines(True)
        self.assertIsNone(Relocate(old, deleted, 3))
        ambiguous = 'value = 1\nvalue = 1\n'.splitlines(True)
        self.assertIsNone(Relocate(['value = 1\n'], ambiguous, 1))
        self.assertIsNone(Relocate(ambiguous, ['value = 1\n'], 1))

    def test_saved_module_restart_reloads_entry_and_package_import(self):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / 'reload_fixture'
            package.mkdir()
            (package / '__init__.py').write_text('from . import helper\n')
            helper = package / 'helper.py'
            helper.write_text('VALUE = 10\n')
            entry = package / '__main__.py'
            source = 'from . import helper\nprint("MODULE_RESULT", "A", helper.VALUE)\n'
            entry.write_text(source)
            for path in (entry, helper):
                py_compile.compile(str(path), doraise=True)
            edits = [(entry, source.replace('"A"', '"B"')), (helper, 'VALUE = 20\n')]
            commands = ['c']
            for path, text in edits:
                stamp = path.stat().st_mtime
                commands.extend([
                    "!open({!r}, 'w').write({!r})".format(str(path), text),
                    "!__import__('os').utime({!r}, ({!r}, {!r}))".format(str(path), stamp, stamp),
                ])
            commands.extend(['r', 'c', 'q', ''])
            launcher = Path(__file__).with_name('portable_ipdb.py').resolve()
            result = subprocess.run([sys.executable, '-B', str(launcher), '--plain', '-m', package.name],
                input='\n'.join(commands), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, universal_newlines=True, timeout=30, cwd=directory,
                env=dict(os.environ, PYTHONPATH=directory, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('MODULE_RESULT A 10', result.stdout)
            self.assertIn('MODULE_RESULT B 20', result.stdout)
            self.assertIn('Reloading saved project source', result.stdout)
            self.assertNotIn('Traceback', result.stdout)

    def test_saved_script_and_import_reload_preserving_breakpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = root / 'helper.py'
            helper.write_text('VALUE = 10\n')
            script = root / 'sample.py'
            script.write_text('import helper\nprint("OLD", helper.VALUE)\nsentinel = 0\n')
            py_compile.compile(str(helper), doraise=True)
            helper_stamp = helper.stat().st_mtime
            commands = [
                "!print('SESSION_PID', __import__('os').getpid())",
                'b 3', 'c',
                "!open({!r}, 'w').write('VALUE = 20\\n')".format(str(helper)),
                "!__import__('os').utime({!r}, ({!r}, {!r}))".format(str(helper), helper_stamp, helper_stamp),
                "!open({!r}, 'w').write('this is invalid python !!!\\n')".format(str(script)),
                'r',
                "!open({!r}, 'w').write('# inserted\\n\\nimport helper\\nprint(\"NEW\", helper.VALUE)\\nsentinel = 0\\n')".format(str(script)),
                'r', 'c', 'p helper.VALUE',
                "!print('SESSION_PID', __import__('os').getpid())",
                "!print('BREAKPOINT_LINE', __import__('bdb').Breakpoint.bpbynumber[1].line)",
                'q', '']
            launcher = Path(__file__).with_name('portable_ipdb.py').resolve()
            result = subprocess.run([sys.executable, '-B', str(launcher), '--plain', str(script)],
                input='\n'.join(commands), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                universal_newlines=True, timeout=30, cwd=directory,
                env=dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('OLD 10', result.stdout)
            self.assertIn('NEW 20', result.stdout)
            self.assertIn('Reloading saved project source', result.stdout)
            self.assertIn('Cannot reload saved source', result.stdout)
            self.assertIn('BREAKPOINT_LINE 5', result.stdout)
            pids = re.findall(r'SESSION_PID (\d+)', result.stdout)
            self.assertEqual(len(pids), 2, result.stdout)
            self.assertEqual(pids[0], pids[1], result.stdout)
            self.assertNotIn('Traceback', result.stdout)


if __name__ == '__main__':
    unittest.main()
