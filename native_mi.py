"""Small GDB/MI2 client for the native debugger, independent of GDB Python."""
from collections import deque
import os
import queue
import re
import threading
import time


_HEADER = re.compile(r'(\d*)([~@&]|[\^*+=][\w-]+)')
_FIELD = re.compile(r'([\w.-]+)=')
_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"')
_ESCAPE = re.compile(rb'\\([0-7]{1,3}|x[0-9a-fA-F]{2}|.)')
_JOINED = re.compile(rb'[~@&]"|=(?:thread|library|breakpoint|record|cmd-param|memory)-[\w-]+,'
                     rb'|\*(?:running|stopped),|\d{1,16}\^(?:done|error|running|exit)\b')
_CHARACTERS = {b'n': b'\n', b'r': b'\r', b't': b'\t', b'b': b'\b', b'f': b'\f',
               b'a': b'\a', b'v': b'\v', b'e': b'\x1b'}


def Quote(text):
    """Quote one MI argument without allowing another command on the same pipe."""
    def Escape(match):
        char = match.group()
        if char in '"\\':
            return '\\' + char
        return '\\{:03o}'.format(ord(char))
    return '"' + re.sub(r'["\\\x00-\x1f\x7f]', Escape, text) + '"'


def Unescape(match):
    value = match.group(1)
    if value[:1] in b'01234567':
        return bytes((int(value, 8) & 255,))
    if value.startswith(b'x') and len(value) == 3:
        return bytes((int(value[1:], 16),))
    return _CHARACTERS.get(value, value)


def Decode(text):
    # Octal escapes encode bytes, not individual Unicode code points.
    raw = _ESCAPE.sub(Unescape, text.encode('utf-8', 'surrogateescape'))
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('mbcs' if os.name == 'nt' else 'utf-8', 'replace')


def AddLocation(output, item):
    # GDB 8 emits unlabelled sibling tuples for C++ overloads. Normalize
    # these to the locations list used by newer GDB versions.
    previous = output[-1] if isinstance(output, list) and output else output
    breakpoint = previous.get('bkpt') if isinstance(previous, dict) else None
    if not isinstance(breakpoint, dict) or not isinstance(item, dict):
        return False
    number = breakpoint.get('number')
    location = item.get('number')
    if not isinstance(number, str) or not isinstance(location, str) or not location.startswith(number + '.'):
        return False
    locations = breakpoint.setdefault('locations', [])
    if not isinstance(locations, list):
        raise ValueError('Invalid breakpoint locations')
    locations.append(item)
    return True


def Value(line, position):
    char = line[position]
    if char == '"':
        quoted = _QUOTED.match(line, position)
        if not quoted:
            raise ValueError('Unterminated MI string')
        return Decode(quoted.group(1)), quoted.end()
    if char not in '[{':
        raise ValueError('Expected MI value')
    close = ']' if char == '[' else '}'
    output = [] if char == '[' else {}
    position += 1
    while line[position] != close:
        field = _FIELD.match(line, position)
        item, position = Value(line, field.end() if field else position)
        if char == '{' and field:
            name = field.group(1)
            if name in output:
                if not isinstance(output[name], list):
                    output[name] = [output[name]]
                output[name].append(item)
            else:
                output[name] = item
        elif field:
            output.append({field.group(1): item})
        elif not AddLocation(output, item):
            if char == '{':
                raise ValueError('Expected MI field name')
            output.append(item)
        if line[position] == close:
            break
        if line[position] != ',':
            raise ValueError('Expected MI field separator')
        position += 1
    return output, position + 1


def Record(line):
    header = _HEADER.match(line)
    if header:
        token, kind = header.groups()
        rest = line[header.end():].rstrip('\r\n')
        if not rest and len(kind) > 1:
            return token, kind, {}
        if rest.startswith(',') and len(kind) > 1:
            rest = '{' + rest[1:] + '}'
        try:
            value, end = Value(rest, 0)
            if end == len(rest) and isinstance(value, str if len(kind) == 1 else dict):
                return token, kind, value
        except (ValueError, IndexError, RecursionError):
            pass
    return '', '', line


