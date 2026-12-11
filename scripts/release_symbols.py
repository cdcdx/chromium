"""Keep Release diagnostics in a matching artifact, outside installs."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import zipfile


def digest(path):
    with Path(path).open('rb') as stream:
        value = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
        return value.hexdigest()


def directory(output):
    return output.with_name(output.name + '-symbols')


def separate(payload, destination, *, entrypoint='NomadBrowser.exe'):
    binaries = {entrypoint: digest(payload / entrypoint)}
    destination.mkdir(parents=True)
    files = {}
    for source in sorted(payload.rglob('*')):
        if source.suffix.lower() != '.pdb' or not source.is_file():
            continue
        if source.is_symlink():
            raise RuntimeError('Release symbols must be regular files: ' + str(source))
        name = source.relative_to(payload).as_posix()
        files[name] = {'sha256': digest(source), 'bytes': source.stat().st_size}
        for extension in ('.dll', '.exe'):
            binary = source.with_suffix(extension)
            if binary.is_file():
                binaries[binary.relative_to(payload).as_posix()] = digest(binary)
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(source, target)
    metadata = {'schemaVersion': 1, 'files': files, 'binaries': binaries}
    (destination / 'symbol-manifest.json').write_text(json.dumps(metadata, indent=2) + '\n', encoding='utf-8')
    return metadata


def bind_native(payload, destination, prefix=''):
    """Bind verified POSIX symbols to the final (possibly signed) image."""
    native = json.loads((destination / 'native-symbols.json').read_text(encoding='utf-8'))
    binary = '/'.join(part for part in (prefix, native['binary']) if part)
    files = {p.relative_to(destination).as_posix(): {'sha256': digest(p), 'bytes': p.stat().st_size}
             for p in destination.iterdir() if p.is_file()}
    expected = {native['symbolFile'], 'native-symbols.json'}
    if set(files) != expected or files[native['symbolFile']]['sha256'] != native['originalSha256']:
        raise RuntimeError('Native symbols changed after separation')
    metadata = {'schemaVersion': 1, 'kind': 'native', 'files': files,
                'binaries': {binary: digest(payload / binary)}}
    (destination / 'symbol-manifest.json').write_text(json.dumps(metadata, indent=2) + '\n', encoding='utf-8')
    return metadata


def archive(source, target, identity, payload_files, payload_manifest_hash):
    metadata = json.loads((source / 'symbol-manifest.json').read_text(encoding='utf-8'))
    for name, expected in metadata['binaries'].items():
        if payload_files.get(name) != expected:
            raise RuntimeError('Release symbols belong to another browser build: ' + name)
    actual = {p.relative_to(source).as_posix(): {'sha256': digest(p), 'bytes': p.stat().st_size}
              for p in source.rglob('*') if p.is_file() and p.name != 'symbol-manifest.json'}
    if actual != metadata['files'] or (metadata.get('kind') != 'native' and any(not n.lower().endswith('.pdb') for n in actual)):
        raise RuntimeError('Release symbols changed after build')
    if not actual:
        return
    metadata.update(identity=identity, payloadManifestSha256=payload_manifest_hash)
    created = False
    try:
        with zipfile.ZipFile(target, 'x', compression=zipfile.ZIP_DEFLATED) as output:
            created = True
            output.writestr('symbol-manifest.json', json.dumps(metadata, indent=2) + '\n')
            for name in sorted(actual):
                output.write(source / name, name)
    except BaseException:
        if created:
            target.unlink(missing_ok=True)
        raise
