#!/usr/bin/env python3
"""Install reviewed upstream binaries inside this project, without global changes."""
import hashlib
import argparse
import json
import os
from pathlib import Path
import shutil
import tarfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / '.tools'
CACHE = ROOT / '.runtime' / 'downloads'
ASSETS = [
    ('colima', 'https://github.com/abiosoft/colima/releases/download/v0.10.3/colima-Darwin-x86_64', '3082737fe8a98afda11cba7d9a20b6e56fe80c6153464beda04bec630758770b', 'binary'),
    ('lima', 'https://github.com/lima-vm/lima/releases/download/v2.3.0/lima-2.3.0-Darwin-x86_64.tar.gz', 'd58bc7d6b8158d638720d8c8fdb17eb58527dfead6a29a5b60f48a35ee4a65a6', 'lima'),
    ('uv', 'https://github.com/astral-sh/uv/releases/download/0.13.7/uv-x86_64-apple-darwin.tar.gz', '20c47e4c1f630b8abaff8c291fa9b9aa300fef92c4fbff95adf198b55287cda7', 'uv'),
    ('docker', 'https://download.docker.com/mac/static/stable/x86_64/docker-29.9.3.tgz', None, 'docker'),
    ('docker-compose', 'https://github.com/docker/compose/releases/download/v5.7.0/docker-compose-darwin-x86_64', 'f57fad1fc3a942309b76da99e0a1c49dc97f7c56d4a03593d71bb01577aeeb29', 'binary'),
    ('docker-buildx', 'https://github.com/docker/buildx/releases/download/v0.38.2/buildx-v0.38.2.darwin-amd64', 'ad2418546e6d168a3e3b59fdf2a24997bc84263abeb4a5d9d0422cfe782743fc', 'binary'),
    ('ollama', 'https://github.com/ollama/ollama/releases/download/v0.40.15/ollama-darwin.tgz', '607c79d5d6315ef9d896db83adde736a4c0057196329843544e79b95afb260a8', 'ollama'),
]
ARM_RUNTIME_ASSETS = [
    ('colima-Darwin-arm64',
     'https://github.com/abiosoft/colima/releases/download/v0.10.3/colima-Darwin-arm64',
     '980ad8bf61a4ca370243f4cb41401a61276dcd2c2502bee7b9b86f9250169f34'),
    ('lima-2.3.0-Darwin-arm64.tar.gz',
     'https://github.com/lima-vm/lima/releases/download/v2.3.0/lima-2.3.0-Darwin-arm64.tar.gz',
     'b7af444bd8f91d3c307477e562f2cf3bd7595d62b9429185e4fa841563578cfc'),
]


