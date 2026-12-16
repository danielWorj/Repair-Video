"""Réparation complète d'un fichier : reconstruction des tables, de l'en-tête et écriture."""
import bisect
import math
import mmap
import os
import struct

from . import decode
from .codecs import DecoderConfig, detect_codec, is_keyframe, nal_types, resolution_candidates
from .damaged import Damaged, RepairError
from .library import Template, Trak, label_height, series_key
from .mp4 import (BLOCK, box, children, ctts_box, full_box, p32, stco_box, stsc_box, stss_box, stsz_box,
                  stts_box, u32)

STD_FPS = [(24000 / 1001, 24000, 1001), (24, 12288, 512), (25, 12800, 512), (30000 / 1001, 30000, 1001),
           (30, 15360, 512), (50, 12800, 256), (60000 / 1001, 60000, 1001), (60, 15360, 256)]


def output_path_for(path):
    stem, ext = os.path.splitext(path)
    return f'{stem}_repare{ext or ".mp4"}'


class Parts:
    """Atomes d'une piste récupérés individuellement."""

    def __init__(self):
        self.atoms = {}
        self.entry = b''
        self.kind = 'soun'


class Track:
    """Tables d'une piste après reconstruction (listes Python, None = inconnu)."""

    def __init__(self, d: Damaged, group, kind):
        t = group['tables']
        self.kind = kind
        if 'stsz' not in t or 'stco' not in t:
            raise RepairError(f"Table {'stsz' if 'stsz' not in t else 'stco'} de la piste {kind} illisible.")
        sz = t['stsz']
        if sz.sample_size:
            raise RepairError('Taille d\'échantillon fixe non prise en charge.')
        self.sizes = list(sz.entries)
        self.starts = list(t['stco'].entries)
        n_chunks, n_samples = len(self.starts), len(self.sizes)
        if 'stsc' in t:
            ent = t['stsc'].entries
            if any(e is None for e in ent):
                raise RepairError(f'Table stsc de la piste {kind} brouillée (non pris en charge).')
            spc = []
            for k, (fc, n, _) in enumerate(ent):
                last = ent[k + 1][0] - 1 if k + 1 < len(ent) else n_chunks
                spc += [n] * (last - fc + 1)
        elif n_samples == n_chunks:
            spc = [1] * n_chunks
        elif n_samples == n_chunks + 1:
            spc = [2] + [1] * (n_chunks - 1)
        else:
            raise RepairError(f'Table stsc de la piste {kind} introuvable.')
        if len(spc) != n_chunks or sum(spc) != n_samples:
            raise RepairError(f'Tables incohérentes pour la piste {kind}.')
        self.spc = spc
        self.first_sample = [0] * n_chunks
        acc = 0
        for c, n in enumerate(spc):
            self.first_sample[c] = acc
            acc += n
        self.stts = t['stts'].entries if 'stts' in t else None
        self.ctts = t['ctts'].entries if 'ctts' in t else None

    def chunk_size(self, c):
        a = self.first_sample[c]
        s = self.sizes[a:a + self.spc[c]]
        return None if any(x is None for x in s) else sum(s)


def solve_layout(d: Damaged, tracks, split_audio=None, probe=None):
    """Recalcule les positions/tailles inconnues : les morceaux pavent exactement le mdat."""
    while True:
        _propagate(d, tracks, split_audio)
        if not any(s is None for tr in tracks for s in tr.starts) or not probe:
            break
        if not merge_overlap(d, tracks, probe):
            break
    _check_layout(d, tracks)


