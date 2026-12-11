"""Pack offline dependencies that can be read directly from ZIP archives."""
import base64
import csv
import hashlib
from io import BytesIO, StringIO
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo
from bundle_loader import PACKED_PACKAGES


STUB_PREFIX = 'jedi/third_party/'
STUB_ARCHIVE = 'jedi/third_party.zip'
STUB_READER = 'jedi/_portable_stubs.py'
TYPESHED = 'jedi/inference/gradual/typeshed.py'
SUBPROCESS = 'jedi/inference/compiled/subprocess/functions.py'
IPYTHON_INIT = 'IPython/__init__.py'
JEDI_INIT = 'jedi/__init__.py'
PARSO_INIT = 'parso/__init__.py'
SUBPROCESS_INIT = 'jedi/inference/compiled/subprocess/__init__.py'
SUBPROCESS_MAIN = 'jedi/inference/compiled/subprocess/__main__.py'
PKG_RESOURCES = 'pkg_resources/__init__.py'
# These packages can load their Python code through zipimport.
PACKABLE = frozenset((
    '_distutils_hack', 'asttokens', 'backcall', 'colorama', 'decorator', 'exceptiongroup', 'executing',
    'ipdb', 'ipython_genutils', 'matplotlib_inline', 'packaging', 'pexpect',
    'pickleshare', 'pkg_resources', 'prompt_toolkit', 'ptyprocess', 'pudb', 'pure_eval', 'pygments',
    'pyte', 'setuptools', 'six', 'stack_data', 'tomli', 'traitlets', 'typing_extensions',
    'urwid', 'urwid_readline', 'wcwidth',
))


def Packable(name):
    top = name.partition('/')[0]
    if top == 'IPython':
        # IPython loads profiles from disk, and older releases add this
        # extensions directory directly to sys.path.
        return (name.endswith('.py') and name != IPYTHON_INIT
                and not name.startswith(('IPython/extensions/', 'IPython/config/',
                                         'IPython/core/profile/')))
    if top == 'jedi':
        return name not in (JEDI_INIT, STUB_READER, STUB_ARCHIVE, SUBPROCESS_MAIN,
                            'jedi/__main__.py', 'jedi/api/replstartup.py')
    if top == 'parso':
        return name not in (PARSO_INIT, 'parso/grammar.py') and not name.startswith('parso/python/grammar')
    return (top in PACKABLE or top.endswith(('.dist-info', '.egg-info'))
            or top.endswith('.py') and top[:-3] in PACKABLE)


def CompressedFiles(names, read, include_directories=False):
    names = sorted(names)
    if not names:
        return None
    content = BytesIO()
    with ZipFile(content, 'w', ZIP_DEFLATED) as archive:
        if include_directories:
            parents = set()
            for name in names:
                directory = name.rpartition('/')[0]
                while directory and directory not in parents:
                    parents.add(directory)
                    directory = directory.rpartition('/')[0]
            for directory in sorted(parents):
                archive.writestr(ZipInfo(directory + '/'), b'')
        for name in names:
            archive.writestr(ZipInfo(name), read(name), compress_type=ZIP_DEFLATED)
    return content.getvalue()


def PackModules(names, read):
    names = list(names)
    packed = [name for name in names if Packable(name)]
    if not packed:
        return {}
    modules = {name: read(name) for name in packed}
    if PACKED_PACKAGES in names:
        with ZipFile(BytesIO(read(PACKED_PACKAGES))) as previous:
            for info in previous.infolist():
                if not info.is_dir() and info.filename not in modules:
                    modules[info.filename] = previous.read(info)
    replacements = {}
    for package, init, marker in (
            ('IPython', IPYTHON_INIT, 'from .core.getipython import get_ipython'),
            ('jedi', JEDI_INIT, 'from jedi.api import Script'),
            ('parso', PARSO_INIT, 'from parso.parser import ParserSyntaxError')):
        if any(name.startswith(package + '/') for name in packed):
            replacements[init] = PackagePath(read(init), package, marker)
    if TYPESHED in packed:
        modules[TYPESHED] = JediTypeshed(modules[TYPESHED])
        modules[SUBPROCESS_INIT] = JediSubprocess(modules[SUBPROCESS_INIT])
        replacements[STUB_READER] = ReaderSource()
        # Keep launchable paths on disk and make them importable as modules.
        for name in (SUBPROCESS_MAIN, 'jedi/api/replstartup.py'):
            if name in names:
                modules[name] = read(name)
    if PKG_RESOURCES in packed:
        source = modules[PKG_RESOURCES].decode('utf-8')
        modules[PKG_RESOURCES] = Replace(source, "    if only:\n        # don't yield nested distros",
                                         "    if only and (importer.prefix or importer.archive !=\n"
                                         "                 getattr(__loader__, 'archive', None)):\n"
                                         "        # don't yield nested distros").encode('utf-8')
    for package, modified in (
            ('ipython', (IPYTHON_INIT,)),
            ('jedi', (JEDI_INIT, STUB_READER, TYPESHED, SUBPROCESS_INIT)),
            ('parso', (PARSO_INIT,)),
            ('setuptools', (PKG_RESOURCES,))):
        changed = {name: replacements.get(name, modules.get(name)) for name in modified
                   if name in replacements or name in packed}
        if changed:
            record, = (name for name in modules
                       if name.startswith(package + '-') and name.endswith('.dist-info/RECORD'))
            modules[record] = UpdateRecord(modules[record], set(), changed)
    replacements[PACKED_PACKAGES] = CompressedFiles(modules, modules.__getitem__, include_directories=True)
    return replacements


