"""Pack Jedi's distributed stubs and adapt the bundled stub reader."""
import base64
import csv
import hashlib
from io import BytesIO, StringIO
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


STUB_PREFIX = 'jedi/third_party/'
STUB_ARCHIVE = 'jedi/third_party.zip'
STUB_READER = 'jedi/_portable_stubs.py'
TYPESHED = 'jedi/inference/gradual/typeshed.py'
SUBPROCESS = 'jedi/inference/compiled/subprocess/functions.py'


def Replace(source, old, new):
    if old not in source:
        raise RuntimeError('Unsupported Jedi source: missing {!r}'.format(old))
    return source.replace(old, new)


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
            STUB_READER: Path(__file__).with_name('jedi_stub_io.py').read_bytes()}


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
    content = BytesIO()
    with ZipFile(content, 'w', ZIP_DEFLATED) as archive:
        for name in stubs:
            archive.writestr(ZipInfo(name[len(STUB_PREFIX):]), read(name), compress_type=ZIP_DEFLATED)
    replacements[STUB_ARCHIVE] = content.getvalue()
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
