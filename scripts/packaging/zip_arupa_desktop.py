"""Archive a staged desktop SDK with portable UTF-8 member names."""

import argparse
import os
from pathlib import Path
import stat
import tempfile
import time
import zipfile


def write_sdk_zip(source, destination, *, store_symlinks):
    source = source.resolve(strict=True)
    if not source.is_dir() or destination.resolve().is_relative_to(source):
        raise ValueError("Expected an SDK directory and an archive outside that directory")

    def add(archive, path, parents):
        name = path.relative_to(source.parent).as_posix()
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) and not store_symlinks:
            # Linux deliveries follow links and omit links without a target.
            try:
                info = path.stat()
            except FileNotFoundError:
                return
        if stat.S_ISLNK(info.st_mode):
            # ZipFile.write follows links. macKernel must remain a Unix link
            # whose payload is the link target, without a second kernel tree.
            date = time.localtime(info.st_mtime)[:6]
            if date[0] < 1980:
                date = (1980, 1, 1, 0, 0, 0)
            elif date[0] > 2107:
                date = (2107, 12, 31, 23, 59, 58)
            link = zipfile.ZipInfo(name, date)
            link.create_system = 3
            link.external_attr = info.st_mode << 16
            archive.writestr(link, os.fsencode(os.readlink(path)))
        elif stat.S_ISDIR(info.st_mode):
            key = (info.st_dev, info.st_ino)
            if key in parents:
                raise ValueError(f"Directory link cycle in SDK: {path}")
            archive.write(path, name)
            for child in sorted(path.iterdir()):
                add(archive, child, parents | {key})
        elif stat.S_ISREG(info.st_mode):
            archive.write(path, name)
        else:
            raise ValueError(f"Unsupported SDK entry: {path}")

    # Write alongside the destination so a failed or interrupted archive
    # cannot replace an existing delivery with a partial ZIP.
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        temporary = Path(staging) / "sdk.zip"
        with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_DEFLATED,
                             strict_timestamps=False) as archive:
            add(archive, source, set())
        os.replace(temporary, destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--store-symlinks", action="store_true")
    args = parser.parse_args()
    write_sdk_zip(args.source, args.destination, store_symlinks=args.store_symlinks)
