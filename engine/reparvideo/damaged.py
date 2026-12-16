"""Analyse d'un MP4 dont des blocs de 8 Ko sont brouillés.

On ne fait confiance à rien dans le premier bloc : chaque table d'index (stsz, stco, stsc, ctts...)
est retrouvée par sa signature, validée entrée par entrée, et les entrées situées dans un bloc
brouillé sont marquées inconnues (None) pour être recalculées ensuite.
"""
import os
import struct

from .mp4 import BLOCK, u32, u64

TABLES = (b'stts', b'stss', b'ctts', b'stsc', b'stsz', b'stco', b'co64')
READ_LIMIT = 256 * 1024 * 1024


class RepairError(Exception):
    """Erreur affichable à l'utilisateur."""


class Table:
    def __init__(self, name, pos, size):
        self.name, self.pos, self.size = name, pos, size
        self.entries = []        # valeurs (tuple ou int) ou None si brouillée
        self.entry_pos = []      # (debut, fin) en octets de chaque entrée
        self.sample_size = 0     # stsz uniquement


def file_kind(path):
    """'empty', 'ok', 'damaged' ou 'unknown' (lecture rapide de l'en-tête)."""
    size = os.path.getsize(path)
    if size == 0:
        return 'empty'
    with open(path, 'rb') as f:
        head = f.read(64)
    if len(head) >= 8 and head[4:8] in (b'ftyp', b'moov', b'free', b'mdat', b'wide', b'skip'):
        return 'ok'
    return 'damaged'


