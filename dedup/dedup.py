#!/usr/bin/env python3
"""WriteForYou duplicate guard.

Every piece of content we receive gets a content code:
  F-xxxxxxxx  exact file (sha256 of bytes, first 8 hex)
  A-xxxxxxxx  audio call (acoustic fingerprint; survives re-encoding / WhatsApp / trimming)
  I-xxxxxxxx  screenshot (perceptual hash; near-identical images)
A job is a DUPLICATE when its audio matches audio already in the database
(same call, even re-encoded, renamed, trimmed, or only partly overlapping),
or when any media file is byte-identical to one already registered.

Usage:
  dedup.py scan  <jobs_root> [--db DB]        register every job folder (rebuild)
  dedup.py check <job_dir>   [--db DB]        compare one job against the database (exit 2 = duplicate)
  dedup.py add   <job_dir>   [--db DB]        register one job (after check passed)
  dedup.py report            [--db DB]        list duplicate groups inside the database
"""
import sys, os, json, hashlib, subprocess, zipfile, tempfile, base64, zlib, argparse, re
import numpy as np
from PIL import Image

AUDIO_EXT = {'.mp4', '.m4a', '.ogg', '.opus', '.mp3', '.amr', '.aac', '.wav', '.mov', '.3gp', '.webm', '.flac'}
IMG_EXT = {'.jpg', '.jpeg', '.png', '.webp', '.heic'}
SR = 8000; WIN = 1024; HOP = 256          # 32 ms per sub-fingerprint
FPS = SR / HOP
DEFAULT_DB = '/home/claude/gen/dedup-db.json'

# ---------------- fingerprints ----------------
def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()

def decode(path):
    p = subprocess.run(['ffmpeg', '-v', 'error', '-i', path, '-vn', '-ac', '1', '-ar', str(SR), '-f', 's16le', '-'],
                       capture_output=True)
    x = np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32)
    return x

_edges = None
def audio_fp(x):
    """Haitsma-Kalker style 32-bit sub-fingerprints (bands 300-3400 Hz)."""
    global _edges
    if len(x) < WIN * 4:
        return np.zeros(0, dtype=np.uint32)
    n = 1 + (len(x) - WIN) // HOP
    idx = np.arange(WIN)[None, :] + HOP * np.arange(n)[:, None]
    fr = x[idx] * np.hanning(WIN)[None, :]
    spec = np.abs(np.fft.rfft(fr, axis=1)) ** 2
    if _edges is None:
        freqs = np.fft.rfftfreq(WIN, 1 / SR)
        e = np.geomspace(300, 3400, 34)
        _edges = [(np.searchsorted(freqs, e[i]), np.searchsorted(freqs, e[i + 1])) for i in range(33)]
    E = np.stack([spec[:, a:b].sum(1) for a, b in _edges], 1) + 1e-9
    d = (E[1:, :-1] - E[1:, 1:]) - (E[:-1, :-1] - E[:-1, 1:])
    bits = (d > 0).astype(np.uint32)
    fp = np.zeros(bits.shape[0], dtype=np.uint32)
    for k in range(32):
        fp |= bits[:, k] << k
    # mark near-silent frames (they carry no information)
    energy = E.sum(1)[1:]
    thr = np.percentile(energy, 20) * 1.5 if len(energy) else 0
    fp[energy < thr] = 0
    return fp

def pack(a):
    return base64.b64encode(zlib.compress(a.astype('<u4').tobytes(), 9)).decode()

def unpack(s):
    return np.frombuffer(zlib.decompress(base64.b64decode(s)), dtype='<u4')

POP = np.array([bin(i).count('1') for i in range(256)], dtype=np.uint8)
def popcount32(v):
    v = v.astype(np.uint32)
    return POP[v & 255] + POP[(v >> 8) & 255] + POP[(v >> 16) & 255] + POP[v >> 24]

