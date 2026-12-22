"""Validate and compare the program state supported by native replay."""
import ast
import builtins
import hashlib
import json
import marshal
import os
from pathlib import Path
import struct
import types


_BUILTINS = {name: getattr(builtins, name) for name in (
    'abs', 'all', 'any', 'ascii', 'bin', 'bool', 'bytearray', 'bytes', 'chr',
    'complex',
    'dict', 'divmod', 'enumerate', 'filter', 'float', 'format', 'frozenset',
    'hex', 'int', 'isinstance', 'iter', 'len', 'list', 'map', 'max', 'min',
    'next', 'oct', 'ord', 'pow', 'print', 'range', 'repr', 'reversed',
    'round', 'set', 'slice', 'sorted', 'str', 'sum', 'tuple', 'zip',
)}
_BUILTIN_IDS = {id(value): name for name, value in _BUILTINS.items()}
_RESERVED = frozenset(vars(builtins)) - frozenset(_BUILTINS)
_MODULE_METADATA = frozenset((
    '__name__', '__doc__', '__package__', '__loader__', '__spec__',
    '__annotations__', '__builtins__', '__file__', '__cached__', '__pdb_convenience_variables',
))
_READ_ONLY_NAMES = frozenset(('__name__', '__file__', '__doc__', '__debug__'))
_ATTRIBUTES = frozenset((
    'add', 'append', 'capitalize', 'casefold', 'center', 'clear', 'conjugate',
    'copy', 'count', 'difference', 'difference_update', 'discard', 'endswith',
    'extend', 'find', 'from_bytes', 'fromhex', 'fromkeys', 'get', 'hex',
    'imag', 'index', 'insert', 'intersection', 'intersection_update',
    'isalnum', 'isalpha', 'isascii', 'isdecimal', 'isdigit', 'isdisjoint',
    'islower', 'isnumeric', 'isspace', 'issubset', 'issuperset', 'isupper',
    'items', 'join', 'keys', 'ljust', 'lower', 'lstrip', 'partition', 'pop',
    'popitem', 'real', 'remove', 'replace', 'reverse', 'rfind', 'rindex',
    'rjust', 'rpartition', 'rsplit', 'rstrip', 'setdefault', 'sort', 'split',
    'splitlines', 'start', 'startswith', 'step', 'stop', 'strip', 'swapcase',
    'symmetric_difference', 'symmetric_difference_update', 'title',
    'to_bytes', 'union', 'update', 'upper', 'values', 'zfill',
))
_NODES = frozenset(getattr(ast, name) for name in (
    'Module', 'FunctionDef', 'arguments', 'arg', 'Lambda', 'Return', 'Delete',
    'Assign', 'AugAssign', 'AnnAssign', 'NamedExpr', 'For', 'While', 'If',
    'Assert', 'Global', 'Nonlocal', 'Expr', 'Pass', 'Break', 'Continue',
    'BoolOp', 'BinOp', 'UnaryOp', 'IfExp', 'Dict', 'Set', 'ListComp',
    'SetComp', 'DictComp', 'comprehension', 'Compare', 'Call', 'keyword',
    'FormattedValue', 'JoinedStr', 'Constant', 'Num', 'Str', 'Bytes',
    'NameConstant', 'Ellipsis', 'Attribute', 'Subscript', 'Starred', 'Name',
    'List', 'Tuple', 'Slice', 'ExtSlice', 'Index', 'Load', 'Store', 'Del',
) if hasattr(ast, name))
_BUILTIN_METHOD_OWNERS = frozenset(id(kind) for kind in (
    bool, int, float, complex, str, bytes, bytearray, list, tuple, dict, set,
    frozenset, range, slice,
))
_CELL = type((lambda value: lambda: value)(None).__closure__[0])


def _SourceError(node, reason):
    raise ValueError('Replay checkpoints do not support {} at line {}.'.format(
        reason, getattr(node, 'lineno', 1)))


