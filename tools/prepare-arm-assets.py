# Copyright 2026 The Krypton Authors
# Use of this source code is governed by the GPL-3.0 license in LICENSE.
"""Build, sign, and check the installers and update files for Windows on ARM.

The browser and the interface come from a hosted ARM build that ran with its
installer option. Run this from a developer shell that compiles for ARM on an
x64 PC, then pass the output folder to prepare-release-assets.py --arm-output.
"""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from release_common import ROOT, capture, load_module, read_json, require, run_logged, version
from updater_graphs import build_installer_targets
from upload_set import digest, protocol, stage, stamp

PROCESSOR = 'arm64'


def check_files(folder, files):
    for name, expected in files.items():
        require(digest(folder / name) == expected, f'The downloaded build is incomplete or changed: {name}')


def assemble_browser(build, interface, host, target):
    """Join the browser and its interface, both checked against their own records."""
    record = read_json(build / 'browser-build.json')
    commit = record['commit']
    later = capture('git', '-C', host, 'diff', '--name-only', commit, 'HEAD').splitlines()
    require(all(name.endswith('.md') for name in later), 'The ARM browser was built from other sources')
    check_files(build, record['files'])
    manifest = read_json(interface / 'interface-manifest.json')
    require(manifest['processor'] == PROCESSOR, 'The interface was built for another processor')
    check_files(interface, manifest['files'])
    header = subprocess.run(
        ['git', '-C', str(host), 'show',
         f'{commit}:chromium_src/chrome/browser/ui/krypton_ui/include/krypton_ui/abi.h'],
        check=True, capture_output=True).stdout
    require(hashlib.sha256(header).hexdigest() == manifest['abi_sha256'],
            'The browser and the interface use different contracts')
    browser = target / 'out/Default'
    for source, names, destination in ((build, record['files'], target),
                                       (interface, manifest['files'], browser)):
        for name in names:
            file = destination / name
            file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / name, file)
    return browser, record['product_version']


