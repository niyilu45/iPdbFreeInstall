"""Read the Jedi stubs bundled in third_party.zip without extracting them."""
from functools import lru_cache
import os
from pathlib import Path
from zipfile import ZipFile
from zipimport import zipimporter

from jedi.file_io import FileIO


JEDI_ROOT = Path(__file__).parent
_ARCHIVE = str(JEDI_ROOT / 'third_party.zip')
_PREFIX = os.path.normcase(_ARCHIVE) + os.sep


def Member(path):
    path = os.fspath(path)
    if isinstance(path, str) and os.path.normcase(path).startswith(_PREFIX):
        return path[len(_PREFIX):].replace(os.sep, '/')


@lru_cache(maxsize=1)
def ArchiveIndex():
    files = set()
    directories = {}
    with ZipFile(_ARCHIVE) as archive:
        for name in archive.namelist():
            parent = ''
            for part in name.rstrip('/').split('/'):
                directories.setdefault(parent, {})[part] = None
                parent = '/'.join(filter(None, (parent, part)))
            if name.endswith('/'):
                directories.setdefault(parent, {})
            else:
                files.add(parent)
    return files, directories


@lru_cache(maxsize=1)
def ArchiveReader():
    return zipimporter(_ARCHIVE)


def ListDir(path):
    member = Member(path)
    if member is None:
        return os.listdir(path)
    children = ArchiveIndex()[1].get(member)
    if children is None:
        raise FileNotFoundError(path)
    return list(children)


def IsDir(path):
    member = Member(path)
    return os.path.isdir(path) if member is None else member in ArchiveIndex()[1]


def IsFile(path):
    member = Member(path)
    return os.path.isfile(path) if member is None else member in ArchiveIndex()[0]


def PackedModuleNames(path):
    member = Member(path)
    if member is None:
        return None
    _, directories = ArchiveIndex()
    names = []
    for name in directories.get(member, {}):
        if member + '/' + name not in directories:
            if not name.endswith('.pyi'):
                continue
            name = name[:-4]
        if name.isidentifier() and name not in ('__init__', '__pycache__'):
            names.append(name)
    return names


class StubFileIO(FileIO):
    def read(self):
        if Member(self.path) is None:
            return super().read()
        return ArchiveReader().get_data(os.fspath(self.path))

    def get_last_modified(self):
        if Member(self.path) is None:
            return super().get_last_modified()
        return os.path.getmtime(_ARCHIVE)