def _IsUserName(name):
    return not name.startswith('__') and name not in _RESERVED


_SCALARS = frozenset('''
    c_bool c_byte c_ubyte c_short c_ushort c_int c_uint c_long c_ulong
    c_longlong c_ulonglong c_size_t c_ssize_t c_float c_double
    c_int8 c_int16 c_int32 c_int64 c_uint8 c_uint16 c_uint32 c_uint64
'''.split())


def _Member(node, owner, names):
    return (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == owner and node.attr in names)


def _NoneLiteral(node):
    # Older parsers still emit NameConstant. Its compatibility alias is
    # deprecated on newer interpreters.
    return type(node).__name__ in ('NameConstant', 'Constant') and node.value is None


class _MixedCalls(ast.NodeTransformer):
    """Allow explicit scalar CDLL calls and direct foreground executables only.

    The debugger still sees the original source. A live call uses the actual
    callable in its original frame, including one-shot native step wrappers.
    A candidate substitutes the recorded outcome before executing the call.
    """
    def __init__(self, tree):
        self.modules = set()
        self.libraries = set()
        self.allowed = set()
        self.calls = {}
        for statement in tree.body:
            if isinstance(statement, ast.Import):
                for entry in statement.names:
                    if entry.name not in ('ctypes', 'os', 'subprocess') or entry.asname:
                        _SourceError(statement, 'this import in mixed replay')
                    self.modules.add(entry.name)
                    self.allowed.add(entry)
                self.allowed.add(statement)
            elif (isinstance(statement, ast.Assign) and len(statement.targets) == 1 and
                  isinstance(statement.targets[0], ast.Name) and isinstance(statement.value, ast.Call)
                  and _Member(statement.value.func, 'ctypes', ('CDLL',))):
                target = statement.targets[0]
                if ('ctypes' not in self.modules or not _IsUserName(target.id)
                        or target.id in ('ctypes', 'os', 'subprocess') or target.id in self.libraries):
                    _SourceError(statement, 'this library binding')
                self.libraries.add(target.id)
                self.allowed.add(target)
                self.Call(statement.value, 'ctypes.CDLL')

        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                func = node.func
                if self.Export(func):
                    self.Call(node, func.value.id + '.' + func.attr)
                elif 'subprocess' in self.modules and _Member(func, 'subprocess', ('run', 'call', 'check_call')):
                    self.Call(node, 'subprocess.' + func.attr)
                elif 'os' in self.modules and func.attr == 'abspath' and _Member(func.value, 'os', ('path',)):
                    self.allowed.update((func, func.value, func.value.value))
            elif isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Attribute) and self.Export(target.value):
                    if target.attr == 'argtypes' and isinstance(node.value, (ast.List, ast.Tuple)):
                        types_ = node.value.elts
                    elif target.attr == 'restype':
                        types_ = [] if _NoneLiteral(node.value) else [node.value]
                    else:
                        _SourceError(node, 'this function declaration')
                    self.allowed.update((target, target.value, target.value.value))
                    for item in types_:
                        if not _Member(item, 'ctypes', _SCALARS):
                            _SourceError(node, 'non-scalar ctypes signatures')
                        self.allowed.update((item, item.value))
            elif 'os' in self.modules and _Member(node, 'os', ('name',)) and isinstance(node.ctx, ast.Load):
                self.allowed.update((node, node.value))
            elif (isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
                  and 'subprocess' in self.modules and node.attr in ('args', 'returncode')):
                self.allowed.add(node)

    def Export(self, node):
        return (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id in self.libraries and not node.attr.startswith('_'))

    def Call(self, node, name):
        options = set()
        if name.startswith('subprocess.'):
            options.update(('args', 'cwd'))
            if name == 'subprocess.run':
                options.add('check')
        elif name != 'ctypes.CDLL' and any(_NoneLiteral(arg) for arg in node.args):
            _SourceError(node, 'null pointers')
        if (any(keyword.arg not in options for keyword in node.keywords)
                or any(isinstance(arg, ast.Starred) for arg in node.args)
                or name == 'ctypes.CDLL' and len(node.args) != 1
                or options and len(node.args) + sum(kw.arg == 'args' for kw in node.keywords) != 1):
            _SourceError(node, 'this native argument list')
        if name == 'ctypes.CDLL' and _NoneLiteral(node.args[0]):
            _SourceError(node, 'loading the current process')
        self.allowed.update((node.func, node.func.value))
        self.calls[node] = name

    def VisitCall(self, node):
        self.generic_visit(node)
        if node not in self.calls:
            return node

        def Helper(name, *args):
            return ast.Call(func=ast.Name(id='__ipdb_' + name, ctx=ast.Load()), args=list(args), keywords=[])

        # Evaluate every argument exactly once. Keep the call itself in the
        # script frame so subprocess interception can identify its caller.
        bind = Helper('bind', ast.Constant(value=node.lineno), ast.Constant(value=self.calls[node]),
                      node.func, *node.args)
        bind.keywords = node.keywords
        call = ast.Call(func=bind, args=[ast.Starred(value=Helper('args'), ctx=ast.Load())],
                        keywords=[ast.keyword(arg=None, value=Helper('options'))])
        return ast.copy_location(Helper('outcome', call), node)

    visit_Call = VisitCall


