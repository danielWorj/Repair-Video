"""Tests sans fichier vidéo : réécriture de la résolution dans les paramètres HEVC."""
import struct
import unittest

from reparvideo.codecs import DecoderConfig, resolution_candidates

# VPS / SPS / PPS réels d'un encodage x265 624x352 (mêmes réglages que les fichiers abîmés)
VPS = bytes.fromhex('40010c01ffff01600000030090000003000003003f959809')
SPS = bytes.fromhex('42010101600000030090000003000003003fa004e2016165959a4932bc05a70800001f480002ee0040')
PPS = bytes.fromhex('4401c172b46240')


def hvcc(level=0x3F):
    head = bytes.fromhex('010160000000900000000000') + bytes([level]) + bytes.fromhex('f000fcfdf8f800000f')
    out = bytearray(head) + bytes([3])
    for t, n in ((32, VPS), (33, SPS), (34, PPS)):
        out += bytes([0x80 | t]) + struct.pack('>H', 1) + struct.pack('>H', len(n)) + n
    return bytes(out)


class HevcTest(unittest.TestCase):
    def test_dimensions(self):
        c = DecoderConfig(b'hvcC', hvcc())
        self.assertEqual((c.width, c.height), (624, 352))
        self.assertEqual(c.nal_len, 4)

    def test_same_resolution_is_identity(self):
        c = DecoderConfig(b'hvcC', hvcc())
        self.assertEqual(c.for_resolution(624, 352, 24000 / 1001), hvcc())

    def test_new_resolution(self):
        c = DecoderConfig(b'hvcC', hvcc())
        for w, h in ((640, 360), (720, 300), (854, 480), (1920, 1080)):
            n = DecoderConfig(b'hvcC', c.for_resolution(w, h, 24000 / 1001))
            self.assertEqual((n.width, n.height), (w, h))

    def test_candidates(self):
        cands = resolution_candidates(360, [(624, 352)])
        self.assertEqual(cands[0], (624, 352))
        self.assertIn((640, 360), cands)


if __name__ == '__main__':
    unittest.main()
