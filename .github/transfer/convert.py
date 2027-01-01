import base64, hashlib, json, re, shutil, struct, zipfile, io, zlib, binascii, os
from pathlib import Path
ROOT = 'offline-library/v1/'
META, MAIN, AUDIO, SETTINGS = ('manifest.json', 'aa/catalog.json', 'aa/catalog_sound.json', 'aa/settings.json')
INFO = (META, MAIN, AUDIO, SETTINGS)
MIB = 1 << 20
BUNDLE = re.compile('bundles/[a-zA-Z0-9_.-]+\\.bundle')
MUSIC = re.compile('bgm|music', re.I)
FORBIDDEN = re.compile(b'github\\.com|githubusercontent\\.com|/storage/emulated|/sdcard/|/root/|/data/user/|/data/local/tmp/|github_pat_|gh[pours]_[a-zA-Z0-9]{25}|-----BEGIN [^\\r\\n]{0,14}PRIVATE KEY-----|\\.keystore\\b', re.I)

class Halt(Exception):
    pass

def check(ok, code):
    if not ok:
        raise Halt(code)

def sha(b):
    return hashlib.sha256(b).hexdigest()

def digest(p):
    with p.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()

def pairs(ls):
    d = dict(ls)
    check(len(ls) == len(d), 'duplicate-key')
    return d

def load(b):
    return json.loads(b, object_pairs_hook=pairs)

def encode(d):
    return (json.dumps(d, ensure_ascii=False, allow_nan=False, indent=2) + '\n').encode()

def pack(*ints):
    return struct.pack('<%di' % len(ints), *ints)

def num(b, at):
    return struct.unpack_from('<i', b, at)[0]

def b64(b):
    return base64.b64encode(b).decode('ascii')

def textkey(s):
    if isinstance(s, int):
        return b'\x04' + pack(s)
    b = s.encode('ascii' if s.isascii() else 'utf-16-le')
    return bytes([int(not s.isascii())]) + pack(len(b)) + b

def readkey(blob, off):
    kind = blob[off]
    off += 1
    if kind in (2, 3, 4):
        return struct.unpack_from({2: '<H', 3: '<I', 4: '<i'}[kind], blob, off)[0]
    check(kind in (0, 1), 'key-kind')
    size = num(blob, off)
    off += 4
    check(0 <= size <= len(blob) - off, 'key-size')
    return blob[off:off + size].decode('utf-16-le' if kind else 'ascii')