def ValidateSource(filename, data=None, mixed=False, with_code=False):
    """Return the digest of accepted deterministic, standalone script bytes."""
    if data is None:
        data = Path(filename).read_bytes()
    if type(data) is not bytes:
        raise TypeError('Replay checkpoint source must be exact bytes.')
    tree = ast.parse(data, filename=os.fspath(filename))
    native = _MixedCalls(tree) if mixed else None
    bindings = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bindings.add(node.id)
        elif isinstance(node, ast.FunctionDef):
            bindings.add(node.name)
        elif isinstance(node, ast.arg):
            bindings.add(node.arg)

    readable = bindings | set(_BUILTINS) | _READ_ONLY_NAMES
    for node in ast.walk(tree):
        if native is not None:
            if node in native.allowed:
                continue
            if isinstance(node, ast.Name) and node.id in native.modules | native.libraries:
                _SourceError(node, 'indirect native references')
        if type(node) not in _NODES and not isinstance(node, (ast.operator, ast.unaryop, ast.boolop, ast.cmpop)):
            _SourceError(node, type(node).__name__)
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load) and node.id in _READ_ONLY_NAMES:
                continue
            if not _IsUserName(node.id) or isinstance(node.ctx, ast.Load) and node.id not in readable:
                _SourceError(node, 'access to {!r}'.format(node.id))
        elif isinstance(node, (ast.FunctionDef, ast.arg, ast.Global, ast.Nonlocal)):
            names = (node.name,) if isinstance(node, ast.FunctionDef) else (
                (node.arg,) if isinstance(node, ast.arg) else node.names)
            for name in names:
                if not _IsUserName(name) or native is not None and name in native.modules | native.libraries:
                    _SourceError(node, 'binding {!r}'.format(name))
        elif isinstance(node, ast.Attribute):
            if not isinstance(node.ctx, ast.Load) or node.attr not in _ATTRIBUTES:
                _SourceError(node, 'attribute {!r}'.format(node.attr))
        elif isinstance(node, ast.keyword) and (node.arg is None or node.arg == 'file'):
            _SourceError(node, 'keyword unpacking or file= arguments')
    if native is not None:
        tree = ast.fix_missing_locations(native.visit(tree))
    code = compile(tree, os.fspath(filename), 'exec')
    digest = hashlib.sha256(data).hexdigest()
    return (digest, code) if with_code else digest


def _Path(filename):
    return os.path.normcase(os.path.realpath(filename))


def _Number(value):
    if type(value) is float:
        return ['float', struct.pack('>d', value).hex()]
    if value is None or type(value) in (int, bool):
        return [type(value).__name__, value]
    raise ValueError('Mixed replay requires scalar numeric ctypes values.')


