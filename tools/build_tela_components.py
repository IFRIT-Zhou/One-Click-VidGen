"""Build pinned, offline Tela components from a verified local install. No network."""
import argparse
from pathlib import Path
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.app import local_tela as tela, tela_delta as delta, tela_migration as migrate
from tools.create_portable_archive import h3_notices

INT8 = 'vae/minimax_h3_video_vae_int8_convrot.safetensors'
COMMON = {INT8, 'vae/minimax_h3_video_vae_fp16.safetensors', 'vae/minimax_h3_audio_vae_fp32.safetensors'}


def components(root, edition, temp, patch=None):
    for name, entry in migrate.catalog().items():
        source = root / name
        if name.startswith(migrate.WEIGHTS):
            relative = name[len(migrate.WEIGHTS):]
            if edition == 'aiwood':
                if relative == tela.CHECKPOINT:
                    if patch is None:
                        patch = temp / delta.PATCH
                        old = root / 'models/comfyui' / delta.OLD
                        migrate.check(old, (delta.OLD_SIZE, delta.OLD_HASH))
                        migrate.check(source, entry)
                        delta.build_delta(old, source, patch)
                    migrate.check(patch, migrate.SOURCES['delta'])
                    yield delta.PATCH, patch
                if relative != INT8:
                    continue
            if edition == 'fast' and relative in COMMON - {INT8}:
                continue
            if edition == 'runtime':
                continue
        migrate.check(source, entry)
        yield name, source


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('archive', type=Path)
    p.add_argument('--edition', choices=['aiwood', 'fast', 'full', 'runtime'], required=True)
    p.add_argument('--source', type=Path, default=ROOT)
    p.add_argument('--patch', type=Path, help='Reuse an existing, hash-verified aiwood delta')
    args = p.parse_args()
    args.archive.parent.mkdir(parents=True, exist_ok=True)
    if args.archive.exists():
        p.error('不会覆盖已有文件')
    with tempfile.TemporaryDirectory(dir=args.archive.parent) as tmp:
        staged = Path(tmp) / 'pack.zip'
        with zipfile.ZipFile(staged, 'x', allowZip64=True) as z:
            if args.edition != 'runtime':
                for file in h3_notices(ROOT):
                    z.write(file, 'optional_packages/tela/' + file.name)
            for name, src in components(args.source, args.edition, Path(tmp), args.patch):
                print(name, flush=True)
                z.write(src, 'optional_packages/tela/' + name,
                        compress_type=zipfile.ZIP_DEFLATED if name.startswith(migrate.ENGINE) else zipfile.ZIP_STORED,
                        compresslevel=1)
        with zipfile.ZipFile(staged) as z:
            if bad := z.testzip():
                raise ValueError('ZIP 校验失败：' + bad)
        print(args.archive, staged.stat().st_size, delta.digest(staged), flush=True)
        migrate.install_new(staged, args.archive)


if __name__ == '__main__':
    main()