class Routes:

    def __init__(self, raw):
        self.doc = d = load(raw)
        keys, idx, entries, self.extra = [base64.b64decode(d['m_' + n + 'DataString'], validate=True) for n in ('Key', 'Bucket', 'Entry', 'Extra')]
        self.routes = []
        self.keys = []
        self.ids = []
        for s in d['m_InternalIds']:
            m = re.fullmatch('(\\d+)#(.*)', s)
            self.ids.append(d['m_InternalIdPrefixes'][int(m[1])] + m[2] if m else s)
        self.rows = list(struct.iter_unpack('<7i', entries[4:]))
        check(0 < len(self.rows) == num(entries, 0) <= 60000 and 0 < num(idx, 0) == num(keys, 0) <= 200000, 'catalog-count')
        pos = 4
        for _ in range(num(idx, 0)):
            at, count = struct.unpack_from('<ii', idx, pos)
            pos += 8
            check(0 <= count <= len(self.rows) and 4 <= at < len(keys), 'bucket')
            ids = struct.unpack_from('<%di' % count, idx, pos)
            pos += 4 * count
            check(all((0 <= i < len(self.rows) for i in ids)), 'target-index')
            self.keys.append(readkey(keys, at))
            self.routes.append(ids)
        check(pos == len(idx), 'bucket-length')
        self.paths = [self.ids[row[0]] for row in self.rows]

    def closure(self, seeds):
        seen = set()
        stack = list(seeds)
        while stack:
            i = stack.pop()
            if i in seen:
                continue
            seen.add(i)
            k = self.rows[i][2]
            if k >= 0:
                stack.extend(self.routes[k])
        return seen

    def bundles(self, ids):
        result = set()
        for i in ids:
            if self.doc['m_resourceTypes'][self.rows[i][6]]['m_ClassName'].endswith('IAssetBundleResource'):
                name = 'bundles/' + self.paths[i].rsplit('/', 1)[-1]
                check(BUNDLE.fullmatch(name), 'bundle-name')
                result.add(name)
        return result

    def option(self, pos):
        b = self.extra
        check(b[pos] == 7, 'option-type')
        start = pos
        pos += 1
        for _ in range(2):
            pos += 1 + b[pos]
        size = num(b, pos)
        check(0 <= size <= len(b) - pos - 4, 'option-size')
        return b[start:pos + 4 + size]

    def strip(self):
        keep = []
        drop = []
        for i, path in enumerate(self.paths):
            if not path.startswith('Assets/'):
                continue
            check(path.startswith('Assets/AssetBundles/Sound/'), 'sound-root')
            group = path.split('/')[3]
            if group == 'Bgm':
                drop.append(i)
            else:
                check(group in ('Voice', 'BgVoice', 'Se', 'BgSe') and (not MUSIC.search(path)), 'sound-type')
                keep.append(i)
        retained = self.closure(keep)
        removed = self.bundles(self.closure(drop))
        good = self.bundles(retained)
        check(good and (not good & removed) and (self.bundles(range(len(self.rows))) == good | removed), 'sound-ownership')
        order = sorted(retained)
        ids = {n: i for i, n in enumerate(order)}
        buckets = {}
        for k, row in zip(self.keys, self.routes):
            hits = [n for n in row if n in retained]
            if hits:
                check(k not in buckets, 'duplicate-route')
                buckets[k] = hits
        for n in keep:
            p = self.paths[n]
            for s in (p, p.replace('/LowQuality/general/', '/').replace('/BackGrounds/LowQuality/', '/BackGrounds/')):
                for alias in (s, s.removeprefix('Assets/'), s.removeprefix('Assets/AssetBundles/')):
                    group = buckets.setdefault(alias, [])
                    if n not in group:
                        group.append(n)
        keys = sorted(buckets, key=lambda v: (isinstance(v, str), v))
        index = {k: i for i, k in enumerate(keys)}
        kb = bytearray(pack(len(keys)))
        bb = bytearray(kb)
        eb = bytearray(pack(len(order)))
        xb = bytearray()
        intern = {}
        for key in keys:
            route = buckets[key]
            bb.extend(pack(len(kb), len(route), *(ids[n] for n in route)))
            kb.extend(textkey(key))
        for n in order:
            _, provider, dep, h, extra, pk, typ = self.rows[n]
            name = self.paths[n]
            if not name.startswith('Assets/'):
                name = '{UnityEngine.Application.persistentDataPath}/TskOffline/bundles/' + name.rsplit('/', 1)[-1]
            k = intern.setdefault(name, len(intern))
            loc = -1
            if extra >= 0:
                loc = len(xb)
                xb.extend(self.option(extra))
            eb.extend(pack(k, provider, index[self.keys[dep]] if dep >= 0 else -1, h, loc, index[self.keys[pk]], typ))
        d = dict(self.doc, m_InternalIdPrefixes=[], m_InternalIds=list(intern), m_KeyDataString=b64(kb), m_BucketDataString=b64(bb), m_EntryDataString=b64(eb), m_ExtraDataString=b64(xb))
        out = json.dumps(d, separators=(',', ':')).encode()
        test = Routes(out)
        check(test.bundles(range(len(test.rows))) == good and (not any((MUSIC.search(str(t)) for t in test.keys + test.ids))), 'residual-music')
        for n, i in ids.items():
            a, b = (self.rows[n], test.rows[i])
            check(self.keys[a[5]] == test.keys[b[5]] and a[1] == b[1] and (a[6] == b[6]), 'catalog-entry')
            if a[2] >= 0:
                check(tuple((ids[o] for o in self.routes[a[2]])) == test.routes[b[2]], 'dependency-order')
        return (out, dict(entries=len(order), keys=len(keys), bytes=len(out)), removed, good)

