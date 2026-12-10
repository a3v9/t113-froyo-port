"""Build the SM-T113 Froyo port flashable zip.

  python -I tools/build.py --t113-boot <T113 stock boot.img> --p1010-boot <P1010 normalboot.img> [--version N]

Inputs (prepared once, see README.md):
  work/p1010_system/ + work/p1010_system.manifest.json   (tools/rfs.py extract of P1010 system.rfs)
  work/t113_pick/                                         (files pulled from the T113 system.img)
  ramdisk-src/  system-overlay/  installer/update-binary
Output: out/T113-Froyo-2.2.1-v<N>.zip  (+ out/boot-unpatched.img, out/build-log.txt)
"""
import argparse, fnmatch, io, json, os, re, sys, tarfile, time, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import bootimg  # noqa: E402

# ----------------------------------------------------------------------------------------
# What changes in the P1010 /system
REMOVE = [
    'lib/egl/libEGL_POWERVR_SGX530_125.so',       # PowerVR (OMAP3) GPU: no such GPU on sc8830
    'lib/egl/libGLESv1_CM_POWERVR_SGX530_125.so',
    'lib/egl/libGLESv2_POWERVR_SGX530_125.so',
    'lib/hw/gralloc.omap3.so',                    # -> gralloc.default.so (plain fb0)
    'lib/hw/overlay.omap3.so',                    # OMAP DSS overlay
    'lib/hw/lights.omap3.so',                     # drives /sys/class/backlight/omap_bl
    'lib/hw/sensors.GT-P1010.so',                 # P1010 sensor chips
    'lib/hw/sensors.GT-P1003.so',
]
BUILD_PROP_SET = {
    'ro.board.platform': 'sc8830',     # stop omap3 HAL lookups
    'ro.sf.hwrotation': '270',         # T113 panel (from T113 build.prop)
    'wifi.interface': 'wlan0',         # bcmdhd
}
BUILD_PROP_DROP = ['rild.libpath', 'rild.libargs']

PLACEHOLDERS = {'SYSTEM': b'/dev/block/__SYSTEM__', 'DATA': b'/dev/block/__DATA____',
                'CACHE': b'/dev/block/__CACHE___'}

# Froyo android_filesystem_config.h (paths relative to the device root)
AID = dict(root=0, system=1000, radio=1001, bluetooth=1002, audio=1005, dhcp=1014,
           shell=2000, cache=2001, net_bt=3002)
DIR_RULES = [
    (0o755, 'root', 'shell', 'system/bin'), (0o755, 'root', 'shell', 'system/vendor'),
    (0o755, 'root', 'shell', 'system/xbin'), (0o755, 'root', 'root', 'system/etc/ppp'),
]
FILE_RULES = [
    (0o440, 'root', 'shell', 'system/etc/init.goldfish.rc'),
    (0o550, 'root', 'shell', 'system/etc/init.goldfish.sh'),
    (0o550, 'root', 'shell', 'system/etc/init.ril'),
    (0o550, 'dhcp', 'shell', 'system/etc/dhcpcd/dhcpcd-run-hooks'),
    (0o440, 'bluetooth', 'bluetooth', 'system/etc/dbus.conf'),
    (0o440, 'bluetooth', 'bluetooth', 'system/etc/bluetooth/main.conf'),
    (0o440, 'bluetooth', 'bluetooth', 'system/etc/bluetooth/input.conf'),
    (0o440, 'bluetooth', 'bluetooth', 'system/etc/bluetooth/audio.conf'),
    (0o440, 'bluetooth', 'bluetooth', 'system/etc/bluetooth/network.conf'),
    (0o444, 'net_bt', 'net_bt', 'system/etc/bluetooth/blacklist.conf'),
    (0o640, 'system', 'system', 'system/etc/bluetooth/auto_pairing.conf'),
    (0o444, 'radio', 'audio', 'system/etc/AudioPara4.csv'),
    (0o555, 'root', 'root', 'system/etc/ppp/*'),
    (0o6755, 'root', 'root', 'system/xbin/su'),
    (0o6755, 'root', 'root', 'system/xbin/librank'),
    (0o6755, 'root', 'root', 'system/xbin/procrank'),
    (0o6755, 'root', 'root', 'system/xbin/procmem'),
    (0o6755, 'root', 'root', 'system/xbin/tcpdump'),
    (0o4770, 'root', 'radio', 'system/bin/pppd-ril'),
    (0o755, 'root', 'shell', 'system/bin/*'),
    (0o755, 'root', 'shell', 'system/xbin/*'),
]


