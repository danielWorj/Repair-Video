"""Paramètres de codec (HEVC / H.264) : détection, réécriture de la résolution, images clés."""
import struct

from .bits import BitReader, bits_to_rbsp, escape, ue_bits, unescape

HEVC_LEVELS = [  # (level_idc, MaxLumaPs, MaxLumaSr)
    (30, 36864, 552960), (60, 122880, 3686400), (63, 245760, 7372800), (90, 552960, 16588800),
    (93, 983040, 33177600), (120, 2228224, 66846720), (123, 2228224, 133693440),
    (150, 8912896, 267386880), (153, 8912896, 534773760), (156, 8912896, 1069547520),
]
H264_LEVELS = [  # (level_idc, MaxFS, MaxMBPS)
    (10, 99, 1485), (11, 396, 3000), (12, 396, 6000), (13, 396, 11880), (20, 396, 11880),
    (21, 792, 19800), (22, 1620, 20250), (30, 1620, 40500), (31, 3600, 108000), (32, 5120, 216000),
    (40, 8192, 245760), (41, 8192, 245760), (42, 8704, 522240), (50, 22080, 589824), (51, 36864, 983040),
    (52, 36864, 2073600),
]


def detect_codec(sample: bytes):
    """'hevc' ou 'h264' d'après le premier NAL (taille sur 4 octets)."""
    if len(sample) < 6:
        return None
    b0, b1 = sample[4], sample[5]
    if b0 & 0x81 == 0 and b1 == 0x01 and ((b0 >> 1) & 63) in set(range(0, 10)) | set(range(16, 22)) | set(range(32, 41)):
        return 'hevc'
    if b0 & 0x80 == 0 and (b0 & 0x1F) in (1, 5, 6, 7, 8, 9):
        return 'h264'
    return None


def nal_types(sample: bytes, codec: str, nal_len=4):
    """Types des NAL d'un échantillon ; None si la structure est cassée."""
    out, p, end = [], 0, len(sample)
    while p < end:
        if p + nal_len + 1 > end:
            return None
        n = int.from_bytes(sample[p:p + nal_len], 'big')
        if n == 0 or p + nal_len + n > end or sample[p + nal_len] & 0x80:
            return None
        h = sample[p + nal_len]
        out.append((h >> 1) & 63 if codec == 'hevc' else h & 0x1F)
        p += nal_len + n
    return out


def is_keyframe(types, codec):
    if not types:
        return False
    if codec == 'hevc':
        vcl = [t for t in types if t < 32]
        return bool(vcl) and 16 <= vcl[0] <= 21
    return 5 in types


