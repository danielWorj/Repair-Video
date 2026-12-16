"""Tests de décodage avec FFmpeg (via PyAV)."""
import logging

import av

_errors = [0]


class _Counter(logging.Handler):
    def emit(self, record):
        if record.levelno >= logging.ERROR:
            _errors[0] += 1


_log = logging.getLogger('libav')
_log.addHandler(_Counter())
_log.propagate = False
av.logging.set_level(av.logging.ERROR)


def test_decode(codec, extradata, samples):
    """(nombre d'erreurs, images décodées) pour une suite d'échantillons."""
    ctx = av.CodecContext.create(codec, 'r')
    ctx.extradata = extradata
    try:
        ctx.thread_count = 1
    except Exception:
        pass
    before = _errors[0]
    errors = frames = 0
    for data in samples:
        try:
            frames += len(ctx.decode(av.Packet(data)))
        except Exception:
            errors += 1
    try:
        frames += len(ctx.decode(None))
    except Exception:
        pass
    return errors + (_errors[0] - before), frames


def aac_config(entry):
    """AudioSpecificConfig extrait de l'entrée mp4a (esds), ou None."""
    if not entry or entry[4:8] != b'mp4a':
        return None
    i = entry.find(b'esds')
    if i < 0:
        return None
    p = i + 8  # après 'esds' + version/flags
    end = i - 4 + int.from_bytes(entry[i - 4:i], 'big')

    def read_desc(p):
        tag = entry[p]
        p += 1
        ln = 0
        for _ in range(4):
            b = entry[p]
            p += 1
            ln = (ln << 7) | (b & 0x7F)
            if not b & 0x80:
                break
        return tag, p, ln

    while p < end:
        tag, q, ln = read_desc(p)
        if tag == 0x03:
            q += 2
            flags = entry[q]
            q += 1
            if flags & 0x80:
                q += 2
            if flags & 0x40:
                q += 1 + entry[q]
            if flags & 0x20:
                q += 2
            p = q
        elif tag == 0x04:
            p = q + 13
        elif tag == 0x05:
            return bytes(entry[q:q + ln])
        else:
            p = q + ln
    return None


SR_INDEX = {96000: 0, 88200: 1, 64000: 2, 48000: 3, 44100: 4, 32000: 5, 24000: 6, 22050: 7, 16000: 8,
            12000: 9, 11025: 10, 8000: 11}


def make_asc(rate, channels, aot=2):
    """AudioSpecificConfig AAC-LC minimal (2 octets)."""
    v = (aot << 11) | (SR_INDEX[rate] << 7) | (channels << 3)
    return v.to_bytes(2, 'big')


def aac_errors(asc, frames):
    """Nombre d'erreurs en décodant une suite de trames AAC."""
    ctx = av.CodecContext.create('aac', 'r')
    ctx.extradata = asc
    before = _errors[0]
    errs = 0
    for f in frames:
        try:
            ctx.decode(av.Packet(f))
        except Exception:
            errs += 1
    return errs + _errors[0] - before


def audio_ok(asc, data):
    """Vrai si data se décode comme exactement une trame AAC sans erreur."""
    ctx = av.CodecContext.create('aac', 'r')
    ctx.extradata = asc
    before = _errors[0]
    try:
        out = ctx.decode(av.Packet(data))
    except Exception:
        return False
    return _errors[0] == before and len(out) == 1


def split_aac(data, n, asc):
    """Retrouve les frontières de n trames AAC brutes concaténées ; None si échec."""
    ctx = av.CodecContext.create('aac', 'r')
    ctx.extradata = asc
    sizes = []
    pos = 0
    for k in range(n - 1):
        remaining = len(data) - pos
        found = None
        for s in range(2, remaining - (n - k - 1) * 2 + 1):
            before = _errors[0]
            try:
                out = ctx.decode(av.Packet(data[pos:pos + s]))
            except Exception:
                continue
            if _errors[0] == before and len(out) == 1:
                found = s
                break
        if found is None:
            return None
        sizes.append(found)
        pos += found
    sizes.append(len(data) - pos)
    return sizes if sizes[-1] > 0 else None


def verify_file(path, frames=60):
    """Relit le fichier écrit : quelques images au début et au milieu."""
    try:
        with av.open(path) as c:
            v = c.streams.video[0]
            got = 0
            for pkt in c.demux(v):
                try:
                    got += len(pkt.decode())
                except Exception:
                    pass
                if got >= frames:
                    break
            if got == 0:
                return False
            if c.duration:
                c.seek(c.duration // 2)
                mid = 0
                for pkt in c.demux(v):
                    try:
                        mid += len(pkt.decode())
                    except Exception:
                        pass
                    if mid >= 10:
                        break
            return True
    except Exception:
        return False
