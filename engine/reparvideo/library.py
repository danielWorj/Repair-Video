"""Bibliothèque de modèles : fichiers MP4 sains d'où l'on reprend les en-têtes."""
import json
import os
import re

from .mp4 import CONTAINERS, children, u32

CACHE_VERSION = 2


def read_moov(path):
    """Renvoie (ftyp, moov) bruts d'un MP4 sain, ou None."""
    size = os.path.getsize(path)
    ftyp = moov = None
    with open(path, 'rb') as f:
        pos = 0
        while pos + 8 <= size:
            f.seek(pos)
            hdr = f.read(16)
            if len(hdr) < 8:
                break
            s, t = u32(hdr, 0), hdr[4:8]
            if s == 1:
                s = int.from_bytes(hdr[8:16], 'big')
            elif s == 0:
                s = size - pos
            if s < 8:
                return None
            if t == b'ftyp':
                f.seek(pos)
                ftyp = f.read(s)
            elif t == b'moov':
                if s > 256 * 1024 * 1024:
                    return None
                f.seek(pos)
                moov = f.read(s)
            pos += s
            if ftyp is not None and moov is not None:
                break
    if moov is None:
        return None
    return ftyp or b'', moov


class Trak:
    """Atomes utiles d'une piste d'un fichier sain."""

    def __init__(self, buf, pos, size):
        self.raw = bytes(buf[pos:pos + size])
        self.atoms = {}
        self.positions = {}
        self.track_id = None

        def walk(s, e, prefix):
            for p, t, sz in children(buf, s, e):
                key = prefix + t.decode('latin1')
                if key not in self.atoms:
                    self.positions[key] = (p, sz)
                    big = t in (b'stsz', b'stco', b'co64', b'ctts', b'stsc', b'stss', b'sdtp') and sz > 64
                    self.atoms[key] = bytes(buf[p:p + (24 if big else sz)]) if t not in CONTAINERS else b''
                if t in CONTAINERS:
                    walk(p + 8, p + sz, key + '/')
        walk(pos + 8, pos + size, '')
        hd = self.atoms.get('mdia/hdlr', b'')
        self.kind = hd[16:20].decode('latin1') if hd else ''
        mdhd = self.atoms.get('mdia/mdhd')
        v = mdhd[8]
        self.timescale = u32(mdhd, 20 if v == 0 else 28)
        tk = self.atoms['tkhd']
        self.track_id = u32(tk, 20 if tk[8] == 0 else 28)
        stsd = self.atoms['mdia/minf/stbl/stsd']
        self.entry = stsd[16:16 + u32(stsd, 16)]       # première entrée (hev1/avc1/mp4a...)
        self.fourcc = self.entry[4:8]
        stts = self.atoms.get('mdia/minf/stbl/stts', b'')
        self.delta = u32(stts, 20) if len(stts) >= 24 and u32(stts, 12) else 0
        self.has_ctts = 'mdia/minf/stbl/ctts' in self.atoms
        stsz = self.atoms.get('mdia/minf/stbl/stsz', b'')
        self.samples = u32(stsz, 16) if len(stsz) >= 20 else 0

    def config(self):
        """(fourcc, charge utile) de hvcC/avcC dans l'entrée vidéo."""
        e = self.entry
        p = 8 + 78
        while p + 8 <= len(e):
            s, t = u32(e, p), e[p + 4:p + 8]
            if t in (b'hvcC', b'avcC'):
                return t, e[p + 8:p + s]
            if s < 8:
                break
            p += s
        return None, None


class Template:
    def __init__(self, path):
        self.path = path
        got = read_moov(path)
        if not got:
            raise ValueError('pas de moov')
        self.ftyp, moov = got
        self.mvhd = None
        self.udta = None
        self.traks = []
        for p, t, s in children(moov, 8, len(moov)):
            if t == b'mvhd':
                self.mvhd = bytes(moov[p:p + s])
            elif t == b'trak':
                self.traks.append(Trak(moov, p, s))
            elif t == b'udta':
                self.udta = bytes(moov[p:p + s])
        self.video = next((t for t in self.traks if t.kind == 'vide'), None)
        self.audio = next((t for t in self.traks if t.kind == 'soun'), None)
        if not self.video:
            raise ValueError('pas de piste vidéo')
        cf, raw = self.video.config()
        if not cf:
            raise ValueError('codec vidéo non pris en charge')
        from .codecs import DecoderConfig
        self.config = DecoderConfig(cf, raw)

    @property
    def fps(self):
        v = self.video
        return v.timescale / v.delta if v.delta else 0

    def info(self):
        return {
            'codec': self.config.codec,
            'fourcc': self.video.fourcc.decode('latin1'),
            'width': self.config.width, 'height': self.config.height,
            'timescale': self.video.timescale, 'delta': self.video.delta,
            'ctts': self.video.has_ctts,
            'audio': self.audio.fourcc.decode('latin1') if self.audio else None,
            'audio_rate': self.audio.timescale if self.audio else None,
        }


