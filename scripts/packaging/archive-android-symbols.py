#!/usr/bin/env python3
"""Archive matching native symbols before the next incremental link replaces them."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def elf_info(reader: Path, path: Path) -> tuple[str, bool, bool]:
    notes = subprocess.check_output([str(reader), "-n", str(path)], text=True)
    match = re.search(r"Build ID: ([0-9a-f]+)", notes)
    if not match:
        raise RuntimeError(f"ELF has no Build ID: {path}")
    sections = subprocess.check_output([str(reader), "-S", str(path)], text=True)
    return match.group(1), ".symtab" in sections, ".debug_info" in sections


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("stage", type=Path)
    parser.add_argument("abi", choices=("arm64-v8a", "x86_64"))
    args = parser.parse_args()
    reader = args.root / "src/third_party/llvm-build/Release+Asserts/bin/llvm-readelf"
    native = args.out / "libarupakernel.so"
    symbols = args.out / "lib.unstripped/libarupakernel.so"
    native_id, _, _ = elf_info(reader, native)
    build_id, has_symbols, has_dwarf = elf_info(reader, symbols)
    if native_id != build_id or not has_symbols:
        raise RuntimeError("Matching unstripped symbols required")
    folder = args.stage / "symbols" / args.abi / build_id
    folder.mkdir(parents=True, exist_ok=True)
    debug = folder / "libarupakernel.so.debug"
    shutil.copy2(symbols, debug)
    linkmap = symbols.with_name("libarupakernel.so.map.gz")
    if linkmap.exists():
        shutil.copy2(linkmap, folder / linkmap.name)
    (folder / "manifest.json").write_text(json.dumps({
        "abi": args.abi,
        "build_id": build_id,
        "symbol_table": has_symbols,
        "dwarf_lines": has_dwarf,
        "native_sha256": digest(native),
        "symbols_sha256": digest(debug),
    }, indent=2), encoding="utf-8")
    print(f"Matching native symbols archived: {args.abi} {build_id}")


if __name__ == "__main__":
    main()