def _Binary(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(65536), b''):
            digest.update(block)
    return [_Path(path), digest.hexdigest()]


class MixedReplay:
    """Journal native outcomes, never library addresses or live OS handles."""
    def __init__(self, expected):
        self.expected = expected
        self.calls = []
        self.pending = None
        self.binaries = {}

    def Install(self, namespace):
        namespace.update(__ipdb_bind=self.Bind, __ipdb_args=lambda: self.pending[1],
                         __ipdb_options=lambda: self.pending[2], __ipdb_outcome=self.Outcome)

    def Binary(self, path):
        path = _Path(path)
        if path not in self.binaries:
            self.binaries[path] = _Binary(path)
        return self.binaries[path]

    def Bind(self, line, name, function, *values, **options):
        # Only support explicitly named, trusted local files. Replaying a
        # DLL still loads it, so its initialization must be repeatable.
        if name == 'ctypes.CDLL':
            path = values[0]
            if type(path) is not str or not os.path.dirname(path) or not os.path.isfile(path):
                raise ValueError('Mixed replay needs an explicit local library path.')
            signature = self.Binary(path)
        elif name.startswith('subprocess.'):
            from native_child import Target
            cwd = options.get('cwd')
            command = values[0] if values else options['args']
            target = Target(command, cwd)
            if not target or type(options.get('check', False)) is not bool:
                raise ValueError('Mixed replay needs a local foreground executable and simple arguments.')
            signature = [self.Binary(target[0]), target[1], _Path(cwd or os.curdir), options.get('check', False)]
        else:
            if any(value is None for value in values):
                raise ValueError('Mixed replay does not support null pointer arguments.')
            signature = [_Number(value) for value in values]
        stamp = [line, name, signature]
        self.pending = stamp, values, options
        if self.expected is not None:
            index = len(self.calls)
            if index >= len(self.expected) or stamp != self.expected[index][0]:
                raise ValueError('Native binary, call or arguments changed since this checkpoint was created.')
            if name != 'ctypes.CDLL':
                return self.Substitute
        return function

    def Substitute(self, *values, **options):
        kind, saved = self.expected[len(self.calls)][1]
        if kind == 'process':
            import subprocess
            return subprocess.CompletedProcess(values[0] if values else options['args'], saved)
        if kind == 'float':
            return struct.unpack('>d', bytes.fromhex(saved))[0]
        return saved

    def Outcome(self, value):
        stamp = self.pending[0]
        self.pending = None
        if stamp[1] == 'ctypes.CDLL':
            from native_symbols import ImagePath
            if _Path(ImagePath(value)) != stamp[2][0]:
                raise ValueError('The loaded library does not match its requested path.')
            saved = ['library', None]
        elif stamp[1] == 'subprocess.run':
            saved = ['process', value.returncode]
        else:
            saved = _Number(value)
        self.calls.append([stamp, saved])
        return value

    def Activate(self):
        if self.calls != self.expected:
            raise ValueError('The native call sequence changed since this checkpoint was created.')
        self.expected = None