def main():
    workspace = ROOT.parent
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--browser-build', type=Path, required=True,
                        help='Unpacked krypton-windows-arm64-build artifact')
    parser.add_argument('--interface', type=Path, required=True,
                        help='Unpacked krypton-interface-windows-arm64 artifact')
    parser.add_argument('--output', type=Path, required=True, help='Fresh directory for the results')
    parser.add_argument('--updater-root', type=Path, default=workspace / 'KryptonUpdater')
    parser.add_argument('--rs-root', type=Path, default=workspace / 'KryptonRS')
    parser.add_argument('--vcpkg-toolchain', type=Path, help='For a graph that does not exist yet')
    parser.add_argument('--vcpkg-installed', type=Path, help='ARM libraries for a new graph')
    parser.add_argument('--key-path', type=Path, help='Path to the existing DPAPI signing key')
    prior = parser.add_mutually_exclusive_group(required=True)
    prior.add_argument('--previous-arm-manifest', type=Path, help='Cached signed schema 2 manifest from the latest ARM64 release')
    prior.add_argument('--first-arm-release', action='store_true', help='Use only for the first ARM64 stable release')
    parser.add_argument('--download-addresses', type=Path, help='HTTPS asset URL arrays for the ARM64 release')
    args = parser.parse_args()
    require(os.name == 'nt' and os.environ.get('VSCMD_ARG_TGT_ARCH', '').lower() == PROCESSOR,
            'Open a developer shell for ARM on x64 before building packages')
    updater, rs, build, interface = (
        path.resolve(strict=True)
        for path in (args.updater_root, args.rs_root, args.browser_build, args.interface))
    host = workspace / 'Krypton'
    require(capture('git', '-C', updater, 'rev-parse', 'HEAD^{tree}') ==
            capture('git', '-C', workspace / 'KryptonUpdater', 'rev-parse', 'HEAD^{tree}') and
            not capture('git', '-C', updater, 'status', '--porcelain', '--untracked-files=no'),
            'The updater used for the build must match the reviewed source tree')

    output = args.output.resolve()
    logs, work, dist = (output / name for name in ('logs', 'work', 'dist'))
    output.mkdir(parents=True)
    for folder in (logs, work, dist):
        folder.mkdir()
    browser, release = assemble_browser(build, interface, host, work / 'browser')
    version(release)
    require(stamp.file_versions(browser / 'krypton.exe')[0] == release ==
            (host / 'version.txt').read_text().strip(), 'Browser source and build versions differ')

    sequence = time.time_ns() // 1_000_000
    if args.previous_arm_manifest:
        previous = args.previous_arm_manifest.resolve(strict=True)
        stage.verify(previous)
        base = read_json(previous)
        protocol.identity(base, 2, check_freshness=False)
        require(base.get('processor') == PROCESSOR and version(base['version']) < version(release),
                'The previous ARM64 manifest must be from an earlier stable release')
        sequence = max(sequence, base['sequence'] + 1)

    graphs = updater / 'out/build'
    new_graph = {'initialize': bool(args.vcpkg_installed)}
    if args.vcpkg_installed:
        installed = args.vcpkg_installed.resolve(strict=True)
        toolchain = args.vcpkg_toolchain.resolve(strict=True)
        new_graph['fresh_settings'] = (
            f'-DCMAKE_TOOLCHAIN_FILE:FILEPATH={toolchain.as_posix()}', '-DVCPKG_MANIFEST_MODE:BOOL=OFF',
            f'-DVCPKG_INSTALLED_DIR:PATH={installed.as_posix()}')
    patcher = browser / 'KryptonPatch.exe'
    online = graphs / f'windows-{PROCESSOR}'
    build_installer_targets(updater, online, release, logs, 'online',
                            ('KryptonWebSetup', 'KryptonUpdater', 'KryptonUninstaller'),
                            patcher, **new_graph)
    helpers = work / 'helpers'
    helpers.mkdir()
    for name in ('KryptonUpdater.exe', 'KryptonUninstaller.exe'):
        shutil.copy2(online / 'bin/Release' / name, helpers)

    tools = updater / 'tools'
    key = ('--key-path', args.key_path) if args.key_path else ()
    prerequisites = work / 'prerequisites'
    run_logged(logs, 'verify-prerequisites', 'pwsh', '-NoProfile', '-File',
               tools / 'prepare-prerequisites.ps1', '-BrowserDir', browser, '-OutputDir', prerequisites,
               '-KryptonUiDir', workspace / 'KryptonUI', '-Processor', PROCESSOR)
    run_logged(logs, 'package-browser', sys.executable, '-B', tools / 'package-browser.py', 'stage',
               '--processor', PROCESSOR, '--browser-dir', browser, '--work-dir', work,
               '--updater', helpers / 'KryptonUpdater.exe',
               '--uninstaller', helpers / 'KryptonUninstaller.exe',
               '--prerequisites-dir', prerequisites, '--krypton-rs-dir', rs, *key)
    package_json = work / 'package.json'
    package = read_json(package_json)
    require(package['browser_version'] == release, 'Wrong packaged native version')
    for name in ('KryptonUpdater.exe', 'KryptonUninstaller.exe'):
        file = work / 'chromium-payload/Helium-bin' / release / 'Installer' / name
        stage.verify(file)
        require(stamp.file_versions(file)[0] == release, f'Wrong versioned helper: {name}')

    offline = graphs / f'windows-{PROCESSOR}-offline'
    build_installer_targets(updater, offline, release, logs, 'offline', ('KryptonSetup',),
                            patcher, package, **new_graph)
    targets = load_module('release_targets', tools / 'release_targets.py')
    for kind, installer in (('offline', offline / 'bin/Release/KryptonSetup.exe'),
                            ('web', online / 'bin/Release/KryptonWebSetup.exe')):
        targets.TARGETS[PROCESSOR].require_programs(installer)
        require(stamp.file_versions(installer)[0] == release, 'Installer version mismatch')
        destination = dist / f'KryptonSetup-{release}-{kind}-{PROCESSOR}.exe'
        shutil.copy2(installer, destination)
        stage.sign(destination, updater, args.key_path)
        destination.with_suffix('.exe.sha256').write_bytes(
            f'{digest(destination)}  {destination.name}\n'.encode('ascii'))
        mode = ('verify-embedded', '--package-json', package_json) if kind == 'offline' else ('verify-web',)
        run_logged(logs, f'verify-{kind}', sys.executable, '-B', tools / 'package-browser.py',
                   *mode, '--installer', destination)

    # No earlier ARM version exists to update from, so this set has no delta yet.
    addresses = ('--download-addresses', args.download_addresses) if args.download_addresses else ()
    run_logged(logs, 'prepare-signed-update', sys.executable, '-B', tools / 'prepare-content-release.py',
               '--processor', PROCESSOR, '--package-json', package_json,
               '--output-dir', dist / 'github', '--sequence', sequence,
               '--zucchini', patcher, '--without-delta', *addresses, *key)
    signed, _, _ = protocol.read_update_set(dist / 'github', stage.verify, PROCESSOR)
    require(signed['version'] == release and not signed['deltas'], 'Unexpected ARM update')
    print(f'ARM installers and update files for {release}: {dist}', flush=True)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f'ARM packaging stopped: {error}')
