"""Check that a built AtelierNative mounts a mod named with --mods, using retoc's public test assets.

    python scripts/check_mod_mount.py <tools> <retoc-rivals checkout> <retoc checkout>
"""
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import io_lib  # noqa: E402

ASSET = 'Marvel/Content/Billiards/Blueprints/BP_Table_Lamp'
EXE = '.exe' if sys.platform == 'win32' else ''


def write_global(script_objects, target):
    """The fixture's one-chunk global container, holding a complete script object table."""
    toc = io_lib.parse_toc(ROOT / 'tests/fixtures/mcp/global.utoc')
    table, blocks, payload = bytearray(toc.buf), b'', b''
    for start in range(0, len(script_objects), toc.cblk_size):
        chunk = script_objects[start:start + toc.cblk_size]
        blocks += len(payload).to_bytes(5, 'little') + len(chunk).to_bytes(3, 'little') * 2 + b'\0'
        payload += chunk + b'\0' * (-len(chunk) % 16)
    table[toc.off_offlen:toc.off_offlen + 10] = bytes(5) + len(script_objects).to_bytes(5, 'big')
    table[toc.off_blocks:toc.off_blocks + 12 * toc.cblk_count] = blocks
    struct.pack_into('<I', table, 28, len(blocks) // 12)
    target.with_suffix('.utoc').write_bytes(table)
    target.with_suffix('.ucas').write_bytes(payload)


def main():
    tools, rivals, upstream = map(Path, sys.argv[1:4])
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        paks, source = root / 'Paks', root / 'Lamp'
        paks.mkdir()
        write_global((rivals / 'tests/UE5.3/ScriptObjects.bin').read_bytes(), paks / 'global')
        folder = source / Path(ASSET).parent
        folder.mkdir(parents=True)
        for ext in ('.uasset', '.uexp'):
            shutil.copy(upstream / 'retoc/tests/UE5.4' / (Path(ASSET).name + ext), folder)
        subprocess.run([tools / f'retoc/retoc-rivals-cli{EXE}', 'pack', source, '-o', root / 'mods'], check=True)
        mod = next((root / 'mods').glob('*.utoc'))

        def read(*extra):
            result = subprocess.run([tools / f'AtelierNative/AtelierNative{EXE}', 'mesh', '--paks', paks, '--aes',
                                     '0x' + '00' * 32, '--asset', ASSET, '--out', root / 'out', *extra],
                                    capture_output=True, text=True)
            text = (result.stdout + result.stderr).strip()
            print(extra[:1], '->', text)
            return text

        # The sample is a Blueprint, so a mesh export always fails. How it fails shows what was found.
        without, mounted = read(), read('--mods', mod)
        missing = read('--mods', root / 'mods/Gone.utoc')
        if without == mounted or 'could not be mounted' in mounted or ASSET.lower() in mounted.lower():
            raise SystemExit('The mod was not mounted over the game.')
        if 'ERROR' not in missing or missing == without:
            raise SystemExit('A missing mod was ignored.')
    print('The compiled reader finds an asset that exists only in the mod.')


if __name__ == '__main__':
    main()
