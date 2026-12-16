"""Lecture/écriture bit à bit et gestion des octets d'échappement (H.264 / HEVC)."""


def unescape(nal: bytes) -> bytearray:
    """Retire les octets 0x03 d'émulation (00 00 03 -> 00 00)."""
    out, zeros = bytearray(), 0
    for b in nal:
        if zeros >= 2 and b == 3:
            zeros = 0
            continue
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return out


def escape(rbsp: bytes) -> bytes:
    """Ajoute les octets 0x03 d'émulation."""
    out, zeros = bytearray(), 0
    for b in rbsp:
        if zeros >= 2 and b <= 3:
            out.append(3)
            zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


class BitReader:
    def __init__(self, data: bytes):
        self.bits = ''.join(f'{b:08b}' for b in data)
        self.pos = 0

    def u(self, n: int) -> int:
        if n == 0:
            return 0
        if self.pos + n > len(self.bits):
            raise ValueError('fin des données')
        v = int(self.bits[self.pos:self.pos + n], 2)
        self.pos += n
        return v

    def ue(self) -> int:
        zeros = 0
        while self.bits[self.pos] == '0':
            zeros += 1
            self.pos += 1
            if zeros > 31:
                raise ValueError('ue invalide')
        self.pos += 1
        return (1 << zeros) - 1 + self.u(zeros)

    def se(self) -> int:
        k = self.ue()
        return (k + 1) // 2 if k % 2 else -(k // 2)


def ue_bits(v: int) -> str:
    v += 1
    b = f'{v:b}'
    return '0' * (len(b) - 1) + b


def bits_to_rbsp(bits: str) -> bytes:
    """Remet le bit de fin (rbsp_trailing_bits) et complète à l'octet."""
    bits = bits.rstrip('0')
    if not bits.endswith('1'):
        raise ValueError('rbsp sans bit de fin')
    bits += '0' * (-len(bits) % 8)
    return bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits), 8))
