"""The class of a cooked package's main export, read from its header alone.

Library names assets by prefix (T_, MI_, SK_). Mods often ignore that, so an unpacked mod is asked
what each package really holds. Decoding every package to JSON answers the same question far more
slowly. Covers the unversioned and 5.3 layouts retoc writes; anything else returns None."""
import os
import struct

KINDS = {'Texture2D': 'texture', 'MaterialInstanceConstant': 'material', 'SkeletalMesh': 'mesh', 'StaticMesh': 'mesh',
         'NiagaraSystem': 'vfx', 'MaterialParameterCollection': 'vfx', 'CurveLinearColor': 'curve',
         'CurveFloat': 'curve', 'CurveVector': 'curve'}
_TAG = 0x9E2A83C1
_EXPORT = 96
_IMPORT = 32


def main_class(uasset):
    """The main export's class name, or None when the header is not one this reads."""
    try:
        with open(uasset, 'rb') as stream:
            data = stream.read()
        return _main_class(data, os.path.splitext(os.path.basename(uasset))[0])
    except (OSError, struct.error, IndexError, UnicodeError, ValueError):
        return None


def _main_class(data, stem):
    at = 0

    def integer(fmt='<i'):
        nonlocal at
        value, = struct.unpack_from(fmt, data, at)
        at += struct.calcsize(fmt)
        return value

    def text():
        nonlocal at
        size = integer()
        raw = data[at:at + (size if size >= 0 else -size * 2)]
        if not -4096 < size < 4096:
            raise ValueError('name length')
        at += len(raw)
        return raw[:-1].decode('latin1') if size >= 0 else raw[:-2].decode('utf-16-le')

    if integer('<I') != _TAG:
        return None
    integer(); integer(); integer(); ue5 = integer(); integer()
    if ue5 not in (0, 1009):
        return None
    versions = integer()                                # custom versions, 20 bytes each
    at += 20 * versions
    integer(); text(); flags = integer('<I')
    if not flags & 0x80000000:                          # editor-only data changes the layout
        return None
    names_count, names_at = integer(), integer()
    integer(); integer()                                # soft object paths
    integer(); integer()                                # gatherable text
    exports, exports_at, imports, imports_at = integer(), integer(), integer(), integer()
    at, names = names_at, []
    for _ in range(names_count):
        names.append(text())
        at += 4
    best = None
    for n in range(exports):
        base = exports_at + n * _EXPORT
        cls, _super, _template, outer, name, number = struct.unpack_from('<6i', data, base)
        if outer or not -imports <= cls < 0:
            continue
        found = names[struct.unpack_from('<i', data, imports_at + (-cls - 1) * _IMPORT + 20)[0]]
        label = names[name] + (f'_{number - 1}' if number else '')
        if label.casefold() == stem.casefold():
            return found
        best = best or found
    return best
