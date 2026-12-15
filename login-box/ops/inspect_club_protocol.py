"""Read installed IL2CPP v31 message field metadata without modifying the client."""
import argparse
import hashlib
import json
import struct
from pathlib import Path

MESSAGES = {
    "P_Club_Join_REQ", "P_Club_Join_RES", "P_Club_Join_Approve_INFO",
    "P_Club_Join_INFO", "P_Club_Leave_Club_REQ", "P_Club_Leave_Club_RES",
}


def inspect(data):
    if len(data) < 256 or struct.unpack_from("<II", data) != (0xfab11baf, 31):
        raise ValueError("Expected an IL2CPP version 31 metadata file")
    def table(header, stride):
        offset, size = struct.unpack_from("<II", data, header)
        if size % stride or offset + size > len(data):
            raise ValueError("Invalid metadata table bounds")
        return offset, size
    strings, string_size = table(24, 1)
    fields, field_size = table(96, 12)
    types, type_size = table(160, 88)
    def text(index):
        if index >= string_size:
            raise ValueError("Invalid metadata string index")
        end = data.find(b"\0", strings + index, strings + string_size)
        if end < 0:
            raise ValueError("Unterminated metadata string")
        return data[strings+index:end].decode("utf-8")
    output = {}
    for offset in range(types, types + type_size, 88):
        name = text(struct.unpack_from("<I", data, offset)[0])
        if name not in MESSAGES:
            continue
        start = struct.unpack_from("<I", data, offset+32)[0]
        count = struct.unpack_from("<H", data, offset+68)[0]
        if start + count > field_size // 12:
            raise ValueError("Invalid metadata field range")
        values = []
        for index in range(start, start+count):
            name_index, type_index, token = struct.unpack_from("<III", data, fields+index*12)
            if token >> 24 != 4:
                raise ValueError("Unexpected field token; metadata layout mismatch")
            values.append({"name":text(name_index), "type_index":type_index})
        output[name] = values
    return {"metadata_version":31, "metadata_sha256":hashlib.sha256(data).hexdigest(), "messages":output, "wire_decoder_available":False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("metadata", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    result = json.dumps(inspect(args.metadata.read_bytes()), indent=2)
    if args.out:
        args.out.write_text(result, encoding="utf-8")
    else:
        print(result)