def merge_overlap(d, tracks, probe):
    """Zone où plusieurs pistes ont perdu leurs positions : on place les morceaux un à un,
    en testant à chaque position si le contenu ressemble à de la vidéo ou à de l'audio."""
    known = {}
    for tr in tracks:
        for c, s in enumerate(tr.starts):
            z = tr.chunk_size(c)
            if s is not None and z is not None:
                known[s] = s + z
    holes = []
    for tr in tracks:
        c = next((k for k, s in enumerate(tr.starts) if s is None), None)
        if c is None:
            continue
        if c == 0:
            p = d.mdat_data
        else:
            if tr.starts[c - 1] is None or tr.chunk_size(c - 1) is None:
                continue
            p = tr.starts[c - 1] + tr.chunk_size(c - 1)
        while p in known:
            p = known[p]
        holes.append(p)
    if not holes:
        return False
    p = min(holes)
    idx = {}
    for tr in tracks:
        c = next((k for k, s in enumerate(tr.starts) if s is None), None)
        if c is not None and (c == 0 or tr.starts[c - 1] is not None and tr.starts[c - 1] < p):
            idx[id(tr)] = c
    placed, last = 0, None
    while True:
        if p in known:
            p = known[p]
            continue
        opts = [tr for tr in tracks if idx.get(id(tr)) is not None and tr.chunk_size(idx[id(tr)]) is not None]
        if not opts:
            break
        if len(opts) > 1:
            ok = [tr for tr in opts if probe(tr.kind, p, tr.sizes[tr.first_sample[idx[id(tr)]]])]
            if len(ok) == 1:
                opts = ok
            else:  # indécidable (données brouillées) : on alterne
                opts = [tr for tr in opts if tr is not last] or opts
        tr = opts[0]
        c = idx[id(tr)]
        z = tr.chunk_size(c)
        tr.starts[c] = p
        known[p] = p + z
        p += z
        placed += 1
        last = tr
        idx[id(tr)] = c + 1 if c + 1 < len(tr.starts) and tr.starts[c + 1] is None else None
    return placed > 0


def _propagate(d, tracks, split_audio):
    lo = d.mdat_data
    changed = True
    while changed:
        changed = False
        known = {}
        for ti, tr in enumerate(tracks):
            for c, s in enumerate(tr.starts):
                z = tr.chunk_size(c)
                if s is not None and z is not None:
                    known[s] = s + z
        all_starts = sorted({s for tr in tracks for s in tr.starts if s is not None})

        def gaps(tr):
            """Intervalles [début connu précédent, début connu suivant] des séries de positions inconnues."""
            out, c, n = [], 0, len(tr.starts)
            while c < n:
                if tr.starts[c] is None:
                    e = c
                    while e < n and tr.starts[e] is None:
                        e += 1
                    out.append((tr.starts[c - 1] if c else lo, tr.starts[e] if e < n else d.mdat_end))
                    c = e
                else:
                    c += 1
            return out

        for tr in tracks:
            others = [g for t2 in tracks if t2 is not tr for g in gaps(t2)]

            def ambiguous(pos):
                """Un morceau d'une autre piste, de position inconnue, pourrait-il commencer ici ?"""
                return any(a <= pos <= b for a, b in others)

            unknown = [c for c, s in enumerate(tr.starts) if s is None]
            for c in unknown:
                if c == 0:
                    p = lo
                else:
                    ps, pz = tr.starts[c - 1], tr.chunk_size(c - 1)
                    if ps is None or pz is None:
                        continue
                    p = ps + pz
                while p in known:
                    p = known[p]
                if ambiguous(p):
                    continue
                tr.starts[c] = p
                z = tr.chunk_size(c)
                if z is not None:
                    known[p] = p + z
                changed = True
        # tailles inconnues : le morceau s'étend jusqu'au début du suivant
        all_starts = sorted({s for tr in tracks for s in tr.starts if s is not None})
        if any(x is None for t2 in tracks for x in t2.starts):
            continue  # tailles : attendre que toutes les positions soient connues
        for tr in tracks:
            for c, s in enumerate(tr.starts):
                a = tr.first_sample[c]
                miss = [k for k in range(a, a + tr.spc[c]) if tr.sizes[k] is None]
                if not miss:
                    continue
                i = bisect.bisect_right(all_starts, s)
                end = all_starts[i] if i < len(all_starts) else d.mdat_end
                total = end - s
                rest = total - sum(tr.sizes[k] for k in range(a, a + tr.spc[c]) if tr.sizes[k] is not None)
                if len(miss) == 1:
                    tr.sizes[miss[0]] = rest
                elif split_audio:
                    sizes = split_audio(s, rest, miss)
                    for k, v in zip(miss, sizes):
                        tr.sizes[k] = v
                else:
                    continue
                changed = True


def _check_layout(d, tracks):
    lo = d.mdat_data
    for tr in tracks:
        if any(s is None for s in tr.starts) or any(z is None for z in tr.sizes):
            raise RepairError("Impossible de reconstituer l'index (zones brouillées qui se recouvrent).")
    # vérification : pavage exact
    chunks = sorted((s, tr.chunk_size(c)) for tr in tracks for c, s in enumerate(tr.starts))
    p = lo
    for s, z in chunks:
        if s != p:
            raise RepairError(f"Index incohérent après reconstruction (écart à l'octet {p}).")
        p += z
    if p != d.mdat_end:
        raise RepairError('Index incohérent : la fin des données ne correspond pas.')


