"""Audit offline archives using dependency metadata for each target."""
import email
import hashlib
from io import BytesIO
from pathlib import Path
import zipfile
from pip._vendor.packaging.markers import default_environment
from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.specifiers import SpecifierSet
from pip._vendor.packaging.utils import canonicalize_name
from pack_stubs import STUB_ARCHIVE, STUB_PREFIX, STUB_READER


def Main():
    root = Path(__file__).resolve().parent
    sums = []
    targets = [('linux', version) for version in ('3.6', '3.7', '3.9', '3.10', '3.12')]
    targets.append(('win32', '3.12'))
    for platform, version in targets:
        tag = platform + '-py' + version.replace('.', '')
        path = root / 'dist' / ('ipdb-' + tag + '.zip')
        env = default_environment()
        is_windows = platform == 'win32'
        env.update(python_version=version, python_full_version=version + '.0', sys_platform=platform,
                   os_name='nt' if is_windows else 'posix', platform_system='Windows' if is_windows else 'Linux', extra='')
        with zipfile.ZipFile(path) as z:
            assert z.testzip() is None
            prefix = 'ipdb-' + tag + '/'
            vendor = prefix + 'vendor/' + tag + '/'
            assert vendor + STUB_READER in z.namelist()
            assert not any(name.startswith(vendor + STUB_PREFIX) for name in z.namelist())
            with zipfile.ZipFile(BytesIO(z.read(vendor + STUB_ARCHIVE))) as stubs:
                assert stubs.testzip() is None
                assert any(name.endswith('.pyi') for name in stubs.namelist())
            assert b'\r' not in z.read(prefix + 'ipdb.sh')
            assert b'\r' not in z.read(prefix + 'ipdbVim.sh')
            assert b'\r' not in z.read(prefix + 'ipdbGvim.sh')
            assert z.getinfo(prefix + 'ipdbGvim.sh').external_attr >> 16 & 0o111
            assert b'\r' not in z.read(prefix + 'source_vim.vim')
            assert z.getinfo(prefix + 'ipdbVim.sh').external_attr >> 16 & 0o111
            for module in ('source_vim.py', 'source_gvim.py', 'source_vim.vim', 'windows_vim.py', 'conemu_keys.py', 'plot_events.py', 'function_timing.py', 'replay_checkpoints.py', 'replay_debugger_state.py', 'replay_session.py', 'replay_state.py', 'ipdb.cmd', 'ipdbVim.cmd', 'ipdbGvim.cmd'):
                assert prefix + module in z.namelist()
            assert z.getinfo(prefix + 'ipdb.sh').external_attr >> 16 & 0o111
            packages = {}
            for name in z.namelist():
                if name.endswith('.dist-info/METADATA') and '/vendor/' in name:
                    meta = email.message_from_bytes(z.read(name))
                    packages[canonicalize_name(meta['Name'])] = meta
            for name, meta in packages.items():
                assert SpecifierSet(meta.get('Requires-Python', '')).contains(version + '.0'), name
                for raw in meta.get_all('Requires-Dist', []):
                    req = Requirement(raw)
                    if req.marker and not req.marker.evaluate(env):
                        continue
                    dependency = packages[canonicalize_name(req.name)]
                    assert req.specifier.contains(dependency['Version']), raw
            assert packages['ipdb']['Version'] == '0.13.13'
            if version == '3.12':
                assert packages['ipython']['Version'] == '8.39.0'
            assert packages['pudb']['Version'] == ('2020.1' if version == '3.6' else '2022.1')
            assert packages['pyte']['Version'] == '0.8.0'
            assert 'urwid' in packages
            if is_windows:
                assert 'colorama' in packages
            else:
                assert 'pexpect' in packages and 'ptyprocess' in packages
        sums.append(hashlib.sha256(path.read_bytes()).hexdigest() + '  ' + path.name)
        print(tag, len(packages), 'packages: PASS')
    (root / 'dist' / 'SHA256SUMS').write_text('\n'.join(sums) + '\n')


if __name__ == '__main__':
    Main()
