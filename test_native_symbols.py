"""Native stepping discovery without executing Python expressions."""
import ctypes
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import types
import unittest

from native_symbols import LoadedImages, StepTarget, TextRva


class NativeSymbolTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def Target(self, source, **bindings):
        path = self.root / ('line{}.py'.format(len(list(self.root.iterdir()))))
        path.write_text(source)
        code = compile(source, str(path), 'exec')
        frame = types.SimpleNamespace(f_code=code, f_lineno=1, f_locals=bindings, f_globals={})
        return StepTarget(frame)

    def test_no_python_side_effects(self):
        events = []

        class Trap:
            @property
            def func(self):
                events.append('property')

            def __getattr__(self, name):
                events.append('getattr')

            def __getitem__(self, name):
                events.append('getitem')

            def __call__(self):
                events.append('call')

        for expression in ('x.func()', 'x.other()', 'x["func"]()', 'x().func()', 'x()'):
            self.assertIsNone(self.Target(expression, x=Trap()))
        self.assertEqual(events, [])
        callback = ctypes.CFUNCTYPE(ctypes.c_int)(lambda: 3)
        self.assertIsNone(self.Target('x()', x=callback))

    def test_pe_offset_uses_section_rva(self):
        image = self.root / 'fixture.dll'
        data = bytearray(128 + 24 + 240 + 80)
        data[:2] = b'MZ'
        struct.pack_into('<I', data, 60, 128)
        struct.pack_into('<4sHH12xH', data, 128, b'PE\0\0', 0x8664, 2, 240)
        struct.pack_into('<8sII', data, len(data) - 40, b'.text', 1234, 0x5000)
        image.write_bytes(data)
        self.assertEqual(TextRva(str(image)), 0x5000)
        image.write_bytes(data[:-1])
        self.assertIsNone(TextRva(str(image)))

    @unittest.skipUnless(shutil.which('gcc'), 'gcc required')
    def test_direct_export_and_alias(self):
        source = self.root / 'sample.c'
        source.write_text('int FilterSample(int x) { return 2 * x; }\n')
        windows = sys.platform == 'win32'
        library = self.root / ('signal test.dll' if windows else 'signal test.so')
        subprocess.check_call(['gcc', '-shared', '-g', '-O0'] + ([] if windows else ['-fPIC']) +
                              [str(source), '-o', str(library)])
        lib = ctypes.CDLL(str(library))
        if windows:
            import _ctypes
            self.addCleanup(_ctypes.FreeLibrary, lib._handle)
        function = lib['FilterSample']
        address = ctypes.c_void_p.from_buffer_copy(function).value
        expected = ('FilterSample', address, str(library.resolve()))
        for expression in ('answer = lib.FilterSample(13)', "lib['FilterSample'](4)",
                           'result = lib.FilterSample(\n    2\n)', 'fun(2)',
                           'obj.lib.FilterSample(13)', 'print(lib.FilterSample(3))'):
            with self.subTest(expression=expression):
                result = self.Target(expression, lib=lib, fun=function,
                                     obj=types.SimpleNamespace(lib=lib))
                self.assertEqual(result, expected)
        self.assertNotIn('FilterSample', vars(lib))
        self.assertNotIn(id(function), function._objects)
        for expression in ('x = lambda: lib.FilterSample(3)', 'False and fun(3)',
                           'fun(3) if False else 0', 'call(); fun(3)', 'fun(call())'):
            self.assertIsNone(self.Target(expression, lib=lib, fun=function, call=lambda: 4))
        self.assertIsNone(self.Target('lib.Missing(1)', lib=lib))
        self.assertEqual(lib.FilterSample(11), 22)
        self.assertEqual(self.Target('lib.FilterSample(2)', lib=lib), expected)
        if windows:
            images = {os.path.normcase(k): v for k, v in LoadedImages().items()}
            text = images[os.path.normcase(str(library))]
            self.assertEqual(text, lib._handle + TextRva(str(library)))
            self.assertLessEqual(text, address)
        else:
            self.assertEqual(LoadedImages(), {})


if __name__ == '__main__':
    unittest.main()