def compare_audio(a, b):
    """Return (overlap_seconds, bit_error_rate, offset_seconds) of the best alignment."""
    if len(a) < 50 or len(b) < 50:
        return 0.0, 1.0, 0.0
    pos = {}
    for i, v in enumerate(a):
        if v:
            pos.setdefault(int(v), []).append(i)
    votes = {}
    for j, v in enumerate(b):
        if v:
            for i in pos.get(int(v), ())[:20]:
                votes[i - j] = votes.get(i - j, 0) + 1
    if not votes:
        # fall back to coarse cross-search on a decimated grid
        cands = range(-len(b) + 50, len(a) - 50, 8)
    else:
        top = sorted(votes.items(), key=lambda kv: -kv[1])[:8]
        cands = sorted({o + d for o, _ in top for d in range(-3, 4)})
    best = (0.0, 1.0, 0.0)
    for off in cands:
        i0 = max(0, off); j0 = max(0, -off)
        L = min(len(a) - i0, len(b) - j0)
        if L < 50:
            continue
        aa = a[i0:i0 + L]; bb = b[j0:j0 + L]
        m = (aa != 0) & (bb != 0)
        if m.sum() < 50:
            continue
        ber = popcount32(aa[m] ^ bb[m]).sum() / (32.0 * m.sum())
        ov = m.sum() / FPS
        if ber < best[1] - 1e-9 or (abs(ber - best[1]) < 1e-9 and ov > best[0]):
            best = (float(ov), float(ber), off / FPS)
    return best

def dhash(path, size=16):
    im = Image.open(path).convert('L').resize((size + 1, size), Image.LANCZOS)
    a = np.asarray(im, dtype=np.int16)
    bits = (a[:, 1:] > a[:, :-1]).flatten()
    return ''.join('1' if b else '0' for b in bits)

def hamming(x, y):
    return sum(c1 != c2 for c1, c2 in zip(x, y))

# ---------------- job registration ----------------
def media_files(job_dir):
    """Yield (display_name, real_path) for every media file, expanding zips."""
    fdir = os.path.join(job_dir, 'files')
    if not os.path.isdir(fdir):
        fdir = job_dir
    tmp = None
    for root, _, files in os.walk(fdir):
        for f in sorted(files):
            p = os.path.join(root, f)
            ext = os.path.splitext(f)[1].lower()
            if ext == '.zip':
                tmp = tmp or tempfile.mkdtemp(prefix='dz_')
                yield (os.path.relpath(p, fdir), p, 'zip')
                with zipfile.ZipFile(p) as z:
                    for zi in z.infolist():
                        if zi.is_dir():
                            continue
                        e2 = os.path.splitext(zi.filename)[1].lower()
                        if e2 in AUDIO_EXT or e2 in IMG_EXT:
                            out = os.path.join(tmp, hashlib.md5(zi.filename.encode()).hexdigest() + e2)
                            with z.open(zi) as src, open(out, 'wb') as dst:
                                dst.write(src.read())
                            yield (os.path.relpath(p, fdir) + '!' + zi.filename, out, None)
            elif ext in AUDIO_EXT or ext in IMG_EXT:
                yield (os.path.relpath(p, fdir), p, None)

def job_id_of(job_dir):
    b = os.path.basename(os.path.normpath(job_dir))
    return b[4:] if b.startswith('job-') else b

def fingerprint_job(job_dir):
    rec = {'job': job_id_of(job_dir), 'files': [], 'audio': [], 'images': []}
    for name, path, kind in media_files(job_dir):
        h = sha256(path)
        ext = os.path.splitext(path)[1].lower()
        rec['files'].append({'name': name, 'sha256': h, 'size': os.path.getsize(path), 'code': 'F-' + h[:8]})
        if kind == 'zip':
            continue
        if ext in AUDIO_EXT:
            x = decode(path)
            if len(x) < SR:  # <1 s or no audio stream
                continue
            fp = audio_fp(x)
            code = 'A-' + hashlib.sha1(fp[fp != 0][:4000].tobytes()).hexdigest()[:8]
            rec['audio'].append({'name': name, 'duration': round(len(x) / SR, 1), 'code': code, 'fp': pack(fp)})
        elif ext in IMG_EXT:
            try:
                dh = dhash(path)
            except Exception:
                continue
            rec['images'].append({'name': name, 'dhash': dh, 'code': 'I-' + hex(int(dh, 2))[2:10]})
    return rec

# ---------------- database ----------------
def load_db(p):
    if os.path.exists(p):
        return json.load(open(p))
    return {'version': 1, 'jobs': {}}

def save_db(db, p):
    tmp = p + '.tmp'
    json.dump(db, open(tmp, 'w'), ensure_ascii=False)
    os.replace(tmp, p)

AUDIO_BER = 0.30        # same call if bit error rate below this...
AUDIO_MIN_OVERLAP = 8.0  # ...over at least this many seconds of non-silent audio
IMG_HAM = 6              # near-identical screenshot (of 256 bits)

