"""Find direct ctypes calls and the text of DLLs loaded by this interpreter."""
import ast
import ctypes
import gc
import inspect
import linecache
import os
import struct
import sys
import types


_LIBRARIES = (ctypes.CDLL, ctypes.PyDLL)
if sys.platform == 'win32':
    import _winapi
    _LIBRARIES += (ctypes.WinDLL, ctypes.OleDLL)
    _ModuleHandle = ctypes.WinDLL('kernel32').GetModuleHandleW
    _ModuleHandle.argtypes = (ctypes.c_wchar_p,)
    _ModuleHandle.restype = ctypes.c_void_p

_LIBRARY_IDS = frozenset(id(cls) for cls in _LIBRARIES)


def IsLibrary(value):
    return id(type(value)) in _LIBRARY_IDS


def ImagePath(library):
    if sys.platform == 'win32':
        handle = library._handle
        if type(handle) is int and handle:
            return _winapi.GetModuleFileName(handle)
    else:
        path = library._name
        if type(path) in (str, bytes) and os.path.isfile(path):
            return os.path.realpath(os.fsdecode(path))


def Resolve(frame, node):
    """Look up names without evaluating debuggee code or descriptors."""
    if isinstance(node, ast.Name):
        local = frame.f_locals
        if type(local) is dict and node.id in local:
            return local[node.id]
        return dict.get(frame.f_globals, node.id)
    if isinstance(node, ast.Attribute):
        owner = Resolve(frame, node.value)
        missing = object()
        value = inspect.getattr_static(owner, node.attr, missing)
        if value is not missing:
            return value
        if IsLibrary(owner) and not node.attr.startswith('__'):
            # First access: CDLL has not yet cached the export. Indexing
            # resolves it without assigning the function to the library.
            return owner[node.attr]
    if isinstance(node, ast.Subscript):
        owner = Resolve(frame, node.value)
        key = node.slice
        if sys.version_info < (3, 9):
            key = key.value if isinstance(key, ast.Index) else None
        if isinstance(key, ast.Constant):
            name = key.value
        elif sys.version_info < (3, 8) and isinstance(key, ast.Str):
            name = key.s
        else:
            return None
        if IsLibrary(owner) and type(name) is str:
            return owner[name]


def Calls(node, number):
    """Visit nested arguments first and skip deferred or conditional calls."""
    if getattr(node, 'lineno', None) == number:
        if isinstance(node, (ast.Lambda, ast.GeneratorExp, ast.ListComp, ast.SetComp,
                             ast.DictComp, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, (ast.IfExp, ast.If, ast.While)):
            yield from Calls(node.test, number)
            return
        if isinstance(node, ast.BoolOp):
            yield from Calls(node.values[0], number)
            return
    for child in ast.iter_child_nodes(node):
        yield from Calls(child, number)
    if isinstance(node, ast.Call) and node.lineno == number:
        yield node


def StepTarget(frame):
    """Return (export, address, path) for a direct native call on the current line."""
    filename = frame.f_code.co_filename
    number = frame.f_lineno
    try:
        try:
            tree = ast.parse(linecache.getline(filename, number).strip())
            number = 1
        except SyntaxError:
            # A multiline call or a statement opening a compound suite.
            tree = ast.parse(''.join(linecache.getlines(filename)))
        for node in Calls(tree, number):
            function = Resolve(frame, node.func)
            if type(function) is types.FunctionType or type(function) is types.MethodType:
                return None
            if type(function) is types.BuiltinFunctionType and sys.implementation.name == 'cpython':
                # The Python-visible method name need not match the C name.
                # Use CPython's public accessor only on a real PyCFunction.
                module = sys.modules.get(function.__module__)
                path = vars(module).get('__file__') if type(module) is types.ModuleType else None
                if type(path) is str and path.lower().endswith(('.pyd', '.so')):
                    lookup = ctypes.pythonapi['PyCFunction_GetFunction']
                    lookup.argtypes = [ctypes.py_object]
                    lookup.restype = ctypes.c_void_p
                    address = lookup(function)
                    if address:
                        return function.__name__, address, os.path.abspath(path)
                continue
            if not issubclass(type(function), ctypes._CFuncPtr):
                continue
            name = inspect.getattr_static(function, '__name__', None)
            if type(name) is not str:
                continue
            # Only named exports owned by ctypes libraries are candidates.
            # Exclude CFUNCTYPE callbacks and raw pointers into Python code.
            objects = ctypes._CFuncPtr._objects.__get__(function)
            if type(objects) is not dict:
                continue
            for owner in objects.values():
                if IsLibrary(owner) and type(function) is owner._FuncPtr:
                    # ctypes.cast would add a self-reference to _objects.
                    address = ctypes.c_void_p.from_buffer_copy(function).value
                    if address:
                        return name, address, ImagePath(owner)
    except (AttributeError, OSError, SyntaxError, TypeError, ValueError, RecursionError):
        pass
    return None


def TextRva(path):
    """Read the PE section RVA, shared by PE32 and PE32+."""
    with open(path, 'rb') as image:
        dos = image.read(64)
        if len(dos) != 64 or dos[:2] != b'MZ':
            return None
        image.seek(struct.unpack_from('<I', dos, 60)[0])
        header = image.read(24)
        if len(header) != 24 or header[:4] != b'PE\0\0':
            return None
        sections = struct.unpack_from('<H', header, 6)[0]
        image.seek(struct.unpack_from('<H', header, 20)[0], os.SEEK_CUR)
        for _ in range(sections):
            section = image.read(40)
            if len(section) != 40:
                break
            if section[:8].rstrip(b'\0') == b'.text':
                return struct.unpack_from('<I', section, 12)[0]


def LoadedImages(loaded=None):
    """Map DLLs held by ctypes and imported PYDs to relocated .text addresses."""
    if sys.platform != 'win32':
        return {}
    handles = set()
    if loaded is None:
        handles.add(getattr(sys, 'dllhandle', None))
        objects = gc.get_objects()
    else:
        objects = [loaded]
    for obj in objects:
        if IsLibrary(obj):
            handle = vars(obj).get('_handle')
            if type(handle) is int and handle:
                handles.add(handle)
        elif type(obj) is types.ModuleType:
            path = vars(obj).get('__file__')
            if type(path) is str and path.lower().endswith('.pyd'):
                handles.add(_ModuleHandle(path))
    images = {}
    for handle in handles:
        if not handle:
            continue
        try:
            path = _winapi.GetModuleFileName(handle)
            if os.path.isabs(path) and path.lower().endswith(('.dll', '.pyd')):
                offset = TextRva(path)
                if offset is not None:
                    images[path] = handle + offset
        except (OSError, ValueError, OverflowError):
            continue
    return images
