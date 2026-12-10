"""Read-only reader for Samsung RFS (FAT16/FAT32 with VFAT long names) images.

  python -I rfs.py ls <image>                 list every entry with raw dir-entry flags
  python -I rfs.py extract <image> <outdir>   extract files; writes <outdir>.manifest.json
Symlinks: RFS marks a link in the dir entry (ctime-ms byte 0xd7) and stores the target as a
small binary record (see link_target). The manifest lists them so the packer can recreate them.
"""
import json, os, struct, sys


class Fat:
    def __init__(self, path):
        self.f = open(path, 'rb')
        bs = self.f.read(512)
        self.bps, self.spc = struct.unpack_from('<HB', bs, 11)
        self.rsv, self.nfat = struct.unpack_from('<HB', bs, 14)
        rootents, tot16, _, fatsz16 = struct.unpack_from('<HHBH', bs, 17)
        tot32, = struct.unpack_from('<I', bs, 32)
        fatsz32, = struct.unpack_from('<I', bs, 36)
        self.fat32 = fatsz16 == 0
        fatsz = fatsz32 if self.fat32 else fatsz16
        self.root_clus = struct.unpack_from('<I', bs, 44)[0] if self.fat32 else None
        self.cs = self.bps * self.spc
        self.f.seek(self.rsv * self.bps)
        self.fat = self.f.read(fatsz * self.bps)
        root_secs = (rootents * 32 + self.bps - 1) // self.bps
        self.root_off = (self.rsv + self.nfat * fatsz) * self.bps
        self.root_len = rootents * 32
        self.data_off = self.root_off + root_secs * self.bps
        self.eoc = 0x0FFFFFF8 if self.fat32 else 0xFFF8

    def chain(self, c):
        seen = 0
        while 2 <= c < self.eoc:
            yield c
            c = (struct.unpack_from('<I', self.fat, c * 4)[0] & 0x0FFFFFFF) if self.fat32 \
                else struct.unpack_from('<H', self.fat, c * 2)[0]
            seen += 1
            if seen > 1 << 22:
                raise ValueError('FAT loop')

    def read_chain(self, c, size=None):
        out = bytearray()
        for cl in self.chain(c):
            self.f.seek(self.data_off + (cl - 2) * self.cs)
            out += self.f.read(self.cs)
            if size is not None and len(out) >= size:
                break
        return bytes(out[:size] if size is not None else out)

    def dir_bytes(self, clus):
        if clus == 0 and not self.fat32:
            self.f.seek(self.root_off)
            return self.f.read(self.root_len)
        return self.read_chain(clus or self.root_clus)

    def entries(self, clus):
        raw = self.dir_bytes(clus); lfn = {}
        for o in range(0, len(raw), 32):
            e = raw[o:o + 32]
            if e[0] == 0:
                break
            if e[0] == 0xE5:
                lfn = {}; continue
            attr = e[11]
            if attr == 0x0F:
                seq = e[0] & 0x1F
                part = e[1:11] + e[14:26] + e[28:32]
                lfn[seq] = part.decode('utf-16le', 'replace').split('\0')[0].replace('￿', '')
                continue
            short = e[0:8].decode('latin1').rstrip() + ('.' + e[8:11].decode('latin1').rstrip() if e[8:11].strip() else '')
            if (e[12] & 0x08) and '.' not in short:
                short = short.lower()
            name = ''.join(lfn[k] for k in sorted(lfn)) if lfn else short
            lfn = {}
            if attr & 0x08 or name in ('.', '..'):
                continue
            clus = struct.unpack_from('<H', e, 26)[0] | (struct.unpack_from('<H', e, 20)[0] << 16 if self.fat32 else 0)
            size = struct.unpack_from('<I', e, 28)[0]
            yield dict(name=name, attr=attr, ntres=e[12], ctms=e[13], ctime=struct.unpack_from('<H', e, 14)[0],
                       cdate=struct.unpack_from('<H', e, 16)[0], adate=struct.unpack_from('<H', e, 18)[0],
                       clus=clus, size=size)

    def walk(self, clus=0, prefix=''):
        for e in self.entries(clus):
            p = prefix + e['name']
            e['path'] = p
            yield e
            if e['attr'] & 0x10:
                yield from self.walk(e['clus'], p + '/')


LINK_MAGIC = b'\x99\x86\xa7\xdf'


def is_link(e):
    # RFS marks links with ctime-ms byte 0xd7 and no archive bit (seen on P1010 system.rfs)
    return not (e['attr'] & 0x30) and e['ctms'] == 0xd7


def link_target(body):
    # magic(4) u16(?) u16 nchars, UTF-16LE target, NUL, 8-byte trailer
    if body[:4] != LINK_MAGIC:
        raise ValueError('unknown RFS link body %r' % body[:16])
    n = struct.unpack_from('<H', body, 6)[0]
    return body[8:8 + 2 * n].decode('utf-16le')


if __name__ == '__main__':
    cmd, img = sys.argv[1], sys.argv[2]
    fs = Fat(img)
    if cmd == 'ls':
        for e in fs.walk():
            print('%02x %02x %02x %04x %04x %8d %s' % (e['attr'], e['ntres'], e['ctms'], e['ctime'], e['adate'], e['size'], e['path']))
    elif cmd == 'extract':
        out = sys.argv[3]; man = {'dirs': [], 'files': [], 'links': {}}
        for e in fs.walk():
            dst = os.path.join(out, e['path'])
            if e['attr'] & 0x10:
                os.makedirs(dst, exist_ok=True); man['dirs'].append(e['path']); continue
            body = fs.read_chain(e['clus'], e['size']) if e['size'] else b''
            if is_link(e):
                man['links'][e['path']] = link_target(body); continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            open(dst, 'wb').write(body); man['files'].append(e['path'])
        json.dump(man, open(out.rstrip('/\\') + '.manifest.json', 'w'), indent=1)
        print(len(man['dirs']), 'dirs', len(man['files']), 'files', len(man['links']), 'links')
