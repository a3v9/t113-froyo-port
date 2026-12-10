"""Android boot image (v0) and newc cpio helpers.

  python -I bootimg.py unpack <boot.img> <outdir>     -> kernel, ramdisk.cpio.gz, header.txt, ramdisk/
  python -I bootimg.py info <boot.img>
Library: read_bootimg(), write_bootimg(), read_cpio(), write_cpio()
"""
import os, struct, sys, zlib, gzip, hashlib, io, stat

HDR = '<8s10I16s512s32s'


def read_bootimg(path):
    d = open(path, 'rb').read()
    if d[:8] != b'ANDROID!':
        raise ValueError('not an Android boot image: ' + path)
    (magic, ks, ka, rs, ra, ss, sa, ta, ps, hv, osv, name, cmd, _id) = struct.unpack_from(HDR, d)
    def al(n): return (n + ps - 1) // ps * ps
    ko = ps; ro = ko + al(ks); so = ro + al(rs)
    return dict(kernel=d[ko:ko + ks], ramdisk=d[ro:ro + rs], second=d[so:so + ss],
                kernel_addr=ka, ramdisk_addr=ra, second_addr=sa, tags_addr=ta,
                page_size=ps, header_version=hv, os_version=osv,
                name=name.rstrip(b'\0'), cmdline=cmd.rstrip(b'\0'))


def write_bootimg(path, b):
    ps = b['page_size']
    k, r, s = b['kernel'], b['ramdisk'], b.get('second', b'')
    sha = hashlib.sha1()
    for blob in (k, r, s):
        sha.update(blob); sha.update(struct.pack('<I', len(blob)))
    hdr = struct.pack(HDR, b'ANDROID!', len(k), b['kernel_addr'], len(r), b['ramdisk_addr'],
                      len(s), b['second_addr'], b['tags_addr'], ps, b.get('header_version', 0),
                      b.get('os_version', 0), b.get('name', b''), b['cmdline'], sha.digest())
    def pad(x): return x + b'\0' * ((-len(x)) % ps)
    out = pad(hdr) + pad(k) + pad(r) + (pad(s) if s else b'')
    open(path, 'wb').write(out)
    return len(out)


def decompress_ramdisk(r):
    if r[:2] == b'\x1f\x8b':
        return zlib.decompressobj(31).decompress(r)
    import lzma
    return lzma.decompress(r)


def read_cpio(data):
    """-> list of (name, mode, data) in archive order"""
    out = []; o = 0
    while o + 110 <= len(data):
        h = data[o:o + 110]
        if h[:6] not in (b'070701', b'070702'):
            raise ValueError('bad cpio magic at %d' % o)
        f = [int(h[6 + 8 * i:14 + 8 * i], 16) for i in range(13)]
        mode, fs, ns = f[1], f[6], f[11]
        name = data[o + 110:o + 110 + ns - 1].decode()
        o = (o + 110 + ns + 3) & ~3
        body = data[o:o + fs]; o = (o + fs + 3) & ~3
        if name == 'TRAILER!!!':
            break
        out.append((name, mode, body))
    return out


def write_cpio(entries):
    """entries: list of (name, mode, data). uid/gid 0, mtime 0."""
    buf = io.BytesIO(); ino = 300000
    def put(name, mode, body):
        nonlocal ino
        nb = name.encode() + b'\0'
        hdr = '070701' + ''.join('%08X' % v for v in (
            ino, mode, 0, 0, 1, 0, len(body), 0, 0, 0, 0, len(nb), 0))
        buf.write(hdr.encode() + nb); buf.write(b'\0' * ((-buf.tell()) % 4))
        buf.write(body); buf.write(b'\0' * ((-buf.tell()) % 4))
        ino += 1
    for n, m, d in entries:
        put(n, m, d)
    put('TRAILER!!!', 0, b'')
    return buf.getvalue()


def gzip_bytes(b):
    return gzip.compress(b, compresslevel=9, mtime=0)


def extract_cpio(entries, outdir):
    """Writes files to disk for inspection; symlinks are written as '<name>.symlink' text files."""
    for name, mode, body in entries:
        p = os.path.join(outdir, name)
        if stat.S_ISDIR(mode):
            os.makedirs(p, exist_ok=True)
        elif stat.S_ISLNK(mode):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p + '.symlink', 'wb').write(body)
        else:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, 'wb').write(body)


if __name__ == '__main__':
    cmd, img = sys.argv[1], sys.argv[2]
    b = read_bootimg(img)
    info = ('kernel %d @%#x\nramdisk %d @%#x\nsecond %d @%#x\ntags @%#x\npage %d\nname %r\ncmdline %r\n'
            % (len(b['kernel']), b['kernel_addr'], len(b['ramdisk']), b['ramdisk_addr'],
               len(b['second']), b['second_addr'], b['tags_addr'], b['page_size'], b['name'], b['cmdline']))
    if cmd == 'info':
        print(info)
    elif cmd == 'unpack':
        out = sys.argv[3]; os.makedirs(out, exist_ok=True)
        open(os.path.join(out, 'kernel'), 'wb').write(b['kernel'])
        open(os.path.join(out, 'ramdisk.img'), 'wb').write(b['ramdisk'])
        open(os.path.join(out, 'header.txt'), 'w').write(info)
        ents = read_cpio(decompress_ramdisk(b['ramdisk']))
        extract_cpio(ents, os.path.join(out, 'ramdisk'))
        with open(os.path.join(out, 'modes.txt'), 'w') as f:
            for n, m, d in ents:
                f.write('%06o %s\n' % (m, n))
        print(info, len(ents), 'ramdisk entries')