def fs_config(rel, is_dir):
    p = 'system/' + rel
    if is_dir:
        for m, u, g, pref in DIR_RULES:
            if p == pref:
                return m, AID[u], AID[g]
        return 0o755, 0, 0
    for m, u, g, pref in FILE_RULES:
        if (pref.endswith('*') and p.startswith(pref[:-1])) or p == pref:
            return m, AID[u], AID[g]
    return 0o644, 0, 0


# ----------------------------------------------------------------------------------------
def build_ramdisk(p1010_boot, log):
    src = {n: (m, d) for n, m, d in bootimg.read_cpio(bootimg.decompress_ramdisk(bootimg.read_bootimg(p1010_boot)['ramdisk']))}
    rd = os.path.join(ROOT, 'ramdisk-src')
    ents = [(d, 0o40000 | m, b'') for d, m in
            (('data', 0o771), ('dev', 0o755), ('proc', 0o755), ('sbin', 0o750), ('sys', 0o755), ('system', 0o755))]
    ents += [('init', 0o100750, src['init'][1]),                       # Froyo init (static)
             ('sbin/adbd', 0o100750, src['sbin/adbd'][1]),             # Froyo adbd (static)
             ('default.prop', 0o100644, open(os.path.join(rd, 'default.prop'), 'rb').read()),
             ('init.rc', 0o100750, open(os.path.join(rd, 'init.rc'), 'rb').read())]
    initrc = ents[-1][2]
    for k, v in PLACEHOLDERS.items():
        log('init.rc placeholder %-6s x%d' % (k, initrc.count(v)))
    # Uncompressed newc cpio: the kernel accepts it, and it keeps init.rc at fixed byte
    # offsets so the installer can patch partition numbers in place.
    return bootimg.write_cpio(ents)


def build_boot(t113_boot, ramdisk, out_path, log):
    b = bootimg.read_bootimg(t113_boot)
    log('T113 kernel %d bytes, cmdline %r' % (len(b['kernel']), b['cmdline']))
    b['ramdisk'] = ramdisk
    b['second'] = b''
    size = bootimg.write_bootimg(out_path, b)
    data = open(out_path, 'rb').read()
    offs = []
    for k, v in PLACEHOLDERS.items():
        for m in re.finditer(re.escape(v), data):
            offs.append((k, m.start()))
    offs.sort(key=lambda x: x[1])
    log('boot.img %d bytes, %d placeholder sites' % (size, len(offs)))
    return offs


def build_system(log):
    base = os.path.join(ROOT, 'work', 'p1010_system')
    man = json.load(open(base + '.manifest.json'))
    files = {}   # rel -> bytes
    for rel in man['files']:
        files[rel] = os.path.join(base, rel)
    dirs = set(man['dirs'])
    links = dict(man['links'])
    for rel in REMOVE:
        if files.pop(rel, None) is None:
            log('WARN remove: %s not present' % rel)
    for ov in ('system-overlay', os.path.join('work', 't113_pick')):
        od = os.path.join(ROOT, ov)
        for dp, dn, fn in os.walk(od):
            for f in fn:
                full = os.path.join(dp, f)
                rel = os.path.relpath(full, od).replace(os.sep, '/')
                log('overlay %s: %s%s' % (ov, rel, ' (replaces)' if rel in files else ''))
                files[rel] = full
                d = os.path.dirname(rel)
                while d:
                    dirs.add(d); d = os.path.dirname(d)
    # build.prop
    bp = open(files['build.prop'], 'rb').read().decode('latin1').splitlines()
    out, seen = [], set()
    for line in bp:
        k = line.split('=', 1)[0].strip()
        if k in BUILD_PROP_DROP:
            continue
        if k in BUILD_PROP_SET:
            if k in seen:
                continue
            line = '%s=%s' % (k, BUILD_PROP_SET[k]); seen.add(k)
        if k == 'ro.build.display.id':
            line = 'ro.build.display.id=FROYO.UJKB4 (SM-T113 port)'
        out.append(line)
    for k, v in BUILD_PROP_SET.items():
        if k not in seen:
            out.append('%s=%s' % (k, v))
    files['build.prop'] = ('\n'.join(out) + '\n').encode('latin1')
    return dirs, files, links


