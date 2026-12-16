"""Preserve the command terminal across layout changes using a VT emulator."""
import pyte
from wcwidth import wcswidth


class CommandScreen(pyte.HistoryScreen):
    def report_device_status(self, mode):
        if mode == 6 and self.margins is None and pyte.modes.DECOM in self.mode:
            # Origin mode without explicit margins starts at the top of the screen.
            self.write_process_input('\x1b[{};{}R'.format(self.cursor.y + 1, min(self.cursor.x + 1, self.columns)))
        else:
            super().report_device_status(mode)


class OutputHistory:
    def __init__(self, columns, rows, limit=10000):
        self.screen = CommandScreen(columns, rows, history=limit)
        self.stream = pyte.ByteStream(self.screen)

    def Feed(self, data):
        self.stream.feed(data)

    def Tail(self, limit=100):
        lines = list(self.screen.history.top) + [self.screen.buffer[index] for index in range(self.screen.lines)]
        result = [''.join(cell.data for _, cell in self.VisibleCells(line)).rstrip() for line in lines]
        while result and not result[-1]:
            result.pop()
        return '\n'.join(result[-limit:])

    def Resize(self, columns, rows):
        screen = self.screen
        if screen.columns == columns and screen.lines == rows:
            return
        previous = list(screen.history.top)
        cursor = len(previous) + screen.cursor.y
        last = screen.cursor.y
        for row in range(screen.lines):
            if any(cell.data.strip() for cell in screen.buffer[row].values()):
                last = max(last, row)
        previous.extend(screen.buffer[row] for row in range(last + 1))
        if columns != screen.columns:
            edge = min(columns, screen.columns) - 1
            for line in previous:
                for column in tuple(line):
                    if column > edge:
                        del line[column]
                cell = line.get(edge)
                if cell is not None and wcswidth(cell.data) == 2:
                    line[edge] = cell._replace(data=' ')
        start = min(cursor, max(0, len(previous) - rows))
        screen.columns, screen.lines = columns, rows
        screen.buffer.clear()
        for index, line in enumerate(previous[start:start + rows]):
            screen.buffer[index] = line
        screen.history.top.clear()
        screen.history.top.extend(previous[:start])
        screen.history.bottom.clear()
        screen.history = screen.history._replace(position=screen.history.size)
        screen.cursor.y = cursor - start
        screen.cursor.x = min(screen.cursor.x, columns)
        screen.set_margins()
        screen.dirty.update(range(rows))

    def VisibleCells(self, line):
        default = self.screen.default_char
        columns = self.screen.columns
        column = 0
        while column < columns:
            cell = line.get(column, default)
            if not cell.data:
                cell = cell._replace(data=' ')
            elif wcswidth(cell.data) == 2:
                if column + 1 < columns and not line.get(column + 1, default).data:
                    yield column, cell
                    column += 2
                    continue
                cell = cell._replace(data=' ')
            yield column, cell
            column += 1

    @staticmethod
    def Style(cell):
        from source_theme import ColorIndex
        codes = ['0']
        for attribute, code in (('bold', '1'), ('italics', '3'), ('underscore', '4'), ('reverse', '7'), ('strikethrough', '9')):
            if getattr(cell, attribute, False):
                codes.append(code)
        names = {'black': 0, 'red': 1, 'green': 2, 'brown': 3, 'blue': 4, 'magenta': 5, 'cyan': 6, 'white': 7}
        for value, base, extended in ((cell.fg, 30, 38), (cell.bg, 40, 48)):
            if value in names:
                codes.append(str(base + names[value]))
            elif value != 'default' and len(value) == 6:
                try:
                    codes.extend([str(extended), '5', str(ColorIndex(value))])
                except ValueError:
                    pass
        return '\x1b[' + ';'.join(codes) + 'm'

    def Render(self, top, rows=None):
        screen = self.screen
        last = screen.columns - 1
        output = []
        indices = range(screen.lines) if rows is None else sorted(rows)
        for index in indices:
            output.append('\x1b[{};1H'.format(top + index))
            line = screen.buffer[index]
            last_attrs = None
            for _, cell in self.VisibleCells(line):
                attrs = cell[1:]
                if attrs != last_attrs:
                    output.append(self.Style(cell))
                    last_attrs = attrs
                output.append(cell.data)
        cursor_row = top + screen.cursor.y
        output.append('\x1b[0m\x1b[{};{}H'.format(cursor_row, min(screen.cursor.x, last) + 1))
        if screen.cursor.x >= screen.columns:
            line = screen.buffer[screen.cursor.y]
            column, cell = list(self.VisibleCells(line))[-1]
            if column != last:
                output.append('\x1b[{};{}H'.format(cursor_row, column + 1))
            output.append(self.Style(cell) + cell.data)
        output.append(self.Style(screen.cursor.attrs))
        return ''.join(output)
