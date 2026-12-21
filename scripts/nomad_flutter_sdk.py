"""Select and verify desktop Arupa SDKs for the Flutter build entry points."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import stat
import tempfile
import zipfile

import source_provenance as provenance


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def select_sdk_lock(project, target, arch, version):
    document = read_json(project / "tools/sdk-lock.json")
    key = f"{target}-{arch}"
    if "targets" in document:
        reader = runpy.run_path(str(project / "tools/sdk_target.py"))
        record = reader["sdk_target_from_lock"](document, target, arch)
    else:
        # Older product checkouts kept the Mac lock at the top level and
        # placed the Windows ZIP identity in the packaging toolchain lock.
        old_keys = {"win-x64": "windowsX64", "linux-x64": "linuxX64"}
        record = document if key == "mac-arm64" else document.get(old_keys.get(key))
        if not record:
            raise ValueError(f"SDK 锁缺少目标 {key}")
        archive = (read_json(project / "tools/windows-package/tooling-lock.json")["sdkArchive"]
                   if key == "win-x64" else {"sha256": record["archiveSha256"]})
        name = f"arupa-{key}-{record['deliveryId'].replace('+', '-static-')}.zip"
        if archive.get("name", name) != name:
            raise ValueError(f"SDK 锁 {key} 的归档名与交付号不同，要求 {name}")
        record = {**record, "archive": {**archive, "name": name}}
    if not record["deliveryId"].startswith(version + "+"):
        raise ValueError(f"Chromium {version} 与锁定内核 {record['deliveryId']} 版本不同")
    return record


def latest_sdk(dist, target, arch, version):
    prefix = f"arupa-{target}-{arch}-{version}-static-"
    pattern = re.compile(re.escape(prefix) + r"([1-9][0-9]*)(?:\.zip)?")
    numbers = [int(match[1]) for item in dist.glob(prefix + "*")
               if (match := pattern.fullmatch(item.name))]
    if not numbers:
        raise ValueError(f"{dist} 下没有 {prefix}<序号>，请先构建 Arupa 并生成 ZIP")
    number = max(numbers)
    sdk = dist.resolve() / f"{prefix}{number}"
    if not sdk.is_dir() or not Path(str(sdk) + ".zip").is_file():
        raise ValueError(f"最新 SDK {sdk.name} 缺少同名解压目录或 ZIP，未更新锁文件")
    return sdk, f"{version}+{number}"


def _manifest_name(name, flags, sums):
    if flags & 0x800 or name.isascii():
        return name
    # Older macOS Info-ZIP archives store UTF-8 bytes without the UTF-8 bit.
    # zipfile decoded those bytes as CP437. Only use an exact manifest match.
    try:
        utf8_name = name.encode("cp437").decode("utf-8")
    except UnicodeError:
        return name
    if utf8_name not in sums:
        return name
    if name in sums and name != utf8_name:
        raise ValueError(f"SDK ZIP 文件名编码有歧义: {name}")
    return utf8_name


def _verify_members(archive, sdk, manifest):
    # A new ZIP has no trusted digest yet. A matching copy of SHA256SUMS
    # alone does not show that the files in the archive match those on disk.
    prefix = sdk.name + "/"
    sums = {}
    for line in manifest.decode("utf-8").splitlines():
        if line and not line.startswith("#"):
            digest, _, name = line.partition("  ")
            sums[name] = digest.lower()
    seen = set()
    for entry in archive.infolist():
        if entry.is_dir():
            continue
        name = _manifest_name(entry.filename.removeprefix(prefix), entry.flag_bits, sums)
        if (not entry.filename.startswith(prefix) or name in seen or ".." in Path(name).parts
                or Path(name).anchor or "\\" in name):
            raise ValueError(f"SDK ZIP 路径异常或重复: {entry.filename}")
        seen.add(name)
        if name in ("MANIFEST.md", "SHA256SUMS.txt"):
            continue
        if stat.S_ISLNK(entry.external_attr >> 16):
            # macOS archives preserve the macKernel alias as a symlink.
            link = sdk / name
            if (not link.is_symlink() or not link.resolve().is_relative_to(sdk)
                    or archive.read(entry) != os.fsencode(os.readlink(link))):
                raise ValueError(f"SDK ZIP 软链接不匹配: {name}")
            continue
        if name not in sums:
            raise ValueError(f"SDK ZIP 包含未登记的文件: {name}")
        digest = hashlib.sha256()
        with archive.open(entry) as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != sums[name]:
            raise ValueError(f"SDK ZIP 文件与清单不符: {name}")
    if missing := sums.keys() - seen:
        raise ValueError(f"SDK ZIP 缺少文件: {sorted(missing)[:5]}")


def _verify(sdk, target, arch, version, delivery, pin=None):
    info = pin["archive"] if pin is not None else None
    bundle = Path(str(sdk) + ".zip")
    key = f"{target}-{arch}"
    if info is not None and bundle.name != info["name"]:
        raise ValueError(f"{key} SDK ZIP 文件名与锁定版本不同：应为 {info['name']}，实际 {bundle.name}")
    initial = bundle.stat()
    size = initial.st_size
    if info is not None and "size" in info and size != info["size"]:
        raise ValueError(f"{key} SDK ZIP 大小与锁定版本不同：{bundle.name}，"
                         f"期望 {info['size']} 字节，实际 {size} 字节")
    actual = provenance.file_sha256(bundle)
    if info is not None and actual != info["sha256"]:
        raise ValueError(f"{key} SDK ZIP SHA-256 与锁定版本不同：{bundle.name}，"
                         f"期望 {info['sha256']}，实际 {actual}")
    with zipfile.ZipFile(bundle) as archive:
        manifest = archive.read(sdk.name + "/SHA256SUMS.txt")
        if manifest != (sdk / "SHA256SUMS.txt").read_bytes():
            raise ValueError("SDK 解压清单与 ZIP 不一致")
        if pin is None:
            _verify_members(archive, sdk, manifest)
    record = provenance.kernel_delivery_provenance(sdk)
    marker = (sdk / "kernel/.arupa-delivery-id").read_text(encoding="utf-8").strip()
    identity = read_json(sdk / "source-provenance.json")["identity"]
    expected = {"project": "arupa_desktop", "version": version, "os": target,
                "arch": arch, "link": "static"}
    abi = record["source"]["abi"]
    if marker != delivery or identity != expected or (pin is not None and abi != pin["abi"]):
        raise ValueError(f"SDK 平台、交付号或 ABI 不匹配，要求 {target} {delivery} ABI {pin['abi'] if pin else abi}")
    final = bundle.stat()
    if not os.path.samestat(initial, final) or initial.st_mtime_ns != final.st_mtime_ns or size != final.st_size:
        raise ValueError(f"校验期间 ZIP 已更改，请重新运行: {bundle.name}")
    return {"deliveryId": delivery, "abi": abi, "defaultSdkPath": f".tooling/sdks/{sdk.name}",
            "archive": {"name": bundle.name, "size": size, "sha256": actual}}, record["kernelArtifacts"]


def check_delivery(sdk, lock, target, arch, version):
    _verify(sdk, target, arch, version, lock["deliveryId"], pin=lock)
    print(f"[INFO] {target} Arupa {lock['deliveryId']} ABI {lock['abi']} 校验通过", flush=True)


def replace_lock(path, before, after):
    # A sibling inherits the workspace ACL on Windows. Staging inside a
    # private temp directory can make the next non-elevated build fail.
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(after)
        if os.name != "nt":
            temporary.chmod(stat.S_IMODE(path.stat().st_mode))
        if path.read_bytes() != before:
            raise ValueError(f"同步期间锁文件已修改，保留现场: {path}")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _publish(snapshots):
    written = []
    try:
        for path, (before, document) in snapshots.items():
            if json.loads(before) == document:
                if path.read_bytes() != before:
                    raise ValueError(f"同步期间锁文件已修改，保留现场: {path}")
                continue
            text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
            if b"\r\n" in before:
                text = text.replace("\n", "\r\n")
            after = text.encode("utf-8-sig" if before.startswith(b"\xef\xbb\xbf") else "utf-8")
            replace_lock(path, before, after)
            written.append((path, after, before))
    except BaseException:
        # Older Windows builds keep the ZIP and the binaries in two locks.
        for change in reversed(written):
            replace_lock(*change)
        raise
    return [path.name for path, _, _ in written]


def sync_sdk(project, sdk, target, arch, version, delivery):
    snapshots = {}

    def load(name):
        path = project / "tools" / name
        before = path.read_bytes()
        document = json.loads(before)
        if not isinstance(document, dict) or path.is_symlink():
            raise ValueError(f"无效的 SDK 锁文件: {path}")
        snapshots[path] = (before, document)
        return document

    document = load("sdk-lock.json")
    key = f"{target}-{arch}"
    legacy = "targets" not in document
    if legacy:
        old_key = {"win-x64": "windowsX64", "linux-x64": "linuxX64"}.get(key)
        record = document if key == "mac-arm64" else document.get(old_key)
        if key == "win-x64":
            tools = load("windows-package/tooling-lock.json")
    else:
        if not isinstance(document["targets"], dict):
            raise ValueError("sdk-lock.json 缺少有效的 targets 平台表")
        record = document["targets"].setdefault(key, {})
    if not isinstance(record, dict):
        raise ValueError(f"SDK 锁中没有可更新的 {key} 记录")

    fields, artifacts = _verify(sdk, target, arch, version, delivery)
    if target == "win":
        sandbox = (sdk / "kernel/.arupa-sandbox-build-id").read_text(encoding="utf-8").strip()
        if not re.fullmatch("[a-f0-9]{64}", sandbox):
            raise ValueError("Windows SDK 沙箱构建 ID 无效")
        report = sdk / "transfer-abi.json"
        if report.is_file():
            data = read_json(report)
            if data.get("childBootstrap", {}).get("sandboxBuildId") != sandbox:
                raise ValueError("Windows SDK 沙箱构建 ID 与交付报告不符")
            if data.get("sha256") != artifacts["arupa_kernel.dll"]:
                raise ValueError("Windows SDK 内核哈希与交付报告不符")
        fields.update(sandboxBuildId=sandbox, kernelSha256=artifacts["arupa_kernel.dll"],
                      rendererSha256=artifacts["arupa_render.exe"], hostSha256=artifacts["arupa_kernel_host.exe"])
    else:
        library = "libarupa_kernel.dylib" if target == "mac" else "libarupa_kernel.so"
        if not {library, "arupa_render"}.issubset(artifacts):
            raise ValueError(f"{key} SDK 缺少内核或渲染进程的构建记录")

    previous = record.get("deliveryId", "未配置")
    if legacy:
        archive = fields.pop("archive")
        if key == "win-x64":
            tools["sdkArchive"] = {**tools.get("sdkArchive", {}), **archive}
            if "defaultSdkPath" not in record:
                fields.pop("defaultSdkPath")
        else:
            fields["archiveSha256"] = archive["sha256"]
    record.update(fields)
    if not legacy:
        reader = runpy.run_path(str(project / "tools/sdk_target.py"))
        reader["sdk_target_from_lock"](document, target, arch)
    written = _publish(snapshots)
    status = f"已更新 {', '.join(written)}" if written else "SDK 锁已一致"
    if previous != delivery:
        status = f"{previous} -> {delivery}，{status}"
    print(f"[INFO] {key} Arupa {delivery} ABI {fields['abi']} 校验通过，{status}", flush=True)
