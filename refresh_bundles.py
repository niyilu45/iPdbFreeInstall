"""Refresh release launchers without downloading or changing dependencies."""
from pathlib import Path
import zipfile
from pack_stubs import Packable, PackModules, PackStubs, STUB_PREFIX


def Main():
    root = Path(__file__).resolve().parent
    archives = [archive for archive in (root / 'dist').glob('ipdb-*-py*.zip')
                if archive.name.startswith(('ipdb-linux-', 'ipdb-win32-'))]
    for archive in archives:
        prefix = archive.stem + '/'
        replacement = {prefix + name: (root / name).read_bytes() for name in ('install', 'portable_ipdb.py', 'bundle_loader.py', 'launch_mode.py', 'source_theme.py', 'source_browser.py', 'source_panes.py', 'native_debug.py', 'native_calls.py', 'native_child.py', 'native_mi.py', 'native_library.py', 'native_replay.py', 'native_snapshots.py', 'native_symbols.py', 'source_vim.py', 'source_gvim.py', 'tmux_resize.py', 'windows_vim.py', 'conemu_keys.py', 'source_vim.vim', 'terminal_keys.py', 'debugger_speed.py', 'reload_code.py', 'function_timing.py', 'plot_events.py', 'plot_view.html', 'output_history.py', 'split_ipdb.py', 'gdb_commands.py', 'completion.py', 'checkpoints.py', 'replay_checkpoints.py', 'replay_debugger_state.py', 'replay_session.py', 'replay_state.py', 'ipdb.sh', 'ipdb.cmd', 'ipdbVim.sh', 'ipdbVim.cmd', 'ipdbGvim.sh', 'ipdbGvim.cmd', 'README.md')}
        temporary = archive.with_suffix('.tmp')
        replacement = {name: data.replace(b'\r\n', b'\n') if name == prefix + 'install' or name.endswith(('.sh', '.vim')) else data
                       for name, data in replacement.items()}
        with zipfile.ZipFile(archive) as old, zipfile.ZipFile(temporary, 'w', zipfile.ZIP_DEFLATED) as new:
            vendor = prefix + 'vendor/' + archive.stem[len('ipdb-'):] + '/'
            dependencies = [info.filename[len(vendor):] for info in old.infolist()
                            if info.filename.startswith(vendor) and not info.is_dir()]

            def Read(name):
                return old.read(vendor + name)

            stubs = PackStubs(dependencies, Read)

            def ReadPrepared(name):
                return stubs[name] if name in stubs else Read(name)

            prepared = set(dependencies) | stubs.keys()
            packed = {name: data for name, data in stubs.items() if not Packable(name)}
            packed.update(PackModules((name for name in prepared if not name.startswith(STUB_PREFIX)),
                                      ReadPrepared))
            replacement.update((vendor + name, data) for name, data in packed.items())
            for info in old.infolist():
                if info.filename in replacement:
                    continue
                if info.filename.startswith(vendor):
                    name = info.filename[len(vendor):]
                    if name.startswith(STUB_PREFIX) or Packable(name):
                        continue
                new.writestr(info, old.read(info.filename))
            for name, data in replacement.items():
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = (0o100755 if name == prefix + 'install' or name.endswith('.sh') else 0o100644) << 16
                new.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
        temporary.replace(archive)
    print('Updated {} offline archives'.format(len(archives)))


if __name__ == '__main__':
    Main()