STD_RATIOS = (16 / 9, 4 / 3, 2.39, 2.35, 1.85, 2.0, 2.4)


def pick_display_size(members, known):
    """Taille affichée parmi celles qui donnent le même flux codé : connue, sinon la plus « standard »."""
    for k in known:
        if k in members:
            return k
    return min(members, key=lambda wh: (min(abs(wh[0] / wh[1] - r) for r in STD_RATIOS), -wh[0] * wh[1]))


def fix_rle(entries, n_samples, total_duration=None, name='stts'):
    """Complète une table RLE (stts/ctts) dont des entrées sont inconnues."""
    if entries is None:
        return None
    if all(e is not None for e in entries):
        return [tuple(e) for e in entries]
    first = next(k for k, e in enumerate(entries) if e is None)
    last = max(k for k, e in enumerate(entries) if e is None)
    head, tail = entries[:first], entries[last + 1:]
    if any(e is None for e in head + tail):
        raise RepairError(f'Table {name} trop abîmée.')
    m = n_samples - sum(c for c, _ in head) - sum(c for c, _ in tail)
    if m < 0:
        raise RepairError(f'Table {name} incohérente.')
    if m == 0:
        return [tuple(e) for e in head + tail]
    if name == 'stts':
        if total_duration is not None:
            dur = total_duration - sum(c * v for c, v in head + tail)
            base, extra = divmod(dur, m) if dur > 0 else (head[-1][1] if head else 1024, 0)
        else:
            base, extra = (head[-1][1] if head else tail[0][1]), 0
        mid = [(m - extra, base)] + ([(extra, base + 1)] if extra else [])
        return [tuple(e) for e in head] + [x for x in mid if x[0]] + [tuple(e) for e in tail]
    raise RepairError(f'Table {name} brouillée : non pris en charge.')


def expand(runs):
    out = []
    for c, v in runs:
        out += [v] * c
    return out


def rle(values):
    runs = []
    for v in values:
        if runs and runs[-1][1] == v:
            runs[-1][0] += 1
        else:
            runs.append([1, v])
    return [tuple(r) for r in runs]


