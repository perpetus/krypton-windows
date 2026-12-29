#!/usr/bin/env python3
# Copyright 2026 The Krypton Authors
# Use of this source code is governed by the GPL-3.0 license in LICENSE.
"""Put the current interface into a browser package for testing.

  collect  gather a built ui.dll and the files it needs into one folder
  add      put that folder beside the browser in a finished package

Windows on ARM ships this interface only. The x64 package also keeps the older
one, ui_legacy.dll, which its browser build takes from the latest release.
"""

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import struct
import sys
import tempfile
import urllib.request
import zipfile

BOOTSTRAP = 'Microsoft.WindowsAppRuntime.Bootstrap.dll'
MANIFEST = 'interface-manifest.json'
_CONTRACT = 'chromium_src/chrome/browser/ui/krypton_ui/include/krypton_ui/abi.h'
_FOUNDATION = 'Microsoft.WindowsAppSDK.Foundation'
_MACHINES = {'x64': 0x8664, 'arm64': 0xAA64}


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _require_machine(data, processor, name):
    """Refuse a module for another processor: Windows would only say it can't load it."""
    header, = struct.unpack_from('<I', data, 0x3C)
    machine, = struct.unpack_from('<H', data, header + 4)
    if data[header:header + 4] != b'PE\0\0' or machine != _MACHINES[processor]:
        raise SystemExit(f'{name} is not a module for {processor}')


def _bootstrap(ui, processor):
    """The Windows App SDK's loader, from the package version KryptonUI pins."""
    text = (ui / 'cmake/WindowsAppSDK.cmake').read_text(encoding='utf-8')
    version, expected = re.search(
        rf'"{re.escape(_FOUNDATION)}\|([\d.]+)\|([0-9a-f]{{64}})"', text).groups()
    name = _FOUNDATION.lower()
    with urllib.request.urlopen(
            f'https://api.nuget.org/v3-flatcontainer/{name}/{version}/{name}.{version}.nupkg',
            timeout=300) as response:
        package = response.read()
    if _digest(package) != expected:
        raise SystemExit(f'{_FOUNDATION} {version} differs from its pinned hash')
    with zipfile.ZipFile(io.BytesIO(package)) as files:
        return files.read(f'runtimes/win-{processor}/native/{BOOTSTRAP}')


def collect(args):
    sys.path.insert(0, str(args.browser / 'tools'))
    from krypton import ui_runtime  # pylint: disable=import-outside-toplevel

    contract = _digest((args.browser / _CONTRACT).read_bytes())
    generated = args.interface / 'crates/kr_abi_types/src/generated.rs'
    if contract not in generated.read_text(encoding='utf-8'):
        raise SystemExit('The browser and the interface have different C contracts')
    files = {'ui.dll': args.module.read_bytes(), BOOTSTRAP: _bootstrap(args.ui, args.processor)}
    for name, data in files.items():
        _require_machine(data, args.processor, name)
    for name, (size, digest) in ui_runtime.FONT_FILES.items():
        data = (args.ui / name).read_bytes()
        if (len(data), _digest(data)) != (size, digest):
            raise SystemExit(f'{name} differs from its pinned bytes')
        files[name] = data
    for name, data in files.items():
        target = args.output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (args.output / MANIFEST).write_text(json.dumps({
        'abi_sha256': contract, 'processor': args.processor,
        'files': {name: _digest(data) for name, data in sorted(files.items())},
    }, indent=2) + '\n', encoding='utf-8')
    print(f'Collected {len(files)} files for {args.processor}')


def _checked_files(folder, processor):
    """The files the manifest names, once all of them match it."""
    manifest = json.loads((folder / MANIFEST).read_text(encoding='utf-8'))
    if manifest['processor'] != processor:
        raise SystemExit(f'This interface is for {manifest["processor"]}')
    found = {path.relative_to(folder).as_posix(): _digest(path.read_bytes())
             for path in folder.rglob('*') if path.is_file() and path.name != MANIFEST}
    if found != manifest['files']:
        raise SystemExit("The interface's files differ from their manifest")
    return sorted(found)


def add(args):
    names = _checked_files(args.interface, args.processor)
    args.output.mkdir(parents=True, exist_ok=True)
    package = args.output / args.package.name
    if package.exists():
        raise SystemExit(f'{package} already exists')
    with tempfile.TemporaryDirectory(dir=args.output) as unpacked:
        with zipfile.ZipFile(args.package) as files:
            files.extractall(unpacked)
        folder, = Path(unpacked).iterdir()
        _require_machine((folder / 'krypton.exe').read_bytes(), args.processor, 'krypton.exe')
        for name in names:
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(args.interface / name, target)
        shutil.make_archive(str(package.with_suffix('')), 'zip', unpacked, folder.name)
    print(f'{package.name}: {package.stat().st_size / 1e6:.0f} MB')


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    gather = commands.add_parser('collect')
    gather.add_argument('--module', type=Path, required=True, help='the built ui.dll')
    gather.add_argument('--interface', type=Path, required=True, help='KryptonRS checkout')
    gather.add_argument('--browser', type=Path, required=True, help='Krypton checkout')
    gather.add_argument('--ui', type=Path, required=True, help='KryptonUI checkout')
    place = commands.add_parser('add')
    place.add_argument('--interface', type=Path, required=True, help='the collected folder')
    place.add_argument('--package', type=Path, required=True, help='the .zip of the browser')
    for command in (gather, place):
        command.add_argument('--processor', choices=_MACHINES, required=True)
        command.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    {'collect': collect, 'add': add}[args.command](args)


if __name__ == '__main__':
    sys.exit(main())
