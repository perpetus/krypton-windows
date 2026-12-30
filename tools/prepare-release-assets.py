# Copyright 2026 The Krypton Authors
# Use of this source code is governed by the GPL-3.0 license in LICENSE.
"""Build, sign, and verify the complete Windows upload set from a staged browser."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from release_common import (REPOSITORY, ROOT, capture, load_module, read_json, require, run_logged,
                            save_json, version)
from updater_graphs import build_installer_targets, ninja_preflight
from upload_set import asset_names, digest, protocol, stage, stamp, verify_upload_set
from channel_heads import head_name

REPOS = ('Krypton', 'KryptonUI', 'KryptonUpdater', 'krypton-windows', 'KryptonRS')
ABI_PATH = 'chrome/browser/ui/krypton_ui/include/krypton_ui/abi.h'
NOTICE_FILES = ('LICENSE', 'README.chromium', 'ThirdPartyNotices.txt', 'Privacy.md',
                'notices/*/LICENSE', 'notices/*/README.chromium')
ENGINE_NOTICES = ('krypton_bergamot', 'krypton_moonshine', 'krypton_onnxruntime')


def published_base(directory, work, package_browser, logs, target_version):
    remote = json.loads(capture('gh', 'api', f'repos/{REPOSITORY}/releases/latest'))
    require(not remote['draft'] and not remote['prerelease'], 'Expected a published stable delta base')
    release = remote['tag_name'].removeprefix('v')
    require(version(target_version) > version(release),
            'Release must be newer than the public stable version')
    full = f'KryptonUpdate-{release}-win-x64.7z'
    published = {item['name'] for item in remote['assets']}
    content_published = protocol.CONTENT_METADATA in published
    metadata_name = protocol.CONTENT_METADATA if content_published else protocol.LEGACY_METADATA
    names = [metadata_name, metadata_name + '.sig', full]
    prior_bridge = None
    if content_published:
        names += [protocol.LEGACY_METADATA, protocol.LEGACY_METADATA + '.sig']

    if directory is None:
        directory = work / 'download'
        directory.mkdir()
        patterns = [arg for name in names for arg in ('--pattern', name)]
        run_logged(logs, 'download-published-base', 'gh', 'release', 'download',
                   remote['tag_name'], '--repo', REPOSITORY, '--dir', directory, *patterns)
    assets = {item['name']: item for item in remote['assets']}
    for name in names:
        path = directory / name
        asset = assets[name]
        require(asset['state'] == 'uploaded' and path.stat().st_size == asset['size']
                and 'sha256:' + digest(path) == asset['digest'], f'Published base asset mismatch: {name}')
    metadata_path = directory / metadata_name
    stage.verify(metadata_path)
    info = read_json(metadata_path)
    require((info['repository'], info['channel'], info['version'], info['tag']) ==
            (REPOSITORY, 'stable', release, remote['tag_name']), 'Invalid published base identity')
    archive = directory / full
    require(info['full']['name'] == full and info['full']['size'] == archive.stat().st_size
            and info['full']['sha256'] == digest(archive), 'Published base digest does not match signed metadata')
    manifest = work / 'browser.7z.manifest.json'
    manifest.write_bytes(info['package_manifest'].encode('utf-8'))
    manifest.with_suffix('.json.sig').write_bytes(bytes.fromhex(info['package_signature']))
    stage.verify(manifest)
    record = work / 'package.json'
    save_json(record, {'browser_version': release, 'archive': str(archive),
                       'archive_sha256': info['full']['sha256'], 'manifest': str(manifest),
                       'manifest_signature': str(manifest) + '.sig'})
    if content_published:
        prior_bridge = directory / protocol.LEGACY_METADATA
        stage.verify(prior_bridge)
        bridge = read_json(prior_bridge)
        require((bridge['schema'], bridge['version'], bridge['tag']) ==
                (1, protocol.BRIDGE_VERSION, 'v' + protocol.BRIDGE_VERSION),
                'Invalid permanent bridge identity')
        require(bridge['sequence'] < info['sequence'], 'Bridge sequence did not precede v2')
    native = work / ('krypton.7z' if content_published else 'helium.7z')
    run_logged(logs, 'extract-base-native', '7z', 'e', archive, native.name, f'-o{work}', '-y')
    native_entry = next(item for item in read_json(manifest)['files'] if item['path'] == native.name)
    require(native.stat().st_size == native_entry['size'] and digest(native) == native_entry['sha256'],
            'Published native archive differs from its signed file inventory')
    helper = work / 'KryptonUpdater.exe'
    helper_entry = f'Helium-bin/{release}/Installer/{helper.name}'
    run_logged(logs, 'extract-base-updater', '7z', 'e', native, helper_entry,
               helper_entry + '.sig', f'-o{work}', '-y')
    stage.verify(helper)
    patcher = work / 'KryptonPatch.exe'
    package_browser.extract_resource(helper, 107, patcher)
    return info, record, patcher, native, prior_bridge


def snapshot_inputs(browser, host):
    files = [host / 'version.txt', browser.parents[1] / 'chrome/VERSION',
             *(browser / name for name in ('args.gn', '.ninja_log', '.ninja_deps', 'krypton.exe',
                                           'krypton.dll', 'chrome_elf.dll', 'setup.exe'))]
    release_marker = browser.parents[1] / 'chrome/KRYPTON_VERSION'
    if release_marker.is_file():
        files.append(release_marker)
    return {file: (file.stat().st_mtime_ns, digest(file)) for file in files}


def check_runtime(browser, host, ui_source, ui_dir):
    runtime = load_module('ui_runtime', host / 'tools/krypton/ui_runtime.py')
    abi = host / 'chromium_src' / ABI_PATH
    runtime.verify_contract(abi, ui_source)
    require(abi.read_bytes() == (browser.parents[1] / ABI_PATH).read_bytes(),
            'Prepared browser ABI differs from the owned host ABI')
    runtime.verify_manifest(browser, abi)
    ui_files = runtime.verify_runtime(browser)
    require(ui_files == runtime.verify_runtime(ui_dir),
            'The staged browser and Release UI runtime differ')
    for name, (size, expected) in runtime.FONT_FILES.items():
        blob = subprocess.run(
            ['git', '-C', ui_source, 'show', f'HEAD:{name}'],
            check=True, capture_output=True).stdout
        require(len(blob) == size and hashlib.sha256(blob).hexdigest() == expected,
                f'Bundled interface font is missing or differs in the committed UI source: {name}')
    entries = []
    translations = browser / 'krypton_translation_manifest.json'
    speech = browser / 'krypton_speech_manifest.json'
    if translations.is_file() or (browser / 'krypton_translate.dll').exists():
        item = read_json(translations)
        require(item['path'] == 'krypton_translate.dll', 'Wrong translation engine in build manifest')
        entries.append({**item, 'name': item['path']})
    if speech.is_file() or any((browser / name).exists() for name in ('krypton_speech.dll', 'onnxruntime.dll')):
        speech_files = read_json(speech)['files']
        require({'krypton_speech.dll', 'onnxruntime.dll'} <= {item['name'] for item in speech_files},
                'Voice build manifest is missing its engine or inference runtime')
        entries.extend(speech_files)
    require(len({item['name'] for item in entries}) == len(entries), 'Duplicate native engine manifest entry')
    for item in entries:
        name = item['name']
        require(Path(name).name == name and not Path(name).drive, 'Unsafe engine filename')
        file = browser / name
        require(file.stat().st_size == item['size'] and digest(file) == item['sha256'],
                f'Engine runtime does not match its build manifest: {name}')
    return {**ui_files, **{item['name']: item['sha256'] for item in entries}}


def copy_notices(browser, staged, info, native, work, logs):
    source = browser.parents[1] / 'third_party'
    target = staged.parents[1] / 'third_party'
    for component in ENGINE_NOTICES:
        for pattern in NOTICE_FILES:
            for path in (source / component).glob(pattern):
                if path.is_file():
                    destination = target / path.relative_to(source)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, destination)
    # The official CPU binary shipped with this notice even when it was not in
    # the public source tree. Reuse the signed previous copy for that same DLL.
    notice = target / 'krypton_onnxruntime/Privacy.md'
    if (staged / 'onnxruntime.dll').is_file() and not notice.is_file():
        prefix = f"Helium-bin/{info['version']}"
        run_logged(logs, 'recover-ort-notice', '7z', 'e', native, f'{prefix}/onnxruntime.dll',
                   f'{prefix}/Installer/Licenses/krypton_onnxruntime/Privacy.md', f'-o{work}', '-y')
        previous = work / 'onnxruntime.dll'
        published_notice = work / 'Privacy.md'
        if (previous.is_file() and published_notice.is_file()
                and digest(previous) == digest(staged / 'onnxruntime.dll')):
            notice.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(published_notice, notice)


def verify_native_inventory(work, native_base, base_version, release, runtime, allowed_missing):
    manifest = read_json(work / 'chromium-files.manifest.json')
    require(manifest['version'] == release, 'Unexpected native package version')
    files = {entry['path']: entry['sha256'] for entry in manifest['files']}
    require(len(files) == len(manifest['files']), 'Duplicate native package path')
    for name, sha in runtime.items():
        require(files.get(f'{release}/{name}') == sha, f'Engine file dropped from versioned payload: {name}')
    listing = capture('7z', 'l', '-slt', '-ba', native_base)
    previous = set()
    for entry in listing.replace('\r\n', '\n').split('\n\n'):
        fields = dict(line.split(' = ', 1) for line in entry.splitlines() if ' = ' in line)
        path = fields.get('Path', '').replace('\\', '/')
        if path.startswith('Helium-bin/') and not fields.get('Attributes', '').startswith('D'):
            relative = path.removeprefix('Helium-bin/')
            if relative.startswith(f'{base_version}/'):
                relative = f'{release}/' + relative.removeprefix(f'{base_version}/')
            relative = relative.replace(f'/{base_version}.manifest', f'/{release}.manifest')
            previous.add(relative)
    require(previous, 'Could not read the previous native package inventory')
    replacements = {
        'chrome.exe': 'krypton.exe',
        'chrome.VisualElementsManifest.xml': 'krypton.VisualElementsManifest.xml',
        f'{release}/chrome.dll': f'{release}/krypton.dll',
        f'{release}/krypton_ui.dll': f'{release}/ui_legacy.dll',
    }
    renamed = {old: new for old, new in replacements.items()
               if old in previous and old not in files and new in files}
    missing = previous - files.keys() - renamed.keys()
    require(missing == set(allowed_missing),
            f'Previous payload removals differ from the approved list: {sorted(missing)}')
    save_json(work / 'runtime-inventory-comparison.json',
              {'previous_files': len(previous), 'new_files': len(files),
               'removed': sorted(missing), 'renamed': renamed,
               'added': sorted((files.keys() - previous).difference(renamed.values()))})


def prepare(args):
    require(os.name == 'nt' and os.environ.get('VSCMD_ARG_TGT_ARCH', '').lower() == 'x64',
            'Open an x64 Visual Studio developer shell before building packages')
    output = args.output.resolve()
    require(all(tool for tool in (shutil.which('7z'), shutil.which('pwsh'), shutil.which('gh'))),
            '7z, PowerShell 7, and GitHub CLI are required')
    browser, host, updater, ui_dir = args.browser, args.host_root, args.updater_root, args.ui_dir
    require(browser == (host / 'build/src/out/Default').resolve(),
            'Select the existing host development output with --browser')
    require(not any((host / 'build').glob('*/benchmark-quiet-hold.json')), 'Benchmark quiet hold is active')
    require(args.notes.is_file(), 'Provide reviewed Markdown release notes')
    stage.check_public_content('release notes', args.notes.read_bytes())
    public = args.public_root
    repos = [(public / name).resolve(strict=True) for name in REPOS]
    require(all(checkout.parent == public for checkout in repos),
            'Expected the five reviewed checkouts under one workspace')
    if args.rs_root:
        repos[4] = args.rs_root
    require(host == repos[0] and ROOT == repos[3],
            'Use the reviewed browser and Windows development checkouts')
    require(not output.exists() and all(
        not output.is_relative_to(checkout) or
        (checkout == repos[2] and (checkout / 'out') in output.parents)
        for checkout in repos),
        'Choose a fresh output directory outside source trees or under updater out')
    for name, path in zip(REPOS, repos):
        origin = capture('git', '-C', path, 'remote', 'get-url', 'origin').lower().removesuffix('.git')
        require(origin in (f'https://github.com/perpetus/{name.lower()}',
                           f'git@github.com:perpetus/{name.lower()}'), f'Unexpected public origin for {name}')
        # Resolve and validate all Git pins before opening a build graph.
        for _ in stage.git_sources(path, Path(name), [], initial=True):
            pass
    require(capture('git', '-C', updater, 'rev-parse', 'HEAD^{tree}') ==
            capture('git', '-C', repos[2], 'rev-parse', 'HEAD^{tree}') and
            not capture('git', '-C', updater, 'status', '--porcelain', '--untracked-files=no'),
            'The updater used for the build must match the reviewed public source tree')
    packager = load_module('package_browser', updater / 'tools/package-browser.py')
    compiled, engine = stamp.file_versions(browser / 'krypton.exe')
    release = args.version or compiled
    version(release)
    require(compiled == (host / 'version.txt').read_text().strip() ==
            (repos[0] / 'version.txt').read_text().strip(), 'Browser source and build versions differ')
    require(version(release) >= version(compiled) and (release == compiled or len(release) == len(compiled)),
            'A package-only version bump must be newer and equal-length')
    runtime = check_runtime(browser, host, repos[1], ui_dir)
    online, offline = (updater / 'out/build' / name for name in ('windows', 'windows-offline'))
    for graph in (online, offline):
        if graph.exists() or not args.initialize_updater_graphs:
            ninja_preflight(graph)
    before = snapshot_inputs(browser, host)

    output.mkdir(parents=True)
    logs = output / 'logs'
    work = output / 'work'
    base = work / 'published-base'
    logs.mkdir()
    base.mkdir(parents=True)
    info, base_record, patcher, native_base, prior_bridge = published_base(args.base_dir, base, packager, logs, release)
    require(not any(item['tag_name'] == f'v{release}' for item in json.loads(
        capture('gh', 'api', f'repos/{REPOSITORY}/releases?per_page=100'))),
        'This release already exists. Choose a new version to prepare another stable update.')

    staged = browser
    stage_record = None
    if release != compiled:
        copy = work / 'browser-stage'
        run_logged(logs, 'stamp-distribution-copy', sys.executable, '-B', ROOT / 'tools/prepare-ui-release.py',
                   '--browser-dir', browser, '--ui-dir', ui_dir, '--version', release, '--output-dir', copy)
        staged = copy / 'src/out/Default'
        stage_record = copy / 'ui-release-inputs.json'
        for name, expected in runtime.items():
            if name.startswith('fonts/'):
                target = staged / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(browser / name, target)
                require(digest(target) == expected,
                        f'Bundled interface font differs in the versioned staging copy: {name}')
        copy_notices(browser, staged, info, native_base, base, logs)
        require(stamp.file_versions(staged / 'krypton.exe') == (release, engine), 'Stamped browser version mismatch')
    build_installer_targets(updater, online, release, logs, 'online',
                            ('KryptonWebSetup', 'KryptonUpdater', 'KryptonUninstaller'),
                            browser / 'KryptonPatch.exe',
                            initialize=args.initialize_updater_graphs)
    helpers = work / 'helpers'
    helpers.mkdir()
    for name in ('KryptonUpdater.exe', 'KryptonUninstaller.exe'):
        shutil.copy2(online / 'bin/Release' / name, helpers)
    tools = updater / 'tools'
    prereqs = work / 'prerequisites'
    run_logged(logs, 'verify-prerequisites', 'pwsh', '-NoProfile', '-File',
               tools / 'prepare-prerequisites.ps1', '-BrowserDir', staged, '-OutputDir', prereqs,
               '-KryptonUiDir', repos[1], '-UiBinary', ui_dir / 'ui_legacy.dll')
    key = ('--key-path', args.key_path) if args.key_path else ()
    bridge_build = ('--bridge',) if release == protocol.BRIDGE_VERSION else ()
    stored_target = () if args.without_delta else ('--stored-delta-target',)
    run_logged(logs, 'package-browser', sys.executable, '-B', tools / 'package-browser.py', 'stage',
               '--browser-dir', staged, '--work-dir', work, '--updater', helpers / 'KryptonUpdater.exe',
               '--uninstaller', helpers / 'KryptonUninstaller.exe', '--prerequisites-dir', prereqs,
               '--krypton-rs-dir', repos[4],
               *bridge_build, *stored_target, *key)
    package_json = work / 'package.json'
    package = read_json(package_json)
    require(package['browser_version'] == release, 'Wrong packaged native version')
    version_dir = work / 'chromium-payload/Helium-bin' / release
    for name in ('KryptonUpdater.exe', 'KryptonUninstaller.exe'):
        file = version_dir / 'Installer' / name
        stage.verify(file)
        require(stamp.file_versions(file)[0] == release, f'Wrong versioned helper: {name}')
    verify_native_inventory(work, native_base, info['version'], release, runtime, args.allow_removed)
    build_installer_targets(updater, offline, release, logs, 'offline', ('KryptonSetup',),
                            browser / 'KryptonPatch.exe', package,
                            initialize=args.initialize_updater_graphs)

    built = (('offline', offline / 'bin/Release/KryptonSetup.exe'),
             ('web', online / 'bin/Release/KryptonWebSetup.exe'))
    dist = output / 'dist'
    dist.mkdir()
    for kind, installer in built:
        destination = dist / f'KryptonSetup-{release}-{kind}-x64.exe'
        require(stamp.file_versions(installer)[0] == release, 'Installer version mismatch')
        shutil.copy2(installer, destination)
        stage.sign(destination, updater, args.key_path)
        destination.with_suffix('.exe.sha256').write_bytes(
            f'{digest(destination)}  {destination.name}\n'.encode('ascii'))
        mode = 'verify-embedded' if kind == 'offline' else 'verify-web'
        extra = ('--package-json', package_json) if kind == 'offline' else ()
        run_logged(logs, f'verify-{kind}', sys.executable, '-B', tools / 'package-browser.py',
                   mode, '--installer', destination, *extra)
    bridge = ('--bridge-package', work / 'bridge/package.json') if bridge_build else (
        '--previous-bridge-metadata', prior_bridge)
    require(bridge[1] is not None, 'Published stable has no verified legacy pointer')
    bases = ('--base-package-json', base_record)
    delta_mode = ('--without-delta',) if args.without_delta else ()
    validation = ('--validation-dir', work / 'validation-only') if bridge_build else ()
    addresses = ('--download-addresses', args.download_addresses) if args.download_addresses else ()
    sequence = max(time.time_ns() // 1_000_000, info['sequence'] + 2)
    run_logged(logs, 'prepare-signed-update', sys.executable, '-B', tools / 'prepare-content-release.py',
               '--package-json', package_json, '--output-dir', dist / 'github',
               '--sequence', sequence, '--zucchini', patcher,
               '--delta-generator', browser / 'KryptonDeltaGenerator.exe',
               *bases, *bridge, *delta_mode, *validation, *addresses, *key)
    signed, _, _ = protocol.read_update_set(dist / 'github', stage.verify)
    require(len(signed['deltas']) == (0 if args.without_delta or bridge_build else 1),
            'Unexpected number of public v2 deltas.')
    if bridge_build:
        bridge_metadata = read_json(dist / 'github' / protocol.LEGACY_METADATA)
        require(len(bridge_metadata['deltas']) == (0 if args.without_delta else 1),
                'Expected the verified legacy bridge delta.')
        if not args.without_delta:
            require((work / 'validation-only/validation-only.json').is_file(),
                    'The unpublished installed-base validation artifact is missing.')
    upload = output / 'github'
    stage_args = ('--browser-stage-record', stage_record) if stage_record else ()
    if args.arm_output:
        stage_args += ('--arm-output', args.arm_output)
    if args.updates_tool:
        stage_args += ('--updates-tool', args.updates_tool)
    if args.urgency:
        stage_args += ('--urgency', args.urgency)
    run_logged(logs, 'assemble-complete-upload-set', sys.executable, '-B', ROOT / 'tools/stage-release.py',
               '--browser-root', repos[0], '--ui-root', repos[1], '--updater-source', repos[2],
               '--rs-root', repos[4],
               '--windows-root', repos[3], '--updater-root', updater, '--ui-dir', ui_dir,
               '--dist-dir', dist, '--output-dir', upload, '--notes-file', args.notes,
               '--release-type', 'stable', *stage_args, *key)
    require(snapshot_inputs(browser, host) == before, 'The development browser or tracking changed during packaging')
    require(check_runtime(browser, host, repos[1], ui_dir) == runtime,
            'The language runtime changed during packaging')
    verified = verify_upload_set(upload)
    if args.updates_tool:
        run_logged(logs, 'plan-update-origin', args.updates_tool, 'plan',
                   upload, upload, output / 'update-origin', *verified)
    print(f'Upload list: {upload / "UPLOAD-ASSETS.txt"}', flush=True)


def main():
    workspace = ROOT.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', help='Package-only version override for an equal-length maintenance bump')
    parser.add_argument('--output', type=Path, help='Fresh directory for the upload set and build evidence')
    parser.add_argument('--notes', type=Path, help='Reviewed release Markdown')
    parser.add_argument('--public-root', type=Path, default=workspace,
                        help='Workspace containing the five reviewed development checkouts')
    parser.add_argument('--rs-root', type=Path,
                        help="Reviewed KryptonRS checkout, when the workspace's own is in use")
    parser.add_argument('--arm-output', type=Path,
                        help='Output of prepare-arm-assets.py to upload with this release')
    parser.add_argument('--host-root', type=Path, default=workspace / 'Krypton')
    parser.add_argument('--updater-root', type=Path, default=workspace / 'KryptonUpdater')
    parser.add_argument('--browser', type=Path, help='Existing staged development browser output')
    parser.add_argument('--ui-dir', type=Path,
                        default=workspace / 'Krypton/build/src/krypton_ui_runtime',
                        help='Runtime directory with both Release interface modules')
    parser.add_argument('--base-dir', type=Path, help='Cached files from the latest public stable release')
    parser.add_argument('--key-path', type=Path, help='Path to the existing DPAPI signing key')
    parser.add_argument('--updates-tool', type=Path, help='Local krypton-updates executable that prepares the signed channel heads')
    parser.add_argument('--download-addresses', type=Path, help='HTTPS asset URL arrays for the x64 release')
    parser.add_argument('--initialize-updater-graphs', action='store_true',
                        help='Allow initial configuration of missing updater Release graphs')
    parser.add_argument('--without-delta', action='store_true', help='Prepare an explicitly approved full-only release')
    parser.add_argument('--allow-removed', action='append', default=[], metavar='PAYLOAD_PATH',
                        help='An explicitly reviewed removal from the previous native payload')
    parser.add_argument('--verify-only', type=Path, metavar='UPLOAD_DIR',
                        help='Check an existing signed upload set without building')
    parser.add_argument('--plan-only', action='store_true',
                        help='List assets from a signed local base without building or writing files')
    parser.add_argument('--urgency', choices=('security',), help='Mark the signed heads as a security update')
    args = parser.parse_args()
    if args.urgency and not args.updates_tool:
        parser.error('--urgency requires --updates-tool')
    if args.plan_only:
        if args.verify_only or not args.version or not args.base_dir:
            parser.error('--plan-only requires --version and --base-dir')
        record, metadata, assets = protocol.plan_updates(
            args.base_dir.resolve(strict=True), args.version, args.without_delta,
            stage.verify, digest, version)
        sets = {'x64': (metadata, assets)}
        if args.arm_output:
            arm = args.arm_output.resolve(strict=True) / 'dist/github'
            signed, arm_metadata, arm_assets = protocol.read_update_set(arm, stage.verify, 'arm64')
            require(signed['version'] == args.version, 'ARM64 assets are for another version')
            sets['arm64'] = (arm_metadata, arm_assets)
        names = asset_names(args.version, sets)
        if args.updates_tool:
            names.update(head_name(processor) for processor in sets)
        record['assets'] = sorted(names)
        record['upload_count'] = len(record['assets'])
        print(json.dumps(record, indent=2))
    elif args.verify_only:
        verify_upload_set(args.verify_only.resolve(strict=True))
    else:
        if not args.output or not args.notes:
            parser.error('Packaging requires --output and --notes')
        if not args.updates_tool:
            parser.error('Packaging requires --updates-tool. Installed browsers find updates through the signed heads')
        if args.browser is None:
            args.browser = args.host_root / 'build/src/out/Default'
        for name in ('host_root', 'updater_root', 'browser', 'ui_dir', 'public_root', 'rs_root', 'arm_output', 'notes',
                     'base_dir', 'key_path', 'updates_tool', 'download_addresses'):
            path = getattr(args, name)
            if path is not None:
                setattr(args, name, path.resolve(strict=True))
        prepare(args)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f'Release preparation stopped: {error}')
