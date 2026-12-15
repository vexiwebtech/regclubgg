"""Stateful ClubGG framing decoder recovered from the installed hs_network build.

Only accepts frames with matching rolling header, deterministic padding and
checksum. Requires the stream from its first byte; never guesses past a gap.
"""
import hashlib
import struct

MASK = 0xffffffff
ADDERS = (0xabcdef12,0x829e351a,0x61c8ee2f,0xb4a307cf)
MULTIPLIERS = (0x1389,0x429d,0x15f,0xff67)


class DecodeError(ValueError):
    pass


class FSM:
    def __init__(self):
        self.states = [a ^ b for a,b in zip(ADDERS,MULTIPLIERS)]

    def advance(self, index):
        value = ((~self.states[index] + ADDERS[index])*MULTIPLIERS[index]) & MASK
        self.states[index] = value ^ (value >> 16)

    def apply(self, data, index):
        result = bytearray(data)
        for offset in range(0,len(data),4):
            key = struct.pack("<I",self.states[index])
            for j in range(min(4,len(data)-offset)):
                result[offset+j] ^= key[j]
            self.advance(index)
        return bytes(result)

    def set_state(self,a,b,c):
        self.states = [a&MASK,b&MASK,c&MASK,((a&b)|c)&MASK]


class HSRandom:
    def __init__(self,seed=0xb430e31a):
        self.set_seed(seed)

    def set_seed(self,seed):
        state = seed & MASK
        self.table = [0]*250
        for index in range(249,-1,-1):
            for _ in range(32):
                bit = state ^ (state >> 2)
                bit = state ^ (bit >> 2)
                bit = state ^ (bit >> 1)
                bit = state ^ (bit >> 1)
                bit = state ^ (bit >> 1)
                state = (((state >> 1)|(state << 31)) & 0xfffffffe) | (bit&1)
            self.table[index] = state & MASK
        keep, high = MASK, 0x80000000
        index = 3
        while high:
            self.table[index] = (self.table[index]&keep)|high
            keep >>= 1
            high >>= 1
            index += 7
        self.first, self.second = 0,103

    def generate(self):
        value = self.table[self.first] ^ self.table[self.second]
        self.table[self.first] = value
        self.first = (self.first+1)%250
        self.second = (self.second+1)%250
        return value

    def padding(self,length):
        return b"".join(struct.pack("<I",self.generate()) for _ in range((length+3)//4))[:length]


class FrameDecoder:
    def __init__(self,max_frame=1024*1024,check_random_padding=True):
        self.fsm = FSM()
        self.check_random_padding = check_random_padding
        self.random = HSRandom()
        self.buffer = bytearray()
        self.max_frame = max_frame
        self.failed = False

    def set_state(self,a,b,c,seed):
        self.fsm.set_state(a,b,c)
        self.random.set_seed(seed)

    def header_length(self):
        if len(self.buffer) < 12:
            return None
        first,second = struct.unpack_from("<II",self.buffer)
        if first ^ second != self.fsm.states[1]:
            raise DecodeError("Rolling header does not match; missing handshake or stream gap")
        length = (~(first ^ self.fsm.states[0])) & 0x7fffffff
        if not 13 <= length <= self.max_frame:
            raise DecodeError("Invalid frame length")
        return length

    def decode_frame(self,frame):
        padding_size = self.fsm.states[2]%11+1
        self.fsm.advance(2)
        header_size = 12+padding_size
        if len(frame)<header_size:
            raise DecodeError("Frame shorter than its padding")
        self.fsm.advance(0)
        self.fsm.advance(1)
        prefix = self.fsm.apply(frame[8:header_size],3)
        payload = self.fsm.apply(frame[header_size:],3)
        if self.check_random_padding and prefix[4:] != self.random.padding(padding_size):
            raise DecodeError("Deterministic padding check failed")
        plain = frame[:8]+b"\0"*4+prefix[4:]+payload
        expected = struct.unpack_from("<I",prefix)[0]
        digest_words = struct.unpack("<4I",hashlib.md5(plain).digest())
        # Native HSMd5.MD5Final XORs its four MD5 words; verified against real frames.
        checksum = digest_words[0]^digest_words[1]^digest_words[2]^digest_words[3]
        if checksum != expected:
            raise DecodeError("Frame checksum check failed")
        return payload

    def feed(self,data):
        if self.failed:
            raise DecodeError("Decoder stopped after an earlier integrity failure")
        self.buffer.extend(data)
        frames=[]
        try:
            while True:
                length=self.header_length()
                if length is None or len(self.buffer)<length:
                    break
                frame=bytes(self.buffer[:length])
                del self.buffer[:length]
                frames.append(self.decode_frame(frame))
        except DecodeError:
            self.failed=True
            raise
        return frames


def reverse_state(value,index):
    unmixed=value^(value>>16)
    multiplied=(unmixed*pow(MULTIPLIERS[index],-1,1<<32))&MASK
    return (~(multiplied-ADDERS[index]))&MASK


def recover_system_frame(data,max_search=1024,high_code=0xff00,plaintext_only=True,allowed_low=None):
    """Recover known-header frames and require the native checksum to match.

    Random-padding seed validation requires the session handshake and is not
    performed here. Message-schema validation is mandatory in the caller.
    """
    if len(data)<21:
        return []
    first,second=struct.unpack_from("<II",data)
    state1=first^second
    candidates=[]
    for length in range(21,min(len(data),max_search)+1):
        for padding in range(1,12):
            header=12+padding
            size=length-header
            if size<8:
                continue
            known=struct.pack("<HH",size,high_code)
            key=int.from_bytes(data[header:header+4],"little")^int.from_bytes(known,"little")
            if allowed_low is not None:
                if size < 10:
                    continue
                mixed=((~key+ADDERS[3])*MULTIPLIERS[3])&MASK
                second_key=mixed^(mixed>>16)
                second=int.from_bytes(data[header+4:header+8],"little")^second_key
                if second&0xffff not in allowed_low:
                    continue
                mixed=((~second_key+ADDERS[3])*MULTIPLIERS[3])&MASK
                third_key=mixed^(mixed>>16)
                flags=int.from_bytes(data[header+8:header+10],"little")^(third_key&0xffff)
                if flags not in (0,0x100):
                    continue
            for _ in range((padding+7)//4):
                key=reverse_state(key,3)
            fsm=FSM()
            fsm.states[3]=key
            prefix=fsm.apply(data[8:header],3)
            payload=fsm.apply(data[header:length],3)
            plain=data[:8]+b"\0"*4+prefix[4:]+payload
            expected=struct.unpack_from("<I",prefix)[0]
            words=struct.unpack("<4I",hashlib.md5(plain).digest())
            if expected != words[0]^words[1]^words[2]^words[3]:
                continue
            candidates.append({"frame_length":length,"payload":payload})
    return candidates