def Parse(line):
    """Return a record's kind and payload, or an empty kind and the original line."""
    return Record(line)[1:]


class Transport:
    """Serialize commands and keep asynchronous stops independent of replies."""
    def __init__(self, process):
        self.process = process
        self.output = None
        self.condition = threading.Condition()
        self.stops = deque()
        self.writes = queue.Queue()
        self.sequence = 0
        self.pending = None
        self.closed = False
        # Both pipes can block, including a full input pipe if GDB is stalled.
        for target in (self.Read, self.Write):
            threading.Thread(target=target, daemon=True).start()

    def End(self):
        with self.condition:
            if not self.closed:
                self.closed = True
                self.writes.put(None)
                self.condition.notify_all()

    def ReadRecord(self, raw):
        token, kind, fields = Record(raw.decode('utf-8', 'surrogateescape'))
        output = self.output
        if output is None or raw.rstrip() == b'(gdb)':
            return token, kind, fields
        if not kind:
            # A local executable can share GDB's output pipe. Its final write
            # need not end in a newline before a debugger notification.
            for match in _JOINED.finditer(raw, 1):
                suffix = raw[match.start():]
                token, kind, fields = Record(suffix.decode('utf-8', 'surrogateescape'))
                if kind:
                    output(raw[:match.start()])
                    raw = suffix
                    break
            else:
                output(raw)
        elif token and not kind.startswith('^'):
            # Async notifications from GDB have no command token. A numeric
            # prefix belongs to the executable's unterminated output.
            output(raw[:len(token)])
        if kind == '@':
            content = raw.rstrip(b'\r\n')[raw.index(b'@"') + 2:-1]
            output(_ESCAPE.sub(Unescape, content))
        return token, kind, fields

    def Read(self):
        try:
            for raw in iter(self.process.stdout.readline, b''):
                token, kind, fields = self.ReadRecord(raw)
                with self.condition:
                    if kind == '*stopped':
                        self.stops.append(fields)
                        self.condition.notify_all()
                    elif self.pending and self.reply is None:
                        if kind == '~':
                            self.console.append(fields)
                        elif kind.startswith('^') and token == self.pending:
                            self.reply = (kind, fields, ''.join(self.console))
                            self.condition.notify_all()
                if kind == '^exit':
                    return
        except (OSError, ValueError):
            pass
        finally:
            self.End()

    def Write(self):
        try:
            while True:
                item = self.writes.get()
                if item is None:
                    return
                token, data = item
                if self.pending != token:
                    continue
                while data:
                    count = self.process.stdin.write(data)
                    if not count:
                        return
                    data = data[count:]
                self.process.stdin.flush()
        except (OSError, ValueError):
            pass
        finally:
            self.End()

    def Await(self, ready, deadline):
        while not ready():
            if self.closed:
                raise EOFError('GDB closed its command pipe')
            remaining = 0.2 if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Timed out waiting for GDB')
            # Periodic wakeups keep Ctrl+C responsive on Windows.
            self.condition.wait(min(remaining, 0.2))

    def Command(self, command, timeout=10):
        if '\n' in command or '\r' in command or '\0' in command:
            raise ValueError('Expected one GDB/MI command')
        deadline = None if timeout is None else time.monotonic() + timeout
        with self.condition:
            self.Await(lambda: self.pending is None, deadline)
            if self.closed:
                raise EOFError('GDB closed its command pipe')
            self.sequence += 1
            self.pending = str(self.sequence)
            self.console = []
            self.reply = None
            try:
                self.writes.put((self.pending, (self.pending + command + '\n').encode('utf-8')))
                self.Await(lambda: self.reply is not None, deadline)
                return self.reply
            finally:
                self.pending = None
                self.condition.notify_all()

    def Wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        with self.condition:
            self.Await(lambda: self.stops, deadline)
            return self.stops.popleft()