class Archive:

    def __init__(self, tmp, unit, get, source):
        check(shutil.disk_usage(tmp).free > 1536 * MIB, 'low-runner-space')
        self.get = get
        self.file = tmp / 'selected'
        self.unit = unit
        self.source = source
        size = unit['archive_bytes']
        end = size - 22
        self.fetch(end, size)
        with self.file.open('rb') as f:
            f.seek(end)
            magic, vol, disk, n, total, extent, start, comment = struct.unpack('<4s4H2IH', f.read(22))
        check(magic == b'PK\x05\x06' and vol == disk == comment == 0 and (4 < n == total < 4096) and (start + extent == end) and (0 < extent < MIB), 'zip-directory')
        self.fetch(start, end)
        with zipfile.ZipFile(self.file) as z:
            files = z.infolist()
            check(len(files) == n and sum((i.file_size for i in files)) == unit['unpacked_bytes'] <= 400 * MIB, 'zip-count')
            self.order = [i.filename for i in files]
            byname = {i.filename: i for i in files}
            check(len(byname) == n and set(INFO) <= set(byname), 'zip-required')
            self.ranges = {}
            ordered = sorted(files, key=lambda i: i.header_offset)
            check(ordered[0].header_offset == 0, 'zip-prefix')
            for info, limit in zip(ordered, [i.header_offset for i in ordered[1:]] + [start]):
                name = info.filename
                bounds = (info.header_offset, limit)
                check((name in INFO or BUNDLE.fullmatch(name)) and info.flag_bits & 1 == 0 and (info.compress_type in (0, 8)) and (not info.is_dir()), 'zip-name')
                check(30 + len(name) <= limit - bounds[0] - info.compress_size < 131200, 'zip-offset')
                self.ranges[name] = bounds
            check(byname[META].file_size == unit['manifest_bytes'] and all((byname[n].file_size <= 4 * MIB for n in INFO)), 'metadata-size')
            sizes = {n: i.file_size for n, i in byname.items()}
        self.members(INFO)
        with zipfile.ZipFile(self.file) as z:
            raw = {n: z.read(n) for n in INFO}
        check(sha(raw[META]) == unit['manifest_sha256'], 'manifest-hash')
        m = load(raw[META])
        check(m['schema'] == 2 and m['unit_id'] == unit['id'] and (m['character_id'] == unit['character_id']) and (len(m['stories']) == unit['episode_count']), 'story-count')
        rows = m['files']
        files = {r['path']: r for r in rows}
        check(len(files) == len(rows) == n - 1 and set(files) == set(sizes) - {META} and all((sizes[k] == r['bytes'] for k, r in files.items())), 'manifest-files')
        check(all((not FORBIDDEN.search(b) and source.encode() not in b and (source.split('/')[-1].encode() not in b) for b in raw.values())), 'private-metadata')
        check(all((sha(raw[k]) == files[k]['sha256'] for k in (AUDIO, MAIN, SETTINGS))), 'catalog-hash')
        main = Routes(raw[MAIN])
        general = main.bundles(range(len(main.rows)))
        check(not any((MUSIC.search(path) for path in main.ids if path.startswith('Assets/AssetBundles/Sound/'))), 'main-audio')
        sound, info, omit, keep = Routes(raw[AUDIO]).strip()
        check(not general & omit and general | omit | keep == set(files) - {AUDIO, MAIN, SETTINGS}, 'bundle-inventory')
        self.selected = general | keep
        self.omit = omit
        self.names = [k for k in self.order if k not in omit]
        m['files'] = [r for r in rows if r['path'] not in omit]
        files[AUDIO].update(bytes=len(sound), sha256=sha(sound))
        m['catalogs']['sound'] = info
        m['bundle_count'] -= len(omit)
        m['expected_bytes'] = sum((i['bytes'] for i in m['files']))
        check(m['bundle_count'] == len(self.selected), 'bundle-count')
        self.manifest = encode(m)
        self.patch = {META: self.manifest, AUDIO: sound}
        self.files = files
        check(not FORBIDDEN.search(self.manifest + sound) and source.encode() not in self.manifest + sound, 'public-metadata')
        self.msha = sha(self.manifest)
        self.total = m['expected_bytes'] + len(self.manifest)

    def fetch(self, a, b):
        check(0 <= a < b <= self.unit['archive_bytes'], 'range')
        with self.file.open('r+b' if self.file.exists() else 'w+b') as f:
            f.seek(a)
            self.get(a, b, f)
            check(f.tell() == b, 'short-read')

    def members(self, names):
        spans = []
        for a, b in sorted((self.ranges[n] for n in names)):
            if spans and spans[-1][1] == a:
                spans[-1] = (spans[-1][0], b)
            else:
                spans.append((a, b))
        for a, b in spans:
            self.fetch(a, b)

    def build(self, p):
        self.members(self.selected)
        with zipfile.ZipFile(self.file) as src, zipfile.ZipFile(p, 'x', compression=zipfile.ZIP_STORED, allowZip64=False) as dest:
            for name in self.names:
                item = zipfile.ZipInfo(name, (2027, 1, 1, 0, 0, 0))
                item.external_attr = 33188 << 16
                if name in self.patch:
                    dest.writestr(item, self.patch[name])
                    continue
                with src.open(name) as r, dest.open(item, 'w') as w:
                    shutil.copyfileobj(r, w, MIB)
        self.verify(p)

    def verify(self, p):
        with zipfile.ZipFile(p) as z:
            check(z.namelist() == self.names and (not z.comment) and (z.read(META) == self.manifest) and (z.read(AUDIO) == self.patch[AUDIO]), 'readback-content')
            check(all((i.compress_type == 0 and (not i.extra) and (not i.comment) for i in z.infolist())), 'unexpected-extra')
            check(sum((i.file_size for i in z.infolist())) == self.total, 'expanded-size')
            for name in self.names:
                if name == META:
                    continue
                with z.open(name) as f:
                    check(hashlib.file_digest(f, 'sha256').hexdigest() == self.files[name]['sha256'], 'file-digest')

    def filename(self, h):
        return 'unit-%d-%s-%s.zip' % (self.unit['id'], self.msha[:16], h[:16])

    def row(self, a, h):
        check(a['name'] == self.filename(h) and a['state'] == 'uploaded' and (a['id'] > 0) and (a.get('digest') in (None, '', 'sha256:' + h)), 'attachment-proof')
        u = {k: self.unit[k] for k in ('id', 'name', 'character_id', 'outfit', 'rarity', 'episode_count')}
        u.update(manifest_path=ROOT + 'manifests/%d/%s.json' % (u['id'], self.msha), manifest_sha256=self.msha, manifest_bytes=len(self.manifest), archive_bytes=a['size'], archive_sha256=h, archive_asset_id=a['id'], unpacked_bytes=self.total)
        return u
