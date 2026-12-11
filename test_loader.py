"""Offline loader regression tests, including Python 3.9 patch versions."""
from pathlib import Path
from io import BytesIO
import tempfile
import unittest
import zipfile
import sys
import os
import subprocess
from unittest import mock
from bundle_loader import Locate, PACKED_PACKAGES


class LoaderTests(unittest.TestCase):
    def test_archive_imports_and_lexer(self):
        import portable_ipdb
        from pygments.lexers import get_lexer_by_name
        from IPython.paths import get_ipython_package_dir
        import prompt_toolkit
        import pyte
        import wcwidth

        archive = Path(portable_ipdb.vendor_path) / PACKED_PACKAGES
        if not archive.is_file():
            self.skipTest('packed Python packages required')
        self.assertIsInstance(prompt_toolkit.__version__, str)
        self.assertEqual(Path(pyte.__loader__.archive), archive)
        self.assertEqual(wcwidth.wcwidth('\u4e2d'), 2)
        self.assertEqual(get_lexer_by_name('python').name, 'Python')
        self.assertTrue((Path(get_ipython_package_dir()) / 'core/profile/README_STARTUP').is_file())
        if sys.version_info[:2] in ((3, 6), (3, 7)):
            import pkg_resources
            self.assertEqual(pkg_resources.get_distribution('prompt-toolkit').version, prompt_toolkit.__version__)

    def test_packed_jedi_infers_types_and_completes_nested_imports(self):
        import portable_ipdb
        import jedi
        import parso
        from jedi.inference.compiled.subprocess import _MAIN_PATH

        archive = Path(portable_ipdb.vendor_path) / 'jedi/third_party.zip'
        if not archive.is_file():
            self.skipTest('packed Jedi resources required')
        self.assertTrue(Path(_MAIN_PATH).is_file())
        self.assertEqual(parso.parse('value = 41\n').get_code(), 'value = 41\n')
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(jedi.settings, 'cache_directory', directory):
                imports = jedi.Script('from urllib import pa').complete()
                self.assertIn('parse', [item.name for item in imports])
                members = jedi.Script('from urllib.parse import quo').complete()
                self.assertIn('quote', [item.name for item in members])
                inferred = jedi.Script('from pathlib import Path\nPath(".").read_text()').infer()
                self.assertIn('str', [item.name for item in inferred])

    def test_search_path_survives_ipdb_script_selection(self):
        import portable_ipdb
        import importlib.util
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'portable_loader_probe.py').write_text('value = 42')
            with mock.patch('bundle_loader.Locate', return_value=Path(directory)), mock.patch.object(sys, 'path', list(sys.path)):
                portable_ipdb.Activate()
                sys.path[0] = '/debuggee/directory'
                spec = importlib.util.find_spec('portable_loader_probe')
                self.assertIsNotNone(spec)
                self.assertEqual(Path(spec.origin).parent, Path(directory))

    def test_launcher_modules_survive_debuggee_path_replacement(self):
        import portable_ipdb
        from importlib.machinery import PathFinder
        base = Path(portable_ipdb.__file__).resolve().parent
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch('bundle_loader.Locate', return_value=Path(directory)), mock.patch.object(sys, 'path', [str(base)]):
                portable_ipdb.Activate()
                portable_ipdb.Activate()
                self.assertEqual(sys.path[1:].count(str(base)), 1)
                sys.path[0] = '/debuggee/directory'
                for module in ('tmux_resize', 'reload_code', 'windows_vim', 'source_vim', 'source_panes',
                               'source_browser', 'source_theme', 'completion', 'checkpoints', 'terminal_keys',
                               'output_history', 'replay_checkpoints', 'replay_debugger_state', 'replay_session',
                               'replay_state'):
                    spec = PathFinder.find_spec(module, sys.path)
                    self.assertIsNotNone(spec, module)
                    self.assertEqual(Path(spec.origin).parent, base)

    def test_plain_startup_outside_launcher_directory(self):
        launcher = Path(__file__).resolve().parent / 'portable_ipdb.py'
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'sample.py'
            script.write_text('value = 41\nprint("RESULT", value + 1)\n')
            result = subprocess.run(
                [sys.executable, '-B', str(launcher), '--plain', str(script)],
                input="n\np value\np __import__('source_theme').__name__\nc\nq\n",
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                universal_newlines=True, cwd=directory,
                env=dict(os.environ, IPY_TEST_SIMPLE_PROMPT='1', IPYTHONDIR=directory), timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("'source_theme'", result.stdout)
            self.assertIn('RESULT 42', result.stdout)
            self.assertNotIn('ModuleNotFoundError', result.stdout)

    def test_utf8_config_allows_plain_startup_in_legacy_locale(self):
        launcher = Path(__file__).resolve().parent / 'portable_ipdb.py'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'sample.py'
            script.write_text('print("CONFIG_STARTUP_OK")\n')
            (root / 'setup.cfg').write_text('# \u5145\n[ipdb]\ncontext = 3\n', encoding='utf-8-sig')
            (root / '.ipdb').write_text('# \u5145\ncontext = 4\n', encoding='utf-8')
            (root / 'pyproject.toml').write_text('# \u5145\n[tool.ipdb]\ncontext = 5\n', encoding='utf-8')
            env = dict(os.environ, HOME=directory, USERPROFILE=directory, IPYTHONDIR=directory,
                       IPY_TEST_SIMPLE_PROMPT='1', PYTHONUTF8='0', PYTHONCOERCECLOCALE='0', LC_ALL='C')
            for key in ('IPDB_CONFIG', 'IPDB_CONTEXT_SIZE'):
                env.pop(key, None)
            result = subprocess.run([sys.executable, '-B', str(launcher), '--plain', str(script)],
                                    input=b'c\nq\n', stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    cwd=directory, env=env, timeout=30)
            output = result.stdout.decode('ascii', 'backslashreplace')
            self.assertEqual(result.returncode, 0, output)
            self.assertIn('CONFIG_STARTUP_OK\nThe program finished', output.replace('\r\n', '\n'))

    def test_ipdb_config_falls_back_to_legacy_windows_encoding(self):
        from portable_ipdb import ipdb_main
        with tempfile.TemporaryDirectory() as directory:
            settings = Path(directory, 'legacy.ipdb')
            settings.write_text('context = 6\nname = \u5145\n', encoding='gbk')
            with mock.patch.dict(os.environ, {'IPDB_CONFIG': str(settings), 'HOME': directory}), \
                    mock.patch('locale.getpreferredencoding', return_value='cp936'):
                parser = ipdb_main.get_config()
            self.assertEqual(parser.getint('ipdb', 'context'), 6)
            self.assertEqual(parser.get('ipdb', 'name'), '\u5145')

    def MakeArchive(self, base, bad=False, packed=False):
        (base / 'dist').mkdir()
        prefix = 'ipdb-linux-py39/vendor/linux-py39/'
        with zipfile.ZipFile(str(base / 'dist/ipdb-linux-py39.zip'), 'w') as archive:
            archive.writestr(prefix + 'IPython/__init__.py', '# sample')
            packages = ('ipdb/__init__.py', 'pyte/__init__.py', 'wcwidth/__init__.py')
            if packed:
                memory = BytesIO()
                with zipfile.ZipFile(memory, 'w') as modules:
                    for package in packages:
                        modules.writestr(package, '# sample')
                archive.writestr(prefix + PACKED_PACKAGES, memory.getvalue())
            else:
                for package in packages:
                    archive.writestr(prefix + package, '# sample')
            if bad:
                archive.writestr(prefix + '../escape', 'unsafe')

    def test_checkout_extracts_and_reuses_py39(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            self.MakeArchive(base)
            version = (3, 9, 12)
            result = Locate(base, 'linux', version[:2])
            self.assertEqual(result, base / 'vendor/linux-py39')
            self.assertTrue((result / 'ipdb/__init__.py').is_file())
            self.assertEqual(Locate(base, 'linux', version[:2]), result)

    def test_old_vendor_gets_missing_dependency_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            self.MakeArchive(base)
            target = base / 'vendor/linux-py39'
            (target / 'ipdb').mkdir(parents=True)
            (target / 'ipdb/__init__.py').write_text('# existing')
            self.assertEqual(Locate(base, 'linux', (3, 9)), target)
            self.assertTrue((target / 'pyte/__init__.py').is_file())
            self.assertEqual((target / 'ipdb/__init__.py').read_text(), '# existing')

    def test_repairs_an_incomplete_package_zip(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            self.MakeArchive(base, packed=True)
            target = base / 'vendor/linux-py39'
            target.mkdir(parents=True)
            (target / PACKED_PACKAGES).write_bytes(b'incomplete')
            self.assertEqual(Locate(base, 'linux', (3, 9)), target)
            with zipfile.ZipFile(str(target / PACKED_PACKAGES)) as archive:
                self.assertIn('ipdb/__init__.py', archive.namelist())
            self.assertEqual(Locate(base, 'linux', (3, 9)), target)

    def test_incomplete_bundle_without_archive_has_recovery_message(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / 'vendor/linux-py39/ipdb').mkdir(parents=True)
            (base / 'vendor/linux-py39/ipdb/__init__.py').write_text('# existing')
            with self.assertRaisesRegex(RuntimeError, 'pyte.*linux-py39'):
                Locate(base, 'linux', (3, 9))

    def test_wrong_python_has_actionable_error(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            self.MakeArchive(base)
            Locate(base, 'linux', (3, 9))
            with self.assertRaisesRegex(RuntimeError, 'linux-py310.*linux-py39'):
                Locate(base, 'linux', (3, 10))

    def test_unsafe_archive_does_not_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            self.MakeArchive(base, bad=True)
            with self.assertRaisesRegex(RuntimeError, 'Unsafe'):
                Locate(base, 'linux', (3, 9))
            self.assertFalse((base / 'vendor/linux-py39').exists())


if __name__ == '__main__':
    unittest.main()