class Damaged:
    def __init__(self, path):
        self.path = path
        self.filesize = os.path.getsize(path)
        with open(path, 'rb') as f:
            self.buf = f.read(min(self.filesize, READ_LIMIT))
        self._find_mdat()
        self._find_tables()
        self._bad_blocks()
        self._split_tracks()
        for g in (self.video, self.audio):
            self._recover_stco(g)
        self._recover_stts(self.audio)

    # ------------------------------------------------------------------ mdat
    def _find_mdat(self):
        b = self.buf
        i = BLOCK - 4
        while True:
            i = b.find(b'mdat', i)
            if i < 0:
                raise RepairError("Données vidéo (mdat) introuvables : fichier non pris en charge.")
            h = i - 4
            size = u32(b, h)
            if size == 1 and h + 16 <= len(b):
                size = u64(b, h + 8)
                data = h + 16
            else:
                data = h + 8
            if size >= 8 and h + size >= self.filesize and data <= self.filesize:
                self.mdat_pos, self.mdat_data = h, data
                self.mdat_end = h + size
                self.truncated = h + size > self.filesize
                return
            i += 1

    # ---------------------------------------------------------------- tables
    def _find_tables(self):
        b, end = self.buf, self.mdat_pos
        found = []
        for name in TABLES:
            i = 0
            while True:
                i = b.find(name, i, end)
                if i < 0:
                    break
                h = i - 4
                i += 1
                if h < 0 or h // BLOCK == 0:
                    continue
                t = self._parse_table(name, h)
                if t:
                    found.append(t)
        found.sort(key=lambda t: t.pos)
        # supprime les chevauchements (faux positifs à l'intérieur d'une autre table)
        clean = []
        for t in found:
            if clean and t.pos < clean[-1].pos + clean[-1].size:
                continue
            clean.append(t)
        self.tables = clean
        # marqueurs de pistes
        self.markers = []
        for kind in (b'vide', b'soun'):
            i = 0
            while True:
                i = b.find(b'hdlr', i, end)
                if i < 0:
                    break
                if b[i + 12:i + 16] == kind and (i - 4) // BLOCK != 0:
                    self.markers.append((i - 4, kind.decode()))
                i += 1
        for kind, fourccs in (('vide', (b'hev1', b'hvc1', b'avc1', b'vmhd')), ('soun', (b'mp4a', b'smhd'))):
            for fc in fourccs:
                i = b.find(fc, BLOCK, end)
                if i > 0:
                    self.markers.append((i - 4, kind))
        self.markers.sort()

    def _parse_table(self, name, h):
        b = self.buf
        if h + 16 > self.mdat_pos:
            return None
        size = u32(b, h)
        version, flags = b[h + 8], int.from_bytes(b[h + 9:h + 12], 'big')
        if flags != 0 or version not in ((0, 1) if name == b'ctts' else (0,)):
            return None
        t = Table(name.decode(), h, size)
        if name == b'stsz':
            t.sample_size, n = u32(b, h + 12), u32(b, h + 16)
            start, esz = h + 20, 4
            if t.sample_size:
                n = 0
        else:
            n = u32(b, h + 12)
            start = h + 16
            esz = {b'stts': 8, b'ctts': 8, b'stsc': 12, b'stss': 4, b'stco': 4, b'co64': 8}[name]
        if size != start - h + n * esz or h + size > self.mdat_pos:
            return None
        t.count = n
        fmt = {4: '>I', 8: '>II', 12: '>III'}[esz]
        if name == b'co64':
            fmt = '>Q'
        if name == b'ctts' and version == 1:
            fmt = '>Ii'
        for k in range(n):
            p = start + k * esz
            v = struct.unpack_from(fmt, b, p)
            t.entries.append(v[0] if len(v) == 1 else v)
            t.entry_pos.append((p, p + esz - 1))
        return t

    # ------------------------------------------------------------ blocs brouillés
    def _bad_blocks(self):
        """Un bloc est brouillé si au moins un quart des entrées de table qu'il contient sont aberrantes."""
        lo, hi = self.mdat_data, self.mdat_end
        stats = {}  # bloc -> [aberrantes, total]
        for t in self.tables:
            e = t.entries
            for k, v in enumerate(e):
                if t.name in ('stco', 'co64'):
                    bad = not lo <= v < hi or (k and lo <= e[k - 1] < hi and e[k - 1] >= v)
                elif t.name == 'stsz':
                    bad = not 0 < v < 32 * 1024 * 1024
                elif t.name == 'stsc':
                    fc, spc, sdi = v
                    bad = not (1 <= spc <= 1_000_000 and sdi == 1 and fc >= 1) or (k and e[k - 1][0] >= fc)
                elif t.name in ('stts', 'ctts'):
                    c, d = v
                    bad = not (1 <= c <= 10_000_000 and -(1 << 24) < d < (1 << 24))
                else:  # stss
                    bad = v < 1 or (k and e[k - 1] >= v)
                st = stats.setdefault(t.entry_pos[k][0] // BLOCK, [0, 0])
                st[0] += bool(bad)
                st[1] += 1
        self.bad = {0} | {blk for blk, (nb, tot) in stats.items() if nb and nb * 4 >= tot}
        for t in self.tables:
            for k, (a, z) in enumerate(t.entry_pos):
                if a // BLOCK in self.bad or z // BLOCK in self.bad:
                    t.entries[k] = None

    def is_bad(self, start, end):
        """Vrai si l'intervalle d'octets [start, end) touche un bloc brouillé."""
        return any(k in self.bad for k in range(start // BLOCK, (end - 1) // BLOCK + 1))

    # ------------------------------------------------------------------ pistes
    def _split_tracks(self):
        # nouvelle piste si une table se répète, ou si un marqueur de piste les sépare
        split = []
        for t in self.tables:
            if split:
                cur = split[-1]
                repeat = any(x.name == t.name or {x.name, t.name} == {'stco', 'co64'} for x in cur)
                marker = any(cur[-1].pos < m[0] < t.pos for m in self.markers)
                if not (repeat or marker):
                    cur.append(t)
                    continue
            split.append([t])
        self.groups = []
        for g in split:
            d = {t.name: t for t in g}
            if 'co64' in d:
                d['stco'] = d.pop('co64')
            kind = None
            before = [m for m in self.markers if m[0] < g[0].pos]
            if before:
                kind = before[-1][1]
            self.groups.append({'tables': d, 'kind': kind, 'pos': g[0].pos, 'end': g[-1].pos + g[-1].size})
        if len(self.groups) != 2:
            raise RepairError(f"Structure inattendue ({len(self.groups)} pistes trouvées au lieu de 2).")
        a, b = self.groups
        if a['kind'] == b['kind']:
            # le marqueur vidéo est en général dans le bloc brouillé : la 1re piste n'en a pas
            if b['kind'] == 'soun':
                a['kind'] = 'vide'
            elif b['kind'] == 'vide':
                a['kind'] = 'soun'
        if a['kind'] is None:
            a['kind'] = 'soun' if b['kind'] == 'vide' else 'vide'
        if b['kind'] is None:
            b['kind'] = 'soun' if a['kind'] == 'vide' else 'vide'
        if {a['kind'], b['kind']} != {'vide', 'soun'}:
            raise RepairError("Impossible d'identifier les pistes audio et vidéo.")
        self.video = a if a['kind'] == 'vide' else b
        self.audio = b if a['kind'] == 'vide' else a
        self.video_first = a is self.video

    def _recover_stco(self, g):
        """Table stco dont l'en-tête est brouillé : on la retrouve juste après stsz, en déduisant
        le nombre de morceaux de stsc et stsz."""
        t = g['tables']
        if 'stco' in t or 'stsz' not in t or 'stsc' not in t:
            return
        stsz, stsc = t['stsz'], t['stsc']
        if any(e is None for e in stsc.entries) or not stsc.entries:
            return
        n_samples = stsz.count
        ent = stsc.entries
        used = sum((ent[k + 1][0] - ent[k][0]) * ent[k][1] for k in range(len(ent) - 1))
        rest = n_samples - used
        if rest < 0 or rest % ent[-1][1]:
            return
        n_chunks = ent[-1][0] - 1 + rest // ent[-1][1]
        h = stsz.pos + stsz.size
        end = h + 16 + 4 * n_chunks
        if end > self.mdat_pos:
            return
        tab = Table('stco', h, end - h)
        tab.count = n_chunks
        lo, hi = self.mdat_data, self.mdat_end
        good = 0
        for k in range(n_chunks):
            p = h + 16 + 4 * k
            tab.entry_pos.append((p, p + 3))
            if self.is_bad(p, p + 4):
                tab.entries.append(None)
            else:
                v = u32(self.buf, p)
                tab.entries.append(v if lo <= v < hi else None)
                good += v is not None
        vals = [v for v in tab.entries if v is not None]
        if len(vals) < n_chunks // 2 or any(b <= a for a, b in zip(vals, vals[1:])):
            return
        t['stco'] = tab
        g['end'] = max(g['end'], end)

    def _recover_stts(self, g):
        """stts dont l'en-tête est brouillé : on relit à rebours les entrées intactes qui précèdent stsc."""
        t = g['tables']
        if 'stts' in t or 'stsc' not in t or 'stsz' not in t:
            return
        n = t['stsz'].count
        p = t['stsc'].pos
        tail, total = [], 0
        while p - 8 >= 0 and not self.is_bad(p - 8, p):
            c, dlt = u32(self.buf, p - 8), u32(self.buf, p - 4)
            if not (1 <= c <= n and 1 <= dlt <= 1 << 20) or total + c > n:
                return  # on a atteint l'en-tête intact ? alors la table aurait été trouvée : abandon
            tail.insert(0, ((p - 8, p - 1), (c, dlt)))
            total += c
            p -= 8
        if not tail or not self.is_bad(p - 8, p):
            return
        tab = Table('stts', p, 0)
        tab.count = len(tail) + 1
        tab.entries = [None] + [e for _, e in tail]
        tab.entry_pos = [(p - 8, p - 1)] + [pos for pos, _ in tail]
        t['stts'] = tab

    def describe(self):
        out = []
        for g in (self.video, self.audio):
            parts = []
            for n, t in g['tables'].items():
                miss = sum(1 for e in t.entries if e is None)
                parts.append(f"{n}[{t.count}{'' if not miss else f', {miss} brouillées'}]")
            out.append(f"{g['kind']}: " + ' '.join(parts))
        return ' | '.join(out)
