import importlib.util
import unittest

spec = importlib.util.spec_from_file_location("metadata_reader", "ops/inspect_club_protocol.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class MetadataTests(unittest.TestCase):
    def test_rejects_wrong_version_or_header(self):
        for data in (b"", b"x" * 256):
            with self.assertRaises(ValueError):
                module.inspect(data)

    def test_rejects_invalid_table_bounds(self):
        import struct
        data = bytearray(256)
        struct.pack_into("<II", data, 0, 0xfab11baf, 31)
        struct.pack_into("<II", data, 24, 1000, 10)
        with self.assertRaises(ValueError):
            module.inspect(data)