# ------------------------------------------------------------------ configuration
class DecoderConfig:
    """hvcC / avcC d'un modèle, que l'on peut décliner pour une autre résolution."""

    def __init__(self, fourcc: bytes, raw: bytes):
        self.fourcc = fourcc            # b'hvcC' ou b'avcC'
        self.raw = bytes(raw)
        self.codec = 'hevc' if fourcc == b'hvcC' else 'h264'
        if self.codec == 'hevc':
            self._parse_hvcc()
        else:
            self._parse_avcc()

    # -- HEVC
    def _parse_hvcc(self):
        r = self.raw
        self.nal_len = (r[21] & 3) + 1
        self.arrays = []
        p = 23
        for _ in range(r[22]):
            hb = r[p]
            cnt = struct.unpack_from('>H', r, p + 1)[0]
            p += 3
            nals = []
            for _ in range(cnt):
                ln = struct.unpack_from('>H', r, p)[0]
                nals.append(r[p + 2:p + 2 + ln])
                p += 2 + ln
            self.arrays.append([hb, nals])
        self.width, self.height = self._hevc_dims(self._nal(33))

    def _nal(self, typ):
        for hb, nals in self.arrays:
            if hb & 63 == typ and nals:
                return nals[0]
        raise ValueError(f'NAL {typ} absent du modèle')

    @staticmethod
    def _hevc_sps_fields(sps):
        r = unescape(sps)
        br = BitReader(r[2:])
        br.u(4)
        msl = br.u(3)
        br.u(1)
        ptl_start = br.pos
        br.u(88)
        br.u(8)  # general_level_idc
        if msl:
            flags = [(br.u(1), br.u(1)) for _ in range(msl)]
            if msl < 8:
                br.u(2 * (8 - msl))
            for pp, lp in flags:
                if pp:
                    br.u(88)
                if lp:
                    br.u(8)
        br.ue()
        cf = br.ue()
        if cf == 3:
            br.u(1)
        a = br.pos
        w, h = br.ue(), br.ue()
        cw = br.u(1)
        offs = [br.ue() for _ in range(4)] if cw else [0, 0, 0, 0]
        b = br.pos
        return r, br, ptl_start, a, b, w, h, offs, cf

    def _hevc_dims(self, sps):
        r, br, _, _, _, w, h, offs, cf = self._hevc_sps_fields(sps)
        sx = 2 if cf in (1, 2) else 1
        sy = 2 if cf == 1 else 1
        return w - sx * (offs[0] + offs[1]), h - sy * (offs[2] + offs[3])

    def _hevc_for(self, W, H, fps):
        sps = self._nal(33)
        r, br, ptl_start, a, b, ow, oh, offs, cf = self._hevc_sps_fields(sps)
        if cf != 1:
            raise ValueError('chroma non 4:2:0')
        mcb = self.block_size()
        cw, ch = -(-W // mcb) * mcb, -(-H // mcb) * mcb
        mid = ue_bits(cw) + ue_bits(ch)
        if (cw, ch) != (W, H):
            mid += '1' + ue_bits(0) + ue_bits((cw - W) // 2) + ue_bits(0) + ue_bits((ch - H) // 2)
        else:
            mid += '0'
        level = self._hevc_level(W, H, fps, int(br.bits[ptl_start + 88:ptl_start + 96], 2))
        bits = br.bits
        bits = bits[:ptl_start + 88] + f'{level:08b}' + bits[ptl_start + 96:a] + mid + bits[b:]
        new_sps = bytes(r[:2]) + escape(bits_to_rbsp(bits))
        vps = unescape(self._nal(32))
        # general_level_idc du VPS : octet 2 (en-tête NAL) + 4 + 11
        vps[2 + 4 + 11] = level
        new_vps = escape(bytes(vps))
        out = bytearray(self.raw[:22])
        out[12] = level
        arrays = []
        for hb, nals in self.arrays:
            t = hb & 63
            if t == 33:
                nals = [new_sps]
            elif t == 32:
                nals = [new_vps]
            arrays.append((hb, nals))
        out.append(len(arrays))
        for hb, nals in arrays:
            out += bytes([hb]) + struct.pack('>H', len(nals))
            for n in nals:
                out += struct.pack('>H', len(n)) + n
        return bytes(out)

    def block_size(self):
        """Granularité de la taille codée : MinCbSize (HEVC) ou macrobloc de 16 (H.264)."""
        if self.codec == 'h264':
            return 16
        r, br, ptl_start, a, b, ow, oh, offs, cf = self._hevc_sps_fields(self._nal(33))
        rest = BitReader(r[2:])
        rest.pos = b
        rest.ue()
        rest.ue()
        rest.ue()  # profondeurs de bits, log2_max_poc_lsb
        msl = int(br.bits[4:7], 2)
        for _ in range(msl + 1 if rest.u(1) else 1):
            rest.ue()
            rest.ue()
            rest.ue()
        return 1 << (rest.ue() + 3)

    def coded_size(self, W, H):
        m = self.block_size()
        return -(-W // m) * m, -(-H // m) * m

    @staticmethod
    def _hevc_level(W, H, fps, current):
        ps, sr = W * H, W * H * fps
        need = next((lv for lv, mps, msr in HEVC_LEVELS if ps <= mps and sr <= msr), 186)
        return max(need, current)

    # -- H.264
    def _parse_avcc(self):
        r = self.raw
        self.nal_len = (r[4] & 3) + 1
        n_sps = r[5] & 31
        p = 6
        self.sps_list = []
        for _ in range(n_sps):
            ln = struct.unpack_from('>H', r, p)[0]
            self.sps_list.append(r[p + 2:p + 2 + ln])
            p += 2 + ln
        n_pps = r[p]
        p += 1
        self.pps_list = []
        for _ in range(n_pps):
            ln = struct.unpack_from('>H', r, p)[0]
            self.pps_list.append(r[p + 2:p + 2 + ln])
            p += 2 + ln
        self.avcc_tail = r[p:]
        self.width, self.height = self._h264_dims(self.sps_list[0])

    @staticmethod
    def _h264_fields(sps):
        r = unescape(sps)
        br = BitReader(r[1:])
        profile = br.u(8)
        br.u(8)
        level_pos = br.pos
        br.u(8)
        br.ue()
        cf = 1
        if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
            cf = br.ue()
            if cf == 3:
                br.u(1)
            br.ue()
            br.ue()
            br.u(1)
            if br.u(1):
                for i in range(8 if cf != 3 else 12):
                    if br.u(1):
                        size, last, nxt = (16 if i < 6 else 64), 8, 8
                        for _ in range(size):
                            if nxt:
                                nxt = (last + br.se() + 256) % 256
                            last = nxt or last
        br.ue()
        poc = br.ue()
        if poc == 0:
            br.ue()
        elif poc == 1:
            br.u(1)
            br.se()
            br.se()
            for _ in range(br.ue()):
                br.se()
        br.ue()
        br.u(1)
        a = br.pos
        wm, hm = br.ue(), br.ue()
        fmo = br.u(1)
        if not fmo:
            br.u(1)
        d8 = br.u(1)
        crop = br.u(1)
        offs = [br.ue() for _ in range(4)] if crop else [0, 0, 0, 0]
        b = br.pos
        return r, br, level_pos, a, b, wm, hm, fmo, d8, offs, cf

    def _h264_dims(self, sps):
        r, br, lp, a, b, wm, hm, fmo, d8, offs, cf = self._h264_fields(sps)
        w = (wm + 1) * 16
        h = (hm + 1) * 16 * (2 - fmo)
        cy = 2 * (2 - fmo)
        return w - 2 * (offs[0] + offs[1]), h - cy * (offs[2] + offs[3])

    def _h264_for(self, W, H, fps):
        sps = self.sps_list[0]
        r, br, lp, a, b, wm, hm, fmo, d8, offs, cf = self._h264_fields(sps)
        if cf != 1 or not fmo:
            raise ValueError('H.264 entrelacé ou non 4:2:0 non pris en charge')
        mbw, mbh = -(-W // 16), -(-H // 16)
        mid = ue_bits(mbw - 1) + ue_bits(mbh - 1) + '1' + str(d8)
        if (mbw * 16, mbh * 16) != (W, H):
            mid += '1' + ue_bits(0) + ue_bits((mbw * 16 - W) // 2) + ue_bits(0) + ue_bits((mbh * 16 - H) // 2)
        else:
            mid += '0'
        mbs = mbw * mbh
        need = next((lv for lv, fs, mbps in H264_LEVELS if mbs <= fs and mbs * fps <= mbps), 52)
        level = max(need, int(br.bits[lp:lp + 8], 2))
        bits = br.bits[:lp] + f'{level:08b}' + br.bits[lp + 8:a] + mid + br.bits[b:]
        new_sps = bytes(r[:1]) + escape(bits_to_rbsp(bits))
        out = bytearray(self.raw[:5])
        out[3] = level
        out.append(0xE0 | 1)
        out += struct.pack('>H', len(new_sps)) + new_sps
        out.append(len(self.pps_list))
        for p in self.pps_list:
            out += struct.pack('>H', len(p)) + p
        out += self.avcc_tail
        return bytes(out)

    def for_resolution(self, W, H, fps):
        """Nouveau hvcC/avcC (charge utile, sans en-tête d'atome) pour W x H."""
        if self.codec == 'hevc':
            return self._hevc_for(W, H, fps)
        return self._h264_for(W, H, fps)


def resolution_candidates(label_height, known=()):
    """Résolutions plausibles, les plus probables d'abord."""
    ratios = [16 / 9, 2.39, 2.4, 2.35, 1.85, 2.0, 4 / 3, 2.2, 1.66, 1.5, 2.33, 2.37]
    cands = []

    def add(w, h):
        if 64 <= w <= 4096 and 64 <= h <= 2304 and w % 2 == 0 and h % 2 == 0 and (w, h) not in cands:
            cands.append((w, h))

    for w, h in known:
        add(w, h)
    heights = [label_height] if label_height else [360, 480, 720, 1080, 240]
    for L in heights:
        boxes = sorted({(round(L * 16 / 9 / 2) * 2, L), (round(L * 16 / 9 / 16) * 16, L - L % 16),
                        (round(L * 16 / 9 / 8) * 8, L - L % 8)})
        for bw, bh in boxes:
            for r in ratios:
                # hauteur fixe
                for m in (8, 16, 2, 4):
                    add(round(bh * r / m) * m, bh)
                # largeur fixe
                for m in (8, 2, 4, 16):
                    add(bw, round(bw / r / m) * m)
        for w in (720, 864, 960, 854, 848, 852, 856, 640, 624, 1280, 1024):
            for r in ratios:
                for m in (2, 4, 8):
                    h = round(w / r / m) * m
                    if h <= L:
                        add(w, h)
    return cands
