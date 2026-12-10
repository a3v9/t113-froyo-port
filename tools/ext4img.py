"""Read-only ext4 reader that works directly on Android sparse images (or raw images).

  python -I ext4img.py ls <img> [dir]                 list a directory
  python -I ext4img.py find <img> <regex>             list matching paths (whole tree)
  python -I ext4img.py get <img> <path> <dest>        extract one file (or a directory, recursively)
Handles extents and classic block maps; enough for stock Samsung KK system images.
"""
import os, re, struct, sys

SPARSE_MAGIC = 0xED26FF3A


class Dev:
    """Random-access view of a raw or sparse image."""
    def __init__(self, path):
        self.f = open(path, 'rb')
        h = self.f.read(28)
        magic, = struct.unpack_from('<I', h)
        self.sparse = magic == SPARSE_MAGIC
        if not self.sparse:
            return
        (_, maj, mnr, fhs, chs, self.bs, nblk, nchunk, _) = struct.unpack('<IHHHHIIII', h)
        self.map = []  # (first_block, nblocks, kind, file_off_or_fill)
        off = fhs; blk = 0
        for _ in range(nchunk):
            self.f.seek(off)
            ct, _, sz, tot = struct.unpack('<HHII', self.f.read(12))
            data = off + chs
            if ct == 0xCAC1:
                self.map.append((blk, sz, 'raw', data))
            elif ct == 0xCAC2:
                self.f.seek(data); self.map.append((blk, sz, 'fill', self.f.read(4)))
            blk += sz; off += tot
        self.starts = [m[0] for m in self.map]

    def read(self, pos, n):
        if not self.sparse:
            self.f.seek(pos); return self.f.read(n)
        import bisect
        out = bytearray()
        while n > 0:
            blk, inb = divmod(pos, self.bs)
            i = bisect.bisect_right(self.starts, blk) - 1
            take = n
            if i >= 0 and blk < self.map[i][0] + self.map[i][1]:
                first, cnt, kind, v = self.map[i]
                take = min(n, (first + cnt) * self.bs - pos)
                if kind == 'raw':
                    self.f.seek(v + (pos - first * self.bs)); out += self.f.read(take)
                else:
                    rep = v * (self.bs // 4); s = pos % self.bs
                    out += (rep * (take // self.bs + 2))[s:s + take]
            else:
                # unmapped ("don't care") blocks read as zeros
                nxt = self.map[i + 1][0] * self.bs if i + 1 < len(self.map) else pos + n
                take = min(n, max(nxt - pos, 1)); out += b'\0' * take
            pos += take; n -= take
        return bytes(out)


class Ext4:
    def __init__(self, path):
        self.d = Dev(path)
        sb = self.d.read(1024, 1024)
        assert struct.unpack_from('<H', sb, 56)[0] == 0xEF53, 'not ext2/3/4'
        self.bs = 1024 << struct.unpack_from('<I', sb, 24)[0]
        self.ipg = struct.unpack_from('<I', sb, 40)[0]
        self.isz = struct.unpack_from('<H', sb, 88)[0]
        incompat = struct.unpack_from('<I', sb, 96)[0]
        self.desc = struct.unpack_from('<H', sb, 254)[0] if incompat & 0x80 else 32
        self.desc = self.desc or 32
        self.gdt = (1 if self.bs > 1024 else 2) * self.bs

    def inode(self, n):
        g, i = divmod(n - 1, self.ipg)
        gd = self.d.read(self.gdt + g * self.desc, self.desc)
        tbl = struct.unpack_from('<I', gd, 8)[0]
        if self.desc >= 64:
            tbl |= struct.unpack_from('<I', gd, 0x28)[0] << 32
        return self.d.read(tbl * self.bs + i * self.isz, self.isz)

    def blocks(self, ino):
        flags = struct.unpack_from('<I', ino, 32)[0]
        blk = ino[40:100]
        if flags & 0x80000:
            yield from self._extents(blk)
        else:
            ptr = list(struct.unpack('<15I', blk))
            for p in ptr[:12]:
                yield p
            for lvl, p in ((1, ptr[12]), (2, ptr[13]), (3, ptr[14])):
                yield from self._ind(p, lvl)

    def _ind(self, p, lvl):
        if not p:
            return
        arr = struct.unpack('<%dI' % (self.bs // 4), self.d.read(p * self.bs, self.bs))
        for q in arr:
            if lvl == 1:
                yield q
            else:
                yield from self._ind(q, lvl - 1)

    def _extents(self, node):
        magic, ent, _, depth = struct.unpack_from('<HHHH', node, 0)
        assert magic == 0xF30A
        res = []
        for k in range(ent):
            e = node[12 + 12 * k:24 + 12 * k]
            if depth == 0:
                lblk, ln, hi, lo = struct.unpack('<IHHI', e)
                if ln > 32768:
                    ln -= 32768  # uninitialised extent
                start = (hi << 32) | lo
                res.append((lblk, [start + j for j in range(ln)]))
            else:
                lblk, lo, hi, _ = struct.unpack('<IIHH', e)
                child = self.d.read(((hi << 32) | lo) * self.bs, self.bs)
                res.append((lblk, list(self._extents(child))))
        for lblk, bl in sorted(res):
            yield from bl

    def read_inode(self, n):
        ino = self.inode(n)
        size = struct.unpack_from('<I', ino, 4)[0] | (struct.unpack_from('<I', ino, 108)[0] << 32)
        mode = struct.unpack_from('<H', ino, 0)[0]
        if (mode & 0xF000) == 0xA000 and size < 60:
            return ino[40:40 + size]
        out = bytearray()
        for b in self.blocks(ino):
            out += self.d.read(b * self.bs, self.bs) if b else b'\0' * self.bs
            if len(out) >= size:
                break
        return bytes(out[:size])

    def mode(self, n):
        return struct.unpack_from('<H', self.inode(n), 0)[0]

    def listdir(self, n):
        data = self.read_inode(n); o = 0; out = []
        while o + 8 <= len(data):
            ino, rl, nl, ft = struct.unpack_from('<IHBB', data, o)
            if rl == 0:
                break
            if ino and nl:
                name = data[o + 8:o + 8 + nl].decode('utf-8', 'replace')
                if name not in ('.', '..'):
                    out.append((name, ino))
            o += rl
        return out

    def lookup(self, path):
        n = 2
        for part in [p for p in path.strip('/').split('/') if p]:
            d = dict(self.listdir(n))
            if part not in d:
                raise FileNotFoundError(path)
            n = d[part]
        return n

    def walk(self, n=2, prefix=''):
        for name, ino in self.listdir(n):
            p = prefix + name
            m = self.mode(ino)
            yield p, ino, m
            if (m & 0xF000) == 0x4000:
                yield from self.walk(ino, p + '/')

    def extract(self, n, dest):
        m = self.mode(n)
        if (m & 0xF000) == 0x4000:
            os.makedirs(dest, exist_ok=True)
            for name, ino in self.listdir(n):
                self.extract(ino, os.path.join(dest, name))
        elif (m & 0xF000) == 0xA000:
            open(dest + '.symlink', 'wb').write(self.read_inode(n))
        elif (m & 0xF000) == 0x8000:
            os.makedirs(os.path.dirname(dest) or '.', exist_ok=True)
            open(dest, 'wb').write(self.read_inode(n))


if __name__ == '__main__':
    cmd, img = sys.argv[1], sys.argv[2]
    fs = Ext4(img)
    if cmd == 'ls':
        for name, ino in fs.listdir(fs.lookup(sys.argv[3] if len(sys.argv) > 3 else '/')):
            print('%06o %s' % (fs.mode(ino), name))
    elif cmd == 'find':
        rx = re.compile(sys.argv[3])
        for p, ino, m in fs.walk():
            if rx.search(p):
                print('%06o %s' % (m, p))
    elif cmd == 'get':
        fs.extract(fs.lookup(sys.argv[3]), sys.argv[4])
