"""Offline metadata-to-native method mapping and disassembly of an installed PE."""
import argparse
from bisect import bisect_right
import json
from pathlib import Path
import re
import struct
import capstone
import pefile


class NativeImage:
    def __init__(self, binary, metadata):
        self.binary = Path(binary).read_bytes()
        self.metadata = Path(metadata).read_bytes()
        self.pe = pefile.PE(data=self.binary, fast_load=True)
        self.base = self.pe.OPTIONAL_HEADER.ImageBase
        if struct.unpack_from("<II", self.metadata) != (0xfab11baf,31):
            raise ValueError("Only metadata v31 is supported")
        self.strings, self.string_size = self.table(24)
        self.types, self.type_size = self.table(160)
        methods, method_size = self.table(48)
        images, image_size = self.table(168)
        owners = {}
        image_names = []
        for index in range(image_size//40):
            offset = images+index*40
            name, _, start, count = struct.unpack_from("<IIII", self.metadata, offset)
            module = self.text(name)
            image_names.append(module)
            for type_index in range(start,start+count):
                owners[type_index] = module
        # Only examine valid data section pointers for CodeGenModule headers.
        strings = {}
        for name in image_names:
            start = 0
            needle = name.encode()+b"\0"
            while True:
                position = self.binary.find(needle,start)
                if position < 0:
                    break
                try:
                    strings[self.base+self.pe.get_rva_from_offset(position)] = name
                except pefile.PEFormatError:
                    pass
                start = position+1
        self.modules = {}
        for section in self.pe.sections:
            if section.Characteristics & 0x20000000:
                continue
            begin, end = section.PointerToRawData, section.PointerToRawData+section.SizeOfRawData
            for offset in range(begin, min(end,len(self.binary))-24, 8):
                address, count, pointers = struct.unpack_from("<QQQ",self.binary,offset)
                if address not in strings or not 0 < count < 1000000:
                    continue
                try:
                    location = self.offset(pointers)
                    if location+count*8 <= len(self.binary):
                        self.modules[strings[address]] = (count,pointers)
                except (ValueError, pefile.PEFormatError):
                    pass
        self.methods = []
        self.symbols = {}
        for index in range(method_size//36):
            offset = methods+index*36
            name, declaring = struct.unpack_from("<II",self.metadata,offset)
            token = struct.unpack_from("<I",self.metadata,offset+24)[0]
            if token >> 24 != 6:
                continue
            module = owners.get(declaring)
            if module not in self.modules:
                continue
            count, pointers = self.modules[module]
            rid = token & 0xffffff
            if not 0 < rid <= count:
                continue
            address = self.u64(pointers+(rid-1)*8)
            if not address:
                continue
            type_offset = self.types+declaring*88
            type_name, namespace = struct.unpack_from("<II",self.metadata,type_offset)
            qualified = ".".join(filter(None,(self.text(namespace),self.text(type_name),self.text(name))))
            method = {"name":qualified,"address":address,"rva":address-self.base,"module":module,"metadata_index":index}
            self.methods.append(method)
            self.symbols.setdefault(address,[]).append(qualified)
        self.addresses = sorted(self.symbols)
        self.md = capstone.Cs(capstone.CS_ARCH_X86,capstone.CS_MODE_64)
        self.md.detail = True
        self.pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_EXCEPTION"]])
        self.ranges = [(entry.struct.BeginAddress,entry.struct.EndAddress) for entry in self.pe.DIRECTORY_ENTRY_EXCEPTION]
        self.starts = [a for a,b in self.ranges]

    def table(self, offset):
        return struct.unpack_from("<II",self.metadata,offset)

    def text(self, index):
        if index >= self.string_size:
            return "?"
        end = self.metadata.find(b"\0",self.strings+index,self.strings+self.string_size)
        return self.metadata[self.strings+index:end].decode("utf-8",errors="replace")

    def offset(self, address):
        if address < self.base:
            raise ValueError("Not an image address")
        return self.pe.get_offset_from_rva(address-self.base)

    def u64(self, address):
        return struct.unpack_from("<Q",self.binary,self.offset(address))[0]

    def disassemble(self, address, limit=12000):
        rva = address-self.base
        index = bisect_right(self.starts,rva)-1
        size = 512
        if index >= 0 and self.ranges[index][0] <= rva < self.ranges[index][1]:
            size = self.ranges[index][1]-rva
        next_method = bisect_right(self.addresses,address)
        if next_method < len(self.addresses):
            size = self.addresses[next_method]-address
        size = min(size,limit)
        offset = self.offset(address)
        lines = []
        for ins in self.md.disasm(self.binary[offset:offset+size],address):
            annotation = []
            for operand in ins.operands:
                if operand.type == capstone.x86.X86_OP_IMM and ins.mnemonic in ("call","jmp"):
                    annotation += self.symbols.get(operand.imm,[])
            lines.append(f"{ins.address:016x}  {ins.mnemonic:8} {ins.op_str}" + (" ; "+" | ".join(annotation[:5]) + (" ..." if len(annotation)>5 else "") if annotation else ""))
        return lines


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--binary",default=r"C:\Program Files\ClubGG\GameAssembly.dll")
    parser.add_argument("--metadata",default=r"C:\Program Files\ClubGG\ClubGG_Data\il2cpp_data\Metadata\global-metadata.dat")
    parser.add_argument("--indices",default="",help="Comma-separated global metadata method indices")
    parser.add_argument("--match",default=r"hs_network\.ls_handler\.(send_ScramblePacket|OnSecretNumRes|process_packet|OnReceive)")
    parser.add_argument("--out",type=Path,default=Path(__file__).resolve().parent/"native_analysis")
    args=parser.parse_args()
    image=NativeImage(args.binary,args.metadata)
    args.out.mkdir(exist_ok=True)
    indices={int(value) for value in args.indices.split(",") if value}
    selected=[m for m in image.methods if m["metadata_index"] in indices] if indices else [m for m in image.methods if re.search(args.match,m["name"])]
    for method in selected:
        target=args.out/(re.sub(r"[^A-Za-z0-9_.-]","_",method["name"])+"_"+hex(method["rva"])+".asm.txt")
        target.write_text("\n".join(image.disassemble(method["address"])),encoding="utf-8")
    (args.out/"method_index.json").write_text(json.dumps(selected,indent=2))
    print(json.dumps({"mapped_modules":len(image.modules),"mapped_methods":len(image.methods),"selected_methods":len(selected),"output":str(args.out)}))
