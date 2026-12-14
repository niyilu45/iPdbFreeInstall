"""Exercise the installer against temporary shell homes."""
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest


def Bash():
    if sys.platform != 'win32':
        return shutil.which('bash')
    # System32/bash.exe starts WSL. Use the installed Git Bash explicitly.
    git = shutil.which('git')
    roots = [Path(git).resolve().parent.parent] if git else []
    for variable in ('ProgramW6432', 'ProgramFiles', 'ProgramFiles(x86)'):
        if os.environ.get(variable):
            roots.append(Path(os.environ[variable]) / 'Git')
    for root in roots:
        candidate = root / 'bin/bash.exe'
        if candidate.is_file():
            return str(candidate)


class InstallTests(unittest.TestCase):
    def setUp(self):
        if not (sys.platform.startswith('linux') or sys.platform == 'win32'):
            self.skipTest('Linux or Windows required')
        self.bash = Bash()
        if not self.bash:
            self.skipTest('Git Bash on Windows or Bash on Linux required')
        temp = tempfile.TemporaryDirectory(prefix='ipdb-install-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / 'home with spaces'
        self.home.mkdir()
        self.linux = sys.platform.startswith('linux')
        self.rc = self.home / ('.cshrc' if self.linux else '.bashrc')
        self.csh = (shutil.which('tcsh') or shutil.which('csh')) if self.linux else None
        self.env = dict(os.environ, HOME=str(self.home))
        for variable in ('BASH_ENV', 'ENV'):
            self.env.pop(variable, None)
        self.project = self.MakeProject('project with spaces & tools')

    def MakeProject(self, name):
        project = self.root / name
        project.mkdir()
        for name in ('install', 'ipdbVim.sh'):
            shutil.copyfile(str(Path(__file__).with_name(name)), str(project / name))
        launcher = project / 'ipdb.sh'
        launcher.write_bytes(b"#!/bin/sh\nprintf '%s\\n' ipdb.sh \"$@\"\n")
        launcher.chmod(0o640)
        (project / 'ipdbVim.sh').chmod(0o640)
        return project

    def RunInstaller(self, answer, project=None):
        project = self.project if project is None else project
        return subprocess.run(
            [self.bash, '--noprofile', '--norc', str(project / 'install')],
            cwd=str(self.root), env=self.env, input=answer, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, universal_newlines=True, timeout=30)

    def CheckAlias(self, expected='argument with spaces'):
        if self.linux:
            if not self.csh:
                return
            command = [self.csh, '-f', '-c', 'source "$HOME/.cshrc"\nipdb "' + expected + '" --flag']
        else:
            command = [self.bash, '--noprofile', '--norc', '-c',
                       'shopt -s expand_aliases\nsource "$HOME/.bashrc"\nipdb "' + expected + '" --flag']
        result = subprocess.run(
            command, cwd=str(self.root), env=self.env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, universal_newlines=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(result.stdout.splitlines(), ['ipdb.sh', '--source-vim', expected, '--flag'])

    def test_negative_or_absent_consent_creates_nothing(self):
        for answer in ('n\n', '\n', ''):
            with self.subTest(answer=answer):
                result = self.RunInstaller(answer)
                self.assertIn(self.rc.name, result.stdout)
                self.assertFalse(self.rc.exists())
                if self.linux:
                    for name in ('ipdb.sh', 'ipdbVim.sh'):
                        self.assertFalse((self.project / name).stat().st_mode & stat.S_IXUSR)

    def test_yes_creates_missing_configuration_and_invokes_vim_launcher(self):
        result = self.RunInstaller('y\n')
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertRegex(self.rc.read_text(), r'(?m)^alias[ \t]+ipdb[ \t=]')
        self.assertIn('ipdbVim.sh', self.rc.read_text())
        if self.linux:
            for name in ('ipdb.sh', 'ipdbVim.sh'):
                self.assertTrue((self.project / name).stat().st_mode & stat.S_IXUSR)
        self.CheckAlias()

    def test_declining_preserves_existing_alias_and_permissions(self):
        original = (b"# preferences\nalias ipdb 'echo original'\n" if self.linux else
                    b"# preferences\nalias ipdb='echo original'\n")
        self.rc.write_bytes(original)
        self.RunInstaller('n\n')
        self.assertEqual(self.rc.read_bytes(), original)
        if self.linux:
            for name in ('ipdb.sh', 'ipdbVim.sh'):
                self.assertFalse((self.project / name).stat().st_mode & stat.S_IXUSR)

    def test_preserves_legacy_settings_and_reinstallation_is_idempotent(self):
        original = (b"# preferences\nalias ipdb 'echo original'\n" if self.linux else
                    b"# preferences\nalias ipdb='echo original'\n")
        self.rc.write_bytes(original)
        result = self.RunInstaller('y\n')
        self.assertEqual(result.returncode, 0, result.stdout)
        installed = self.rc.read_bytes()
        self.assertTrue(installed.startswith(original), installed)
        self.CheckAlias()
        self.RunInstaller('y\n')
        self.assertEqual(self.rc.read_bytes(), installed)

    def test_alias_quotes_apostrophe_and_history_characters_in_launcher_path(self):
        if self.linux and not self.csh:
            self.skipTest('tcsh or csh required to execute the alias')
        project = self.MakeProject("Bob's debug tools !")
        result = self.RunInstaller('y\n', project)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.CheckAlias()


if __name__ == '__main__':
    unittest.main()