def find_matches(rec, db, skip_job=None):
    out = []
    shas = {f['sha256'] for f in rec['files']}
    for jid, other in db['jobs'].items():
        if jid == skip_job:
            continue
        for f in other['files']:
            if f['sha256'] in shas:
                mine = [x['name'] for x in rec['files'] if x['sha256'] == f['sha256']]
                out.append({'type': 'exact-file', 'job': jid, 'mine': mine[0], 'theirs': f['name'], 'code': f['code'],
                            'level': 'DUPLICATE'})
        for a in rec['audio']:
            fa = unpack(a['fp'])
            for b in other['audio']:
                if abs(a['duration'] - b['duration']) > 0.5 * max(a['duration'], b['duration']) + 30 and False:
                    continue
                ov, ber, off = compare_audio(fa, unpack(b['fp']))
                if ber < AUDIO_BER and ov >= AUDIO_MIN_OVERLAP:
                    short = min(a['duration'], b['duration'])
                    out.append({'type': 'same-audio', 'job': jid, 'mine': a['name'], 'theirs': b['name'],
                                'overlap_s': round(ov, 1), 'ber': round(ber, 3), 'offset_s': round(off, 1),
                                'coverage': round(ov / max(short, 1), 2), 'code': b['code'], 'level': 'DUPLICATE'})
        for im in rec['images']:
            for o in other['images']:
                d = hamming(im['dhash'], o['dhash'])
                if d <= IMG_HAM:
                    out.append({'type': 'same-image', 'job': jid, 'mine': im['name'], 'theirs': o['name'],
                                'distance': d, 'code': o['code'], 'level': 'CHECK'})
    # de-duplicate exact file hits that are also image hits
    return out

def verdict(matches):
    return 'DUPLICATE' if any(m['level'] == 'DUPLICATE' for m in matches) else ('CHECK' if matches else 'NEW')

def strip(rec):
    return rec

# ---------------- commands ----------------
def cmd_scan(root, dbp):
    db = load_db(dbp)
    jobs = sorted(d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)) and d.startswith('job-'))
    trash = os.path.join(root, '_trash')
    if os.path.isdir(trash):
        jobs += ['_trash/' + d for d in sorted(os.listdir(trash)) if d.startswith('job-')]
    for d in jobs:
        rec = fingerprint_job(os.path.join(root, d))
        if d.startswith('_trash/'):
            rec['job'] = 'trash:' + rec['job']
        db['jobs'][rec['job']] = rec
        print(f"{rec['job']}: files={len(rec['files'])} audio={[(a['code'], a['duration']) for a in rec['audio']]} images={len(rec['images'])}", flush=True)
    save_db(db, dbp)

def cmd_check(job_dir, dbp, quiet=False):
    db = load_db(dbp)
    rec = fingerprint_job(job_dir)
    m = find_matches(rec, db, skip_job=rec['job'])
    v = verdict(m)
    res = {'job': rec['job'], 'verdict': v, 'codes': {'audio': [a['code'] for a in rec['audio']],
           'files': [f['code'] for f in rec['files']]}, 'matches': m}
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return rec, v

def cmd_add(job_dir, dbp):
    db = load_db(dbp)
    rec = fingerprint_job(job_dir)
    db['jobs'][rec['job']] = rec
    save_db(db, dbp)
    print('registered', rec['job'], [a['code'] for a in rec['audio']])

def cmd_report(dbp):
    db = load_db(dbp)
    seen = set(); groups = []
    for jid, rec in db['jobs'].items():
        m = find_matches(rec, db, skip_job=jid)
        for x in m:
            key = tuple(sorted([jid, x['job']])) + (x['type'],)
            if key in seen:
                continue
            seen.add(key)
            groups.append((jid, x))
    for jid, x in sorted(groups, key=lambda g: (g[1]['level'], g[0])):
        extra = {k: v for k, v in x.items() if k in ('overlap_s', 'ber', 'coverage', 'distance')}
        print(f"{x['level']:9} {x['type']:10} {jid} <-> {x['job']}  [{x['mine']} | {x['theirs']}] {extra}")

if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd'); ap.add_argument('path', nargs='?'); ap.add_argument('--db', default=DEFAULT_DB)
    a = ap.parse_args()
    if a.cmd == 'scan': cmd_scan(a.path, a.db)
    elif a.cmd == 'check':
        _, v = cmd_check(a.path, a.db); sys.exit(2 if v == 'DUPLICATE' else 0)
    elif a.cmd == 'add': cmd_add(a.path, a.db)
    elif a.cmd == 'report': cmd_report(a.db)