def series_key(path):
    name = os.path.basename(path)
    m = re.match(r'(.+?)(?:_\[|_S\d|\s*-?\s*S\d|_\d{3,4}P)', name)
    return (m.group(1) if m else os.path.splitext(name)[0]).lower()


def label_height(path):
    m = re.search(r'(\d{3,4})[Pp]\b|_(\d{3,4})P', os.path.basename(path))
    if m:
        return int(m.group(1) or m.group(2))
    return None


class Library:
    def __init__(self, dirs, cache_path=None, progress=None):
        self.dirs = [d for d in dirs if d and os.path.isdir(d)]
        self.cache_path = cache_path
        self.entries = {}
        self._load_cache()
        self.scan(progress)

    def _load_cache(self):
        try:
            with open(self.cache_path, encoding='utf-8') as f:
                data = json.load(f)
            if data.get('version') == CACHE_VERSION:
                self.cache = data['files']
                return
        except (OSError, ValueError, TypeError):
            pass
        self.cache = {}

    def _save_cache(self):
        if not self.cache_path:
            return
        try:
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            with open(self.cache_path, 'w', encoding='utf-8') as f:
                json.dump({'version': CACHE_VERSION, 'files': self.cache}, f)
        except OSError:
            pass

    def scan(self, progress=None):
        from .damaged import file_kind
        files = []
        for d in self.dirs:
            for root, _, names in os.walk(d):
                for n in names:
                    if n.lower().endswith(('.mp4', '.m4v', '.mov')) and '_repare' not in n.lower():
                        files.append(os.path.join(root, n))
        for i, f in enumerate(files):
            if progress:
                progress(i, len(files))
            try:
                st = os.stat(f)
            except OSError:
                continue
            key = os.path.normcase(os.path.abspath(f))
            c = self.cache.get(key)
            if c and c['size'] == st.st_size and c['mtime'] == st.st_mtime:
                if c['info']:
                    self.entries[key] = c['info']
                continue
            info = None
            try:
                if file_kind(f) == 'ok':
                    info = Template(f).info()
            except Exception:
                info = None
            self.cache[key] = {'size': st.st_size, 'mtime': st.st_mtime, 'info': info}
            if info:
                self.entries[key] = info
        self._save_cache()

    def candidates(self, damaged_path, codec, fps=None, has_ctts=None):
        """Modèles compatibles, les meilleurs d'abord."""
        skey = series_key(damaged_path)
        lab = label_height(damaged_path)
        folder = os.path.normcase(os.path.dirname(os.path.abspath(damaged_path)))
        scored = []
        for path, info in self.entries.items():
            if info['codec'] != codec:
                continue
            score = 0
            tfps = info['timescale'] / info['delta'] if info['delta'] else 0
            if fps and tfps:
                score += 100 if abs(tfps - fps) < 0.01 else -50
            if has_ctts is not None:
                score += 40 if info['ctts'] == has_ctts else -40
            if series_key(path) == skey:
                score += 30
            if lab and label_height(path) == lab:
                score += 20
            if os.path.dirname(path) == folder:
                score += 10
            scored.append((-score, path))
        scored.sort()
        return [p for _, p in scored]

    def known_sizes(self, codec, lab=None):
        sizes = []
        for path, info in self.entries.items():
            if info['codec'] == codec:
                wh = (info['width'], info['height'])
                if lab and label_height(path) == lab:
                    sizes.insert(0, wh)
                else:
                    sizes.append(wh)
        out = []
        for s in sizes:
            if s not in out:
                out.append(s)
        return out
