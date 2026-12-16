"""Petits outils MP4 : lecture d'atomes, construction d'atomes, tables."""
import struct

CONTAINERS = {b'moov', b'trak', b'mdia', b'minf', b'stbl', b'edts', b'dinf', b'udta', b'mvex'}
BLOCK = 8192  # taille des blocs brouillés


def u32(b, o):
    return struct.unpack_from('>I', b, o)[0]


def u64(b, o):
    return struct.unpack_from('>Q', b, o)[0]


def p32(v):
    return struct.pack('>I', v)


def box(name: bytes, payload: bytes) -> bytes:
    return p32(8 + len(payload)) + name + payload


def full_box(name: bytes, payload: bytes, version=0, flags=0) -> bytes:
    return box(name, bytes([version]) + flags.to_bytes(3, 'big') + payload)


def children(buf, start, end):
    """Liste (pos, type, taille) des atomes entre start et end. Lève ValueError si incohérent."""
    out = []
    p = start
    while p + 8 <= end:
        size = u32(buf, p)
        typ = bytes(buf[p + 4:p + 8])
        hdr = 8
        if size == 1:
            size = u64(buf, p + 8)
            hdr = 16
        elif size == 0:
            size = end - p
        if size < hdr or p + size > end:
            raise ValueError(f'atome invalide à {p}')
        out.append((p, typ, size))
        p += size
    if p != end:
        raise ValueError('fin de conteneur incohérente')
    return out


def find_child(buf, start, end, name):
    for p, t, s in children(buf, start, end):
        if t == name:
            return p, s
    return None


def tree(buf, start, end):
    """Dictionnaire chemin -> (pos, taille) pour une arborescence MP4 intacte."""
    res = {}

    def walk(s, e, prefix):
        for p, t, size in children(buf, s, e):
            key = prefix + t.decode('latin1')
            res.setdefault(key, (p, size))
            if t in CONTAINERS:
                walk(p + 8, p + size, key + '/')
            elif t == b'meta':
                pass
    walk(start, end, '')
    return res


# ---- tables -------------------------------------------------------------------

def stts_box(runs):
    return full_box(b'stts', p32(len(runs)) + b''.join(p32(c) + p32(d) for c, d in runs))


def ctts_box(runs):
    return full_box(b'ctts', p32(len(runs)) + b''.join(p32(c) + struct.pack('>i', o) for c, o in runs))


def stss_box(keys):
    return full_box(b'stss', p32(len(keys)) + b''.join(p32(k) for k in keys))


def stsc_box(spc):
    """spc : nombre d'échantillons par chunk (liste) -> stsc RLE."""
    entries = []
    prev = None
    for i, n in enumerate(spc):
        if n != prev:
            entries.append((i + 1, n, 1))
            prev = n
    return full_box(b'stsc', p32(len(entries)) + b''.join(p32(a) + p32(b) + p32(c) for a, b, c in entries))


def stsz_box(sizes):
    return full_box(b'stsz', p32(0) + p32(len(sizes)) + b''.join(p32(s) for s in sizes))


def stco_box(offsets):
    if offsets and max(offsets) >= 1 << 32:
        return full_box(b'co64', p32(len(offsets)) + b''.join(struct.pack('>Q', o) for o in offsets))
    return full_box(b'stco', p32(len(offsets)) + b''.join(p32(o) for o in offsets))


def rle(values):
    runs = []
    for v in values:
        if runs and runs[-1][1] == v:
            runs[-1][0] += 1
        else:
            runs.append([1, v])
    return [(c, v) for c, v in runs]