def atomic_copy(source, destination):
    """Use a fresh inode so macOS never sees a signed executable change in place."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + '.installing')
    if temporary.exists() or temporary.is_symlink():
        temporary.unlink()
    shutil.copy2(source, temporary)
    os.replace(temporary, destination)


def install_tree(source, destination):
    for item in source.iterdir():
        target = destination / item.name
        if item.is_symlink():
            temporary = target.with_name(target.name + '.installing')
            target.parent.mkdir(parents=True, exist_ok=True)
            if temporary.exists() or temporary.is_symlink():
                temporary.unlink()
            temporary.symlink_to(os.readlink(item))
            os.replace(temporary, target)
        elif item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            install_tree(item, target)
        else:
            atomic_copy(item, target)


def extract(archive, target):
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as bundle:
        for member in bundle.getmembers():
            name = Path(member.name)
            if name.is_absolute() or '..' in name.parts:
                raise RuntimeError('Unsafe archive path: ' + member.name)
            if member.issym() or member.islnk():
                link_base = target / name.parent if member.issym() else target
                link_target = (link_base / member.linkname).resolve()
                try:
                    link_target.relative_to(target.resolve())
                except ValueError:
                    raise RuntimeError('Unsafe archive link: ' + member.name)
        bundle.extractall(target)


def install_arm_runtime():
    """Install native hypervisor tools alongside the existing Rosetta tools."""
    native = TOOLS / 'arm64'
    cache = CACHE / 'arm64'
    cache.mkdir(parents=True, exist_ok=True)
    downloads = []
    for name, url, expected in ARM_RUNTIME_ASSETS:
        download = cache / name
        if not download.exists():
            partial = download.with_name(download.name + '.partial')
            print('Downloading ' + name, flush=True)
            with urllib.request.urlopen(url, timeout=90) as source, partial.open('wb') as output:
                shutil.copyfileobj(source, output, 1024 * 1024)
            partial.replace(download)
        if hashlib.sha256(download.read_bytes()).hexdigest() != expected:
            raise RuntimeError('SHA256 mismatch for ' + name)
        downloads.append(download)
    archive = cache / 'lima-unpacked'
    extract(downloads[1], archive)
    install_tree(archive, native)
    atomic_copy(downloads[0], native / 'bin/colima')
    (native / 'bin/colima').chmod(0o755)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--refresh', action='store_true', help='Reinstall cached tools with fresh executable inodes; stop project services first.')
    parser.add_argument('--arm-runtime', action='store_true', help='Install the pinned native Colima and Lima beside the existing project tools.')
    args = parser.parse_args()
    if args.arm_runtime:
        install_arm_runtime()
        return
    if os.uname().machine != 'x86_64':
        raise SystemExit('These pinned downloads are for the inspected Intel Mac.')
    CACHE.mkdir(parents=True, exist_ok=True)
    (TOOLS / 'bin').mkdir(parents=True, exist_ok=True)
    manifest = ROOT / 'reports' / 'install-manifest.json'
    previous = {item['name']: item for item in json.loads(manifest.read_text())} if manifest.exists() else {}
    report = []
    for name, url, expected, kind in ASSETS:
        download = CACHE / url.rsplit('/', 1)[-1]
        print('Downloading / checking ' + name, flush=True)
        if not download.exists():
            partial = download.with_name(download.name + '.partial')
            with urllib.request.urlopen(url, timeout=60) as source, partial.open('wb') as output:
                shutil.copyfileobj(source, output, 1024 * 1024)
            partial.replace(download)
        digest = hashlib.sha256(download.read_bytes()).hexdigest()
        if expected and digest != expected:
            raise RuntimeError('SHA256 mismatch for ' + name)
        installed_binary = TOOLS / 'bin' / ('limactl' if name == 'lima' else name)
        if not args.refresh and previous.get(name, {}).get('sha256') == digest and installed_binary.exists():
            report.append(previous[name])
            print('Already installed ' + name, flush=True)
            continue
        if kind == 'binary':
            atomic_copy(download, TOOLS / 'bin' / name)
            (TOOLS / 'bin' / name).chmod(0o755)
        elif kind == 'lima':
            staging = CACHE / 'lima-unpacked'
            extract(download, staging)
            install_tree(staging, TOOLS)
        elif kind in ('uv', 'docker'):
            staging = CACHE / (name + '-unpacked')
            extract(download, staging)
            for executable in ([name, 'uvx'] if name == 'uv' else [name]):
                source = next(p for p in staging.rglob(executable) if p.is_file())
                atomic_copy(source, TOOLS / 'bin' / executable)
                (TOOLS / 'bin' / executable).chmod(0o755)
        elif kind == 'ollama':
            staging = CACHE / 'ollama-unpacked'
            extract(download, staging)
            (TOOLS / 'ollama').mkdir(exist_ok=True)
            install_tree(staging, TOOLS / 'ollama')
            source = next(p for p in (TOOLS / 'ollama').rglob('ollama') if p.is_file())
            dest = TOOLS / 'bin' / 'ollama'
            if dest.is_symlink():
                dest.unlink()
            dest.symlink_to(source)
        report.append({'name': name, 'url': url, 'sha256': digest,
                       'published_sha256_verified': expected is not None,
                       'bytes': download.stat().st_size})
        (ROOT / 'reports').mkdir(exist_ok=True)
        (ROOT / 'reports' / 'install-manifest.json').write_text(json.dumps(report, indent=2) + '\n')
        print('Installed ' + name, flush=True)
    manifest.write_text(json.dumps(report, indent=2) + '\n')
    print('Project-local tools installed.', flush=True)


if __name__ == '__main__':
    main()