def write_system_tar(dirs, files, links, path):
    perms = ['#!/sbin/sh', '# generated by tools/build.py: ownership/modes/symlinks for /system',
             'chown -R 0:0 /system', 'find /system -type d -exec chmod 0755 {} \\;',
             'find /system -type f -exec chmod 0644 {} \\;']
    with tarfile.open(path, 'w', format=tarfile.GNU_FORMAT) as t:
        def add(rel, kind, data=b'', target=''):
            m, u, g = fs_config(rel, kind == 'dir')
            ti = tarfile.TarInfo(rel); ti.uid, ti.gid, ti.mtime = u, g, 1293840000
            ti.uname = ti.gname = ''
            if kind == 'dir':
                ti.type, ti.mode = tarfile.DIRTYPE, m
                t.addfile(ti)
            elif kind == 'link':
                ti.type, ti.linkname, ti.mode = tarfile.SYMTYPE, target, 0o777
                t.addfile(ti)
                return
            else:
                ti.size, ti.mode = len(data), m
                t.addfile(ti, io.BytesIO(data))
            if (m, u, g) != ((0o755, 0, 0) if kind == 'dir' else (0o644, 0, 0)):
                perms.append('chown %d:%d /system/%s; chmod %o /system/%s' % (u, g, rel, m, rel))
        for d in sorted(dirs):
            add(d, 'dir')
        for rel in sorted(files):
            v = files[rel]
            add(rel, 'file', v if isinstance(v, bytes) else open(v, 'rb').read())
        for rel in sorted(links):
            add(rel, 'link', target=links[rel])
            perms.append('rm -f /system/%s; ln -s %s /system/%s' % (rel, links[rel], rel))
    perms.append('exit 0')
    return ('\n'.join(perms) + '\n').encode()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--t113-boot', required=True)
    ap.add_argument('--p1010-boot', required=True)
    ap.add_argument('--version', default='1')
    a = ap.parse_args()
    outd = os.path.join(ROOT, 'out'); os.makedirs(outd, exist_ok=True)
    logl = []
    def log(s):
        print(s); logl.append(s)

    ramdisk = build_ramdisk(a.p1010_boot, log)
    boot_path = os.path.join(outd, 'boot-unpatched.img')
    offs = build_boot(a.t113_boot, ramdisk, boot_path, log)
    want = sum(open(os.path.join(ROOT, 'ramdisk-src', 'init.rc'), 'rb').read().count(v) for v in PLACEHOLDERS.values())
    assert len(offs) == want, 'placeholder found outside init.rc (%d vs %d)' % (len(offs), want)

    dirs, files, links = build_system(log)
    tar_path = os.path.join(outd, 'system.tar')
    perms = write_system_tar(dirs, files, links, tar_path)
    log('system.tar: %d dirs, %d files, %d links, %d bytes' % (len(dirs), len(files), len(links), os.path.getsize(tar_path)))

    zpath = os.path.join(outd, 'T113-Froyo-2.2.1-v%s.zip' % a.version)
    with zipfile.ZipFile(zpath, 'w', zipfile.ZIP_DEFLATED) as z:
        def zadd(name, data):
            zi = zipfile.ZipInfo(name, (2009, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o100755 << 16
            z.writestr(zi, data)
        zadd('META-INF/com/google/android/update-binary',
             open(os.path.join(ROOT, 'installer', 'update-binary'), 'rb').read().replace(b'\r\n', b'\n'))
        zadd('META-INF/com/google/android/updater-script', b'# dummy - see update-binary\n')
        zadd('boot.img', open(boot_path, 'rb').read())
        zadd('perms.sh', perms)
        zadd('placeholders.txt', ''.join('%s %d\n' % o for o in offs).encode())
        zi = zipfile.ZipInfo('system.tar', (2009, 1, 1, 0, 0, 0)); zi.compress_type = zipfile.ZIP_DEFLATED
        with open(tar_path, 'rb') as src, z.open(zi, 'w') as dst:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                dst.write(chunk)
    os.remove(tar_path)
    log('wrote %s (%d bytes)' % (zpath, os.path.getsize(zpath)))
    open(os.path.join(outd, 'build-log.txt'), 'w').write('\n'.join(logl) + '\n')


if __name__ == '__main__':
    main()