class _Graph:
    def __init__(self, filename, mixed=False):
        self.filename = filename
        self.mixed = mixed
        self.nodes = []
        self.references = {}
        self.codes = {}

    def Code(self, code):
        identity = id(code)
        if identity not in self.codes:
            self.codes[identity] = hashlib.sha256(marshal.dumps(code)).hexdigest()
        return self.codes[identity]

    def Namespace(self, namespace, global_scope=False):
        if type(namespace) is not dict:
            raise ValueError('Replay checkpoints require ordinary Python namespaces.')
        names = []
        for name, value in namespace.items():
            if type(name) is not str:
                raise ValueError('Replay checkpoints require string variable names.')
            if not global_scope or name not in _MODULE_METADATA:
                names.append((name, value))
        return [[name, self.Reference(value)] for name, value in sorted(names, key=lambda item: item[0])]

    def Reference(self, value):
        identity = id(value)
        if identity in self.references:
            return self.references[identity]
        index = len(self.nodes)
        self.references[identity] = index
        self.nodes.append(None)
        self.nodes[index] = self.Value(value)
        return index

    def Value(self, value):
        kind = type(value)
        if value is None or value is Ellipsis or value is NotImplemented:
            return ['singleton', str(value)]
        if kind is bool or kind is str:
            return [kind.__name__, value]
        if kind is int:
            return ['int', hex(value)]
        if kind is float:
            return ['float', struct.pack('>d', value).hex()]
        if kind is complex:
            return ['complex', struct.pack('>dd', value.real, value.imag).hex()]
        if kind is bytes or kind is bytearray:
            return [kind.__name__, value.hex()]
        if kind is dict:
            return ['dict', [[self.Reference(key), self.Reference(item)] for key, item in value.items()]]
        if kind is tuple or kind is list or kind is set or kind is frozenset:
            # Preserve the order that the program can observe when iterating.
            return [kind.__name__, [self.Reference(item) for item in value]]
        if kind is range or kind is slice:
            return [kind.__name__, self.Reference(value.start), self.Reference(value.stop), self.Reference(value.step)]
        builtin = _BUILTIN_IDS.get(id(value))
        if builtin is not None:
            return ['builtin', builtin]
        if kind is types.FunctionType and _Path(value.__code__.co_filename) == self.filename:
            return ['function', self.Code(value.__code__), self.Reference(value.__defaults__),
                    self.Reference(value.__kwdefaults__), self.Reference(value.__closure__),
                    self.Reference(value.__annotations__), self.Reference(value.__dict__)]
        if kind is _CELL:
            try:
                contents = value.cell_contents
            except ValueError:
                return ['empty-cell']
            return ['cell', self.Reference(contents)]
        if kind is types.BuiltinMethodType:
            owner = value.__self__
            if (id(type(owner)) in _BUILTIN_METHOD_OWNERS or id(owner) in _BUILTIN_IDS) and value.__name__ in _ATTRIBUTES:
                return ['method', value.__name__, self.Reference(owner)]
        if self.mixed:
            import ctypes
            import subprocess
            if value is os or value is ctypes or value is subprocess:
                return ['module', value.__name__]
            if kind is ctypes.CDLL:
                from native_symbols import ImagePath
                return ['library', _Path(ImagePath(value))]
            if kind is subprocess.CompletedProcess:
                return ['process', self.Reference(value.args), self.Reference(value.returncode)]
        raise ValueError('Replay checkpoints cannot compare an active iterator or a non-portable program value.')


def Fingerprint(frame, filename, mixed=False):
    """Return a digest of the main script's active frames and reference graph."""
    if type(frame) is not types.FrameType:
        raise ValueError('Replay checkpoints require a live Python stack frame.')
    filename = _Path(filename)
    stack = []
    while frame is not None:
        if _Path(frame.f_code.co_filename) == filename:
            stack.append(frame)
        frame = frame.f_back
    if not stack:
        raise ValueError('Replay checkpoints require a frame in the main script.')

    graph = _Graph(filename, mixed)
    namespaces = {}
    globals_ = []
    frames = []
    try:
        for frame in reversed(stack):
            global_id = id(frame.f_globals)
            if global_id not in namespaces:
                namespaces[global_id] = len(globals_)
                globals_.append(graph.Namespace(frame.f_globals, global_scope=True))
            local = frame.f_locals
            frames.append([graph.Code(frame.f_code), frame.f_lineno, frame.f_lasti, namespaces[global_id],
                           None if local is frame.f_globals else graph.Namespace(local)])
        data = json.dumps([frames, globals_, graph.nodes], separators=(',', ':'), ensure_ascii=True)
    except RecursionError as error:
        raise ValueError('Replay checkpoint state exceeds Python\'s recursion limit.') from error
    return hashlib.sha256(data.encode('ascii')).hexdigest()