class Repairer:
    def __init__(self, path, library, progress=None):
        self.path = path
        self.lib = library
        self.progress = progress or (lambda step, pct=None, msg=None: None)
        self.warnings = []

    # ---------------------------------------------------------------- utilitaires
    def sample(self, start, size):
        return self.mm[start:start + size]

    def run(self, out_path=None, force=False):
        out_path = out_path or output_path_for(self.path)
        if os.path.exists(out_path) and not force:
            raise RepairError('Le fichier réparé existe déjà.')
        self.progress('analyse', 0)
        d = self.d = Damaged(self.path)
        with open(self.path, 'rb') as f:
            self.mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                return self._run(d, out_path)
            finally:
                self.mm.close()

    def _run(self, d, out_path):
        v = Track(d, d.video, 'vidéo')
        a = Track(d, d.audio, 'audio')
        self.audio_trak = self._find_audio_trak(d)
        self.audio_synth = False
        if self.audio_trak is None:
            self.audio_trak = self._synth_audio(v, a)
        self.progress('index', 10)
        codec = None
        for c, st in enumerate(v.starts):
            z = v.sizes[v.first_sample[c]]
            if st is not None and z:
                codec = detect_codec(self.sample(st, min(z, 16)))
                if codec:
                    break
        if not codec:
            raise RepairError('Codec vidéo non reconnu (ni HEVC ni H.264).')
        self.codec = codec
        solve_layout(d, [v, a] if d.video_first else [a, v], split_audio=self._split_audio, probe=self._probe)

        vpos = self._sample_positions(v)

        # fichier tronqué : on garde ce qui est entièrement présent
        limit = d.filesize
        self.truncated = d.truncated
        if d.truncated:
            self._truncate(v, limit)
            self._truncate(a, limit)
            vpos = self._sample_positions(v)

        nv = len(v.sizes)

        # audio : durées
        a_ts, a_dur = self._audio_timing()
        a_stts = fix_rle(a.stts, len(a.sizes), a_dur if not d.truncated else None, 'stts')
        if a_stts is None:
            a_stts = [(len(a.sizes), 1024)]
        if d.truncated:
            a_stts = rle(expand(a_stts)[:len(a.sizes)])
        a_media_dur = sum(c * x for c, x in a_stts)
        audio_seconds = a_media_dur / a_ts if a_ts else None

        # vidéo : cadence
        ctts = None
        if v.ctts is not None:
            ctts = fix_rle(v.ctts, self.n_video_orig, name='ctts')
            if d.truncated:
                ctts = rle(expand(ctts)[:nv])
        fps_est = self.n_video_orig / (self._orig_audio_seconds or audio_seconds) if (
            self._orig_audio_seconds or audio_seconds) else None
        std = min(STD_FPS, key=lambda s: abs(s[0] - fps_est)) if fps_est else None
        if std and abs(std[0] - fps_est) / std[0] > 0.02:
            std = None

        self.progress('modele', 20)
        lab = label_height(self.path)
        cands = self.lib.candidates(self.path, codec, std[0] if std else None, ctts is not None)
        if not cands:
            raise RepairError("Aucun fichier sain de même type dans la bibliothèque pour servir de modèle.")

        test_sets = self._test_sets(v, vpos, codec)
        best = None
        for ti, tpath in enumerate(cands[:4]):
            try:
                tpl = Template(tpath)
            except Exception:
                continue
            if tpl.config.nal_len != 4:
                continue
            fps = std[0] if std else tpl.fps
            known = [(tpl.config.width, tpl.config.height)] + self.lib.known_sizes(codec, lab)
            res = self._find_resolution(tpl, fps, known, lab, test_sets, ti)
            if res and (best is None or res[1] < best[1][1]):
                best = (tpl, res)
            if res and res[1] == 0:
                break
        if not best:
            raise RepairError('Aucune résolution ne permet de décoder la vidéo.')
        tpl, (W, H, errors, cfg) = best
        if errors:
            self.warnings.append(f'{errors} erreur(s) de décodage sur le test : résultat incertain.')

        # base de temps vidéo
        if ctts:
            g = 0
            for _, o in ctts:
                g = math.gcd(g, abs(o))
            delta = g or tpl.video.delta
        else:
            delta = tpl.video.delta if not std or abs(tpl.fps - std[0]) < 0.01 else std[2]
        fps = std[0] if std else tpl.fps
        timescale = round(delta * fps)
        if std and delta == std[2]:
            timescale = std[1]

        self.progress('images_cles', 75)
        keys, intact = [], 0
        for k, p in enumerate(vpos):
            types = nal_types(self.sample(p, v.sizes[k]), codec)
            if types is not None:
                intact += 1
            if is_keyframe(types, codec):
                keys.append(k + 1)
        usable = 100 * intact / max(1, self.n_video_orig)
        if usable < 50:
            self.warnings.append(f'Seulement {usable:.0f} % des images de l\'épisode sont récupérables '
                                 '(téléchargement incomplet ou troué).')
        if not keys or keys[0] != 1:
            keys = [1] + keys

        self.progress('ecriture', 80)
        args = (tpl, v, a, W, H, cfg, timescale, delta, ctts, keys, a_stts, a_ts)
        self._write(out_path, tpl, lambda shift: self._build_moov(*args, shift), v, a)
        self.progress('verification', 95)
        ok = decode.verify_file(out_path)
        if not ok:
            self.warnings.append("Le fichier écrit n'a pas pu être relu pour vérification.")
        return {
            'output': out_path, 'width': W, 'height': H, 'codec': codec,
            'template': tpl.path, 'integrity': round(100 * intact / max(1, len(vpos)), 2),
            'truncated': d.truncated,
            'kept_percent': round(100 * len(vpos) / max(1, self.n_video_orig), 1),
            'duration': round(len(vpos) * delta / timescale, 1),
            'warnings': self.warnings,
        }

    # ------------------------------------------------------------------- étapes
    def _sample_positions(self, tr):
        pos = []
        for c, s in enumerate(tr.starts):
            a = tr.first_sample[c]
            for k in range(a, a + tr.spc[c]):
                pos.append(s)
                s += tr.sizes[k]
        if not hasattr(self, 'n_video_orig') and tr.kind == 'vidéo':
            self.n_video_orig = len(pos)
        return pos

    def _truncate(self, tr, limit):
        keep_chunks = 0
        for c, s in enumerate(tr.starts):
            if s + tr.chunk_size(c) <= limit:
                keep_chunks = c + 1
            else:
                break
        n = tr.first_sample[keep_chunks - 1] + tr.spc[keep_chunks - 1] if keep_chunks else 0
        if tr.kind == 'vidéo' and not hasattr(self, 'n_video_orig'):
            self.n_video_orig = len(tr.sizes)
        tr.starts = tr.starts[:keep_chunks]
        tr.spc = tr.spc[:keep_chunks]
        tr.first_sample = tr.first_sample[:keep_chunks]
        tr.sizes = tr.sizes[:n]

    def _find_audio_trak(self, d):
        """Piste audio d'origine : arborescence complète si intacte, sinon atomes récupérés un à un."""
        g = d.audio
        b = d.buf
        i = g['pos']
        while True:
            i = b.rfind(b'trak', 0, i)
            if i < 0 or (i - 4) < BLOCK:
                break
            h = i - 4
            size = u32(b, h)
            if h + size >= g['end'] and h + size <= d.mdat_pos:
                try:
                    tr = Trak(b, h, size)
                except Exception:
                    break
                if tr.kind != 'soun':
                    break
                damaged = False
                for key, (p, sz) in tr.positions.items():
                    if key.endswith(('stts', 'stsc', 'stsz', 'stco', 'co64')) or key in ('mdia', 'mdia/minf',
                                                                                         'mdia/minf/stbl'):
                        continue
                    if d.is_bad(p, p + min(sz, 4096)):
                        damaged = True
                if not damaged:
                    return tr
                break
            i -= 1
        return self._audio_parts(d)

    def _audio_parts(self, d):
        """Récupère individuellement les atomes intacts de la piste audio (en-tête de piste brouillé)."""
        g = d.audio
        b = d.buf
        lo = d.video['end'] if d.video_first else BLOCK
        wanted = {
            'tkhd': ('tkhd', lo, g['pos']), 'edts/elst': ('elst', lo, g['pos']),
            'mdia/mdhd': ('mdhd', lo, g['pos']), 'mdia/hdlr': ('hdlr', lo, g['pos']),
            'mdia/minf/smhd': ('smhd', lo, g['pos']), 'mdia/minf/dinf': ('dinf', lo, g['pos']),
            'mdia/minf/stbl/stsd': ('stsd', lo, g['pos']),
            'mdia/minf/stbl/sgpd': ('sgpd', g['end'], d.mdat_pos), 'mdia/minf/stbl/sbgp': ('sbgp', g['end'], d.mdat_pos),
        }
        parts = Parts()
        for key, (name, a, z) in wanted.items():
            i = b.find(name.encode(), a, z)
            while i >= 0:
                h = i - 4
                size = u32(b, h)
                if 8 <= size and h + size <= z and not d.is_bad(h, h + size):
                    parts.atoms[key] = bytes(b[h:h + size])
                    break
                i = b.find(name.encode(), i + 1, z)
        hd = parts.atoms.get('mdia/hdlr')
        if hd and hd[16:20] != b'soun':
            parts.atoms.pop('mdia/hdlr')
        if 'mdia/mdhd' not in parts.atoms or 'mdia/minf/stbl/stsd' not in parts.atoms:
            return None
        stsd = parts.atoms['mdia/minf/stbl/stsd']
        parts.entry = stsd[16:16 + u32(stsd, 16)]
        if 'tkhd' not in parts.atoms:
            self.warnings.append("En-tête de piste audio partiellement repris du modèle.")
        return parts

    def _audio_timing(self):
        tr = self.audio_trak
        self._orig_audio_seconds = None
        if tr and self.audio_synth:
            m = tr.atoms['mdia/mdhd']
            return u32(m, 20), None
        if tr:
            m = tr.atoms['mdia/mdhd']
            ts = u32(m, 20) if m[8] == 0 else u32(m, 28)
            dur = u32(m, 24) if m[8] == 0 else struct.unpack_from('>Q', m, 32)[0]
            self._orig_audio_seconds = dur / ts if ts else None
            return ts, dur
        self.warnings.append("En-tête audio abîmé : repris du modèle.")
        return None, None

    def _synth_audio(self, v, a):
        """En-tête audio entièrement perdu : on retrouve fréquence et canaux par décodage et par la durée."""
        frames = []
        for c, st in enumerate(a.starts):
            if st is None:
                continue
            f0 = a.first_sample[c]
            sizes = a.sizes[f0:f0 + a.spc[c]]
            if any(x is None for x in sizes):
                continue
            p = st
            for z in sizes:
                frames.append(bytes(self.mm[p:p + z]))
                p += z
            if len(frames) >= 40:
                break
        if not frames:
            return None
        combos = []
        for rate in (48000, 44100, 32000, 24000, 22050, 16000):
            for ch in (2, 1, 6):
                if decode.aac_errors(decode.make_asc(rate, ch), frames) == 0:
                    combos.append((rate, ch))
        if not combos:
            return None
        na = len(a.sizes)
        nv = len(v.sizes)
        best = min(((abs(nv / fps - na * 1024 / rate), rate, ch) for rate, ch in combos for fps, _, _ in STD_FPS),
                   key=lambda x: x[0])
        _, rate, ch = best
        asc = decode.make_asc(rate, ch)
        parts = Parts()

        def desc(tag, payload):
            n = len(payload)
            return bytes([tag, 0x80 | (n >> 21) & 0x7F, 0x80 | (n >> 14) & 0x7F, 0x80 | (n >> 7) & 0x7F, n & 0x7F]) + payload

        dcd = desc(4, bytes([0x40, 0x15]) + b'\0\0\0' + p32(0) + p32(0) + desc(5, asc))
        esds = full_box(b'esds', desc(3, b'\0\x02\0' + dcd + desc(6, b'\x02')))
        entry = box(b'mp4a', b'\0' * 6 + struct.pack('>H', 1) + b'\0' * 8 + struct.pack('>HHHH', ch, 16, 0, 0)
                    + p32(rate << 16) + esds)
        parts.entry = entry
        parts.atoms['mdia/minf/stbl/stsd'] = full_box(b'stsd', p32(1) + entry)
        parts.atoms['mdia/mdhd'] = full_box(b'mdhd', p32(0) + p32(0) + p32(rate) + p32(0) + struct.pack('>HH', 0x55C4, 0))
        parts.atoms['mdia/hdlr'] = full_box(b'hdlr', p32(0) + b'soun' + b'\0' * 12 + b'SoundHandler\0')
        parts.atoms['mdia/minf/smhd'] = full_box(b'smhd', b'\0' * 4)
        parts.atoms['mdia/minf/dinf'] = box(b'dinf', full_box(b'dref', p32(1) + full_box(b'url ', b'', flags=1)))
        self.audio_synth = True
        self.warnings.append(f"En-tête audio perdu : reconstitué (AAC {rate / 1000:g} kHz, "
                             f"{'stéréo' if ch == 2 else 'mono' if ch == 1 else f'{ch} canaux'}).")
        return parts

    def _probe(self, kind, pos, size):
        """Le contenu à cette position ressemble-t-il à un échantillon de ce type ?"""
        data = bytes(self.mm[pos:pos + size])
        if kind == 'vidéo':
            return nal_types(data, self.codec) is not None
        asc = decode.aac_config(self.audio_trak.entry if self.audio_trak else None)
        return bool(asc) and decode.audio_ok(asc, data)

    def _split_audio(self, start, total, miss):
        """Découpe des trames AAC contiguës (tailles perdues) à l'aide du décodeur."""
        tr = self.audio_trak
        asc = decode.aac_config(tr.entry if tr else None)
        data = bytes(self.mm[start:start + total])
        sizes = decode.split_aac(data, len(miss), asc) if asc else None
        if sizes is None:
            n = len(miss)
            base = total // n
            sizes = [base] * (n - 1) + [total - base * (n - 1)]
            self._bad_audio = getattr(self, '_bad_audio', 0) + n
        return sizes

    def _test_sets(self, v, vpos, codec):
        """Deux séries d'échantillons intacts commençant par une image clé."""
        sets = []
        n = len(vpos)
        starts = [0, n // 5, 2 * n // 5, 3 * n // 5, 4 * n // 5]
        for st in starts:
            k = st
            while k < n:
                types = nal_types(self.sample(vpos[k], v.sizes[k]), codec)
                if types and is_keyframe(types, codec):
                    break
                k += 1
            seq = []
            while k < n and len(seq) < 90:
                data = bytes(self.sample(vpos[k], v.sizes[k]))
                if nal_types(data, codec) is None:
                    break
                seq.append(data)
                k += 1
            if len(seq) >= 10:
                sets.append(seq)
            if len(sets) == 4:
                break
        if not sets:
            raise RepairError('Aucune séquence vidéo intacte pour tester le décodage.')
        return sets

    def _find_resolution(self, tpl, fps, known, lab, test_sets, ti):
        """Teste une résolution par taille codée ; renvoie (W, H, erreurs, config) ou None."""
        cands = resolution_candidates(lab, known)
        groups = {}
        for w, h in cands:
            groups.setdefault(tpl.config.coded_size(w, h), []).append((w, h))
        quick = test_sets[0][:24]
        scored = []
        for i, (coded, members) in enumerate(groups.items()):
            if i % 5 == 0:
                self.progress('resolution', 25 + int(45 * i / len(groups)), f'modèle {ti + 1}, essai {coded[0]}x{coded[1]}')
            w, h = members[0]
            try:
                cfg = tpl.config.for_resolution(w, h, fps)
            except Exception:
                continue
            err, frames = decode.test_decode(tpl.config.codec, cfg, quick)
            if err == 0 and frames >= len(quick) - 8:
                full_err = sum(decode.test_decode(tpl.config.codec, cfg, s)[0] for s in test_sets)
                scored.append((full_err, i, members))
                if full_err == 0:
                    break
        if not scored:
            return None
        scored.sort(key=lambda x: (x[0], x[1]))
        err, _, members = scored[0]
        same = series_key(tpl.path) == series_key(self.path)
        w, h = pick_display_size(members, [(tpl.config.width, tpl.config.height)] if same else [])
        return w, h, err, tpl.config.for_resolution(w, h, fps)

    # ------------------------------------------------------------------ écriture
    def _build_moov(self, tpl, v, a, W, H, cfg, timescale, delta, ctts, keys, a_stts, a_ts, shift):
        d = self.d
        mvts = u32(tpl.mvhd, 20)
        nv = len(v.sizes)
        v_media = nv * delta
        v_movie = v_media * mvts // timescale

        tv = tpl.video
        tk = bytearray(tv.atoms['tkhd'])
        if tk[8] == 0:
            tk[28:32] = p32(v_movie)
            tk[84:88], tk[88:92] = p32(W << 16), p32(H << 16)
        else:
            tk[36:44] = struct.pack('>Q', v_movie)
            tk[96:100], tk[100:104] = p32(W << 16), p32(H << 16)
        v_id = u32(tk, 20 if tk[8] == 0 else 28)
        media_time = ctts[0][1] if ctts else 0
        edts = box(b'edts', full_box(b'elst', p32(1) + p32(v_movie) + p32(media_time) + p32(0x10000)))
        md = bytearray(tv.atoms['mdia/mdhd'])
        if md[8] == 0:
            md[20:24], md[24:28] = p32(timescale), p32(v_media)
        else:
            md[28:32], md[32:40] = p32(timescale), struct.pack('>Q', v_media)

        entry = bytearray(tv.entry[:86])
        entry[32:36] = struct.pack('>HH', W, H)
        cf_name = tpl.config.fourcc
        for p, t, s in children(tv.entry, 86, len(tv.entry)):
            entry += box(cf_name, cfg) if t == cf_name else tv.entry[p:p + s]
        entry[0:4] = p32(len(entry))
        stsd = full_box(b'stsd', p32(1) + bytes(entry))

        stbl = stsd + stts_box([(nv, delta)]) + stss_box(keys)
        if ctts:
            stbl += ctts_box(ctts)
        stbl += stsc_box(v.spc) + stsz_box(v.sizes) + stco_box([x + shift for x in v.starts])
        minf = tv.atoms['mdia/minf/vmhd'] + tv.atoms['mdia/minf/dinf'] + box(b'stbl', stbl)
        mdia = bytes(md) + tv.atoms['mdia/hdlr'] + box(b'minf', minf)
        vtrak = box(b'trak', bytes(tk) + edts + box(b'mdia', mdia))

        # audio
        src = self.audio_trak
        if src is None or isinstance(src, Parts):
            if tpl.audio is None:
                raise RepairError('Piste audio impossible à reconstruire (pas de modèle audio).')
            merged = Parts()
            merged.atoms = {k: v for k, v in tpl.audio.atoms.items()
                            if not k.endswith(('sgpd', 'sbgp')) or src is None}
            if src is not None:
                merged.atoms.update(src.atoms)
                if 'edts/elst' not in src.atoms:
                    merged.atoms.pop('edts/elst', None)
            src = merged
        if a_ts is None:
            m = src.atoms['mdia/mdhd']
            a_ts = u32(m, 20) if m[8] == 0 else u32(m, 28)
        a_media = sum(c * x for c, x in a_stts)
        a_movie = a_media * mvts // a_ts
        atk = bytearray(src.atoms['tkhd'])
        if atk[8] == 0:
            atk[28:32] = p32(a_movie)
        else:
            atk[36:44] = struct.pack('>Q', a_movie)
        a_id = u32(atk, 20 if atk[8] == 0 else 28)
        if a_id == v_id:
            a_id = v_id + 1
            atk[20 if atk[8] == 0 else 28:][:4] = p32(a_id)
        aedts = b''
        if 'edts/elst' in src.atoms:
            el = bytearray(src.atoms['edts/elst'])
            if el[8] == 0 and u32(el, 12) >= 1:
                el[16:20] = p32(a_movie)
            aedts = box(b'edts', bytes(el))
        amd = bytearray(src.atoms['mdia/mdhd'])
        if amd[8] == 0:
            amd[24:28] = p32(a_media)
        else:
            amd[32:40] = struct.pack('>Q', a_media)
        astbl = src.atoms['mdia/minf/stbl/stsd'] + stts_box(a_stts) + stsc_box(a.spc) + stsz_box(a.sizes)
        astbl += stco_box([x + shift for x in a.starts])
        for k in ('mdia/minf/stbl/sgpd', 'mdia/minf/stbl/sbgp'):
            if k in src.atoms:
                astbl += src.atoms[k]
        amh = src.atoms.get('mdia/minf/smhd', full_box(b'smhd', b'\0' * 4))
        aminf = amh + src.atoms['mdia/minf/dinf'] + box(b'stbl', astbl)
        amdia = bytes(amd) + src.atoms['mdia/hdlr'] + box(b'minf', aminf)
        atrak = box(b'trak', bytes(atk) + aedts + box(b'mdia', amdia))

        mv = bytearray(tpl.mvhd)
        if mv[8] == 0:
            mv[24:28] = p32(max(v_movie, a_movie))
        else:
            mv[32:40] = struct.pack('>Q', max(v_movie, a_movie))
        mv[-4:] = p32(max(v_id, a_id) + 1)
        udta = self._udta() or tpl.udta or b''
        traks = vtrak + atrak if d.video_first else atrak + vtrak
        return box(b'moov', bytes(mv) + traks + udta)

    def _udta(self):
        d = self.d
        i = d.buf.find(b'udta', d.audio['end'] if d.video_first else d.video['end'], d.mdat_pos)
        if i < 0:
            return None
        h = i - 4
        s = u32(d.buf, h)
        if h + s > d.mdat_pos or d.is_bad(h, h + s):
            return None
        return bytes(d.buf[h:h + s])

    def _write(self, out_path, tpl, build, v, a):
        d = self.d
        ftyp = tpl.ftyp or box(b'ftyp', b'isom\0\0\2\0isomiso2mp41')
        data_end = max(max(s + tr.chunk_size(c) for c, s in enumerate(tr.starts)) for tr in (v, a) if tr.starts)
        payload = data_end - d.mdat_data
        big = payload + 16 >= 1 << 32
        mdat_hdr = (p32(1) + b'mdat' + struct.pack('>Q', payload + 16)) if big else (p32(payload + 8) + b'mdat')
        moov = build(0)
        for _ in range(3):  # la taille du moov dépend du décalage (stco -> co64)
            shift = len(ftyp) + len(moov) + len(mdat_hdr) - d.mdat_data
            new = build(shift)
            if len(new) == len(moov):
                moov = new
                break
            moov = new
        tmp = out_path + '.part'
        try:
            with open(tmp, 'wb') as f:
                f.write(ftyp)
                f.write(moov)
                f.write(mdat_hdr)
                pos, step = d.mdat_data, 8 * 1024 * 1024
                while pos < data_end:
                    n = min(step, data_end - pos)
                    f.write(self.mm[pos:pos + n])
                    pos += n
                    self.progress('ecriture', 80 + int(15 * (pos - d.mdat_data) / max(1, payload)))
            os.replace(tmp, out_path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
