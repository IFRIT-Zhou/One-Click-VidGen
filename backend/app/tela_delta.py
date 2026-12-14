"""Bounded-memory, exact-byte delta for the OCV aiwood -> Tela checkpoint.
Only a trusted, pinned delta may be applied. Never mutate the old checkpoint.
"""
import hashlib
import json
import struct

BLOCK = 4 * 1024 * 1024
OLD = 'diffusion_models/minimaxH3/minimax_h3_ref2va_int8_convrot.safetensors'
OLD_SIZE = 34038894550
OLD_HASH = '9eef934046a0671bc8a5daf87100705e1478419c574cfde70c50fbe6885f76a9'
PATCH = 'ref2va-pruned-v1.delta'
MAGIC = b'OCVH3D01'


def digest(path, tick=lambda n: None):
    h = hashlib.sha256()
    with path.open('rb') as f:
        while chunk := f.read(BLOCK):
            h.update(chunk)
            tick(len(chunk))
    return h.hexdigest()


def exact(f, n):
    data = f.read(n)
    if len(data) != n:
        raise ValueError('组件文件不完整')
    return data


def header(f):
    size, = struct.unpack('<Q', exact(f, 8))
    if not 0 < size <= 16 * 1024**2:
        raise ValueError('模型文件头异常')
    data = json.loads(exact(f, size))
    data.pop('__metadata__', None)
    return size + 8, {key: value['data_offsets'] for key, value in data.items()}


def build_delta(old, new, target):
    """Maintainer only. Inputs have already passed the pinned full-file hashes."""
    with old.open('rb') as src, new.open('rb') as dst, target.open('xb') as patch:
        base, known = header(src)
        start, wanted = header(dst)
        patch.write(MAGIC)
        def record(offset, at, size):
            patch.write(struct.pack('<qQ', offset, size))
            if offset == -1:
                dst.seek(at)
                while size:
                    chunk = exact(dst, min(size, BLOCK))
                    patch.write(chunk)
                    size -= len(chunk)
        record(-1, 0, start)
        end = 0
        for key, (a, b) in sorted(wanted.items(), key=lambda item: item[1][0]):
            if a != end or b < a:
                raise ValueError('模型偏移不连续')
            end = b
            if a == b:
                continue
            i, j = known.get(key, (0, 0))
            source = -1
            if j - i == b - a:
                src.seek(base + i)
                dst.seek(start + a)
                if all(exact(src, min(BLOCK, b-k)) == exact(dst, min(BLOCK, b-k))
                       for k in range(a, b, BLOCK)):
                    source = base + i
            record(source, start + a, b - a)
        if start + end != new.stat().st_size:
            raise ValueError('模型尾部异常')


def reconstruct(old, delta, dest, size, expected, tick=lambda n: None):
    """Write only a new staging file. The caller publishes it after success."""
    h = hashlib.sha256()
    with old.open('rb') as src, delta.open('rb') as patch, dest.open('xb') as out:
        if exact(patch, len(MAGIC)) != MAGIC:
            raise ValueError('差分版本不符')
        remaining = size
        while remaining:
            offset, count = struct.unpack('<qQ', exact(patch, 16))
            if not 0 < count <= remaining or offset < -1:
                raise ValueError('差分范围错误')
            if offset >= 0:
                src.seek(offset)
            remaining -= count
            while count:
                chunk = exact(src if offset >= 0 else patch, min(BLOCK, count))
                out.write(chunk)
                h.update(chunk)
                tick(len(chunk))
                count -= len(chunk)
        if patch.read(1) or h.hexdigest() != expected:
            raise ValueError('重建结果校验失败，请确认原模型和差分文件完整')