def Replace(source, old, new):
    if old not in source:
        raise RuntimeError('Unsupported Jedi source: missing {!r}'.format(old))
    return source.replace(old, new)


def PackagePath(data, package, marker):
    source = data.decode('utf-8')
    setup = ("from pathlib import Path as _PackagePath\n"
             "__path__.append(str(_PackagePath(__file__).parent.parent / {!r} / {!r}))\n"
             "del _PackagePath\n\n").format(PACKED_PACKAGES, package)
    return Replace(source, marker, setup + marker).encode('utf-8')


def JediTypeshed(data):
    source = data.decode('utf-8')
    root = re.search(r'^_jedi_path = .+$', source, re.MULTILINE)
    if root is None:
        raise RuntimeError('Unsupported Jedi typeshed path')
    return Replace(source, root.group(), 'from jedi._portable_stubs import JEDI_ROOT as _jedi_path').encode('utf-8')


def JediSubprocess(data):
    source = data.decode('utf-8')
    return Replace(source, "_MAIN_PATH = os.path.join(os.path.dirname(__file__), '__main__.py')",
                   "from jedi import __path__ as _jedi_paths\n"
                   "_MAIN_PATH = os.path.join(_jedi_paths[0], 'inference', 'compiled', "
                   "'subprocess', '__main__.py')").encode('utf-8')


def ReaderSource():
    return Path(__file__).with_name('jedi_stub_io.py').read_bytes()


def PatchedSources(read):
    typeshed = read(TYPESHED).decode('utf-8')
    typeshed = Replace(typeshed, 'from jedi.file_io import FileIO',
                       'from jedi._portable_stubs import IsDir, IsFile, ListDir, StubFileIO')
    for old, new in (("'third_party', 'typeshed'", "'third_party.zip', 'typeshed'"),
                     ("'third_party', 'django-stubs'", "'third_party.zip', 'django-stubs'"),
                     ('os.listdir(', 'ListDir('), ('os.path.isdir(', 'IsDir('),
                     ('os.path.isfile(', 'IsFile('), ('file_io=FileIO(', 'file_io=StubFileIO(')):
        typeshed = Replace(typeshed, old, new)
    functions = read(SUBPROCESS).decode('utf-8')
    functions = Replace(functions, 'def _iter_module_names(inference_state, paths):\n'
                        '    # Python modules/packages\n    for path in paths:\n',
                        'def _iter_module_names(inference_state, paths):\n'
                        '    from jedi._portable_stubs import PackedModuleNames\n\n'
                        '    # Python modules/packages\n    for path in paths:\n'
                        '        packed = PackedModuleNames(path)\n'
                        '        if packed is not None:\n'
                        '            yield from packed\n'
                        '            continue\n')
    return {TYPESHED: typeshed.encode('utf-8'), SUBPROCESS: functions.encode('utf-8'),
            STUB_READER: ReaderSource()}


def UpdateRecord(record, members, modified):
    output = StringIO(newline='')
    writer = csv.writer(output, lineterminator='\n')
    for row in csv.reader(StringIO(record.decode('utf-8'))):
        if row and row[0] not in members and row[0] not in modified:
            writer.writerow(row)
    for name, data in modified.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('=')
        writer.writerow((name, 'sha256=' + digest, len(data)))
    return output.getvalue().encode('utf-8')


def PackStubs(names, read):
    names = set(names)
    stubs = sorted(name for name in names if name.startswith(STUB_PREFIX) and not name.endswith('/'))
    if not stubs:
        return {}
    replacements = PatchedSources(read)
    replacements[STUB_ARCHIVE] = CompressedFiles(
        (name[len(STUB_PREFIX):] for name in stubs), lambda name: read(STUB_PREFIX + name))
    record, = (name for name in names if name.startswith('jedi-') and name.endswith('.dist-info/RECORD'))
    replacements[record] = UpdateRecord(read(record), set(stubs), replacements)
    return replacements


def CompactStubs(vendor):
    """Compact Jedi in a private staging directory before publishing it."""
    stubs = vendor / STUB_PREFIX
    if not stubs.is_dir():
        return
    files = [path.relative_to(vendor).as_posix() for path in stubs.rglob('*') if path.is_file()]
    files.extend(path.relative_to(vendor).as_posix() for path in vendor.glob('jedi-*.dist-info/RECORD'))
    replacements = PackStubs(files, lambda name: (vendor / name).read_bytes())
    with TemporaryDirectory(prefix='.packed-stubs-', dir=str(vendor)) as directory:
        for index, (name, data) in enumerate(replacements.items()):
            staged = Path(directory) / str(index)
            staged.write_bytes(data)
            staged.replace(vendor / name)
    shutil.rmtree(stubs)
