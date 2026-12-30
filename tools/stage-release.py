"""Verify and stage signed Windows release assets; never uploads or publishes."""

import argparse
import configparser
from datetime import datetime, timezone
import hashlib
import importlib.util
from itertools import groupby
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
from channel_heads import prepare_heads
import re
import shutil
import subprocess
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {'.git', '.agents', '.cache', '.claude', '.codex', '.credentials',
             '.cursor', '.deps', '.serena', '.t3', 'backup', 'backups', 'credentials', 'docs',
             'evidence', 'private-notes', 'out', 'reference', 'rtk',
             'node_modules', '__pycache__', 'ui-before', 'release-assets',
             '.release-staging'}
SKIP_NAMES = {'agents.md', 'claude.md', 'gemini.md', 'copilot-instructions.md',
              'cmakeuserpresets.json'}
SKIP_SUFFIXES = {'.dpapi', '.pfx', '.key', '.pem', '.pdb', '.obj', '.lib', '.exp',
                 '.log', '.exe', '.dll', '.msi', '.7z', '.zip', '.dmp', '.p12'}


PRIVATE_CONTENT = {
    'private key': re.compile(rb'-----BEGIN [A-Z ]*PRIVATE KEY-----'),
    'access token': re.compile(rb'gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|sntry[ush]_[A-Za-z0-9_-]{25,}'),
    'local checkout path': re.compile(rb'(?i)(?<![a-z0-9])[a-z]:[\\/]+code[\\/]'),
    'local user path': re.compile(rb'(?i)(?:[a-z]:[\\/]+users[\\/]+|(?<![\w.%-])/ho'
                                  rb'me/)(?!(?:public|preview)[\\/])[^\\/\s]+[\\/]'),
}

# Preserve reviewed, pinned upstream source bytes while scanning all other paths.
REVIEWED_HOME_PATHS = {
    'KryptonRS/third_party/gpui/crates/gpui_perf/src/scenarios/chat_patterns.rs':
        'ee9d7b9ad4ffff818851695f8ef16f116a8ddc30740edca7c6e85a57e70eec68',
    'KryptonRS/third_party/gpui/crates/path/src/path.rs':
        '2317e3dd690120aa51e7bd9cb82e26d45fd4c54307500c2fbcba8becd8ff58e3',
    'KryptonRS/third_party/gpui/crates/util/src/paths.rs':
        'f7ba910428c32de4eb4c16d05ccfc353e4d8d6d0e520578eaa6aabe7d343b779',
    'KryptonRS/third_party/gpui/crates/util/src/shell.rs':
        '1c2191bf57f4904ad492e2b5ea58448316055c1c4e1f3a85f41c2e594b10519b',
    'KryptonRS/third_party/gpui/crates/util_macros/src/util_macros.rs':
        '99cb495dce08e09edbc06f5b642a23313d21005e737ba0ae8a081b00d1a3e3f5',
}


# The interfaces that ship for each processor.
INTERFACES = {'x64': ('ui.dll', 'ui_legacy.dll'), 'arm64': ('ui.dll',)}


def check_public_content(path, content):
    reviewed = REVIEWED_HOME_PATHS.get(path)
    for label, pattern in PRIVATE_CONTENT.items():
        if pattern.search(content):
            if label == 'local user path' and reviewed == hashlib.sha256(content).hexdigest():
                continue
            raise ValueError(f'{label} in {path}')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def run(*arguments, capture=False):
    result = subprocess.run(list(map(str, arguments)), check=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout if capture else None


def verify(path):
    run('pwsh', '-NoProfile', '-File', ROOT / 'tools/Verify-Download.ps1', '-Path', path)


def sign(path, updater, key=None, hosted_key=None):
    arguments = ['pwsh', '-NoProfile', '-File', updater / 'tools/release-signing.ps1',
                 'sign', '-InputFile', path]
    if hosted_key is not None:
        arguments.append('-ReadKeyFromStdin')
    elif key:
        arguments.extend(('-KeyPath', key))
    subprocess.run(list(map(str, arguments)), check=True, input=hosted_key)
    verify(path)


def source_path(name):
    parts = name.split('/')
    if ('\\' in name or PureWindowsPath(name).drive or
            any(part in ('', '.', '..') for part in parts)):
        raise ValueError(f'Unsafe source path: {name}')
    return PurePosixPath(name)


def excluded_source(relative, *, root):
    parts = tuple(part.casefold() for part in relative.parts)
    return ((root and parts[0] == 'build') or
            any(part in SKIP_DIRS or part.startswith('private-history-backup')
                for part in parts) or
            relative.suffix.lower() in SKIP_SUFFIXES or
            parts[-1] in SKIP_NAMES or parts[-1].startswith('.env'))


def check_source_archive_paths(entries):
    for name in entries:
        if name in ('SOURCE_MANIFEST.json', 'SOURCE_BUILD.md'):
            continue
        path = source_path(name)
        if len(path.parts) < 2 or excluded_source(
                PurePosixPath(*path.parts[1:]), root=True):
            raise ValueError(f'Local-only path in source archive: {name}')


def git_sources(directory, prefix, records, initial=False, upstream=None, expected=None):
    directory = directory.resolve(strict=True)
    if Path(run('git', '-C', directory, 'rev-parse', '--show-toplevel',
                capture=True).decode().strip()).resolve() != directory:
        raise ValueError(f'Expected a Git checkout for {prefix}')
    head = run('git', '-C', directory, 'rev-parse', 'HEAD', capture=True).decode().strip()
    # The distribution takes GPUI from its recorded Git object, with the
    # separately tracked patches. Local builds apply those patches in place.
    gpui = prefix.as_posix() == 'KryptonRS/third_party/gpui' and expected is not None
    status = run('git', '-C', directory, 'status', '--porcelain',
                 '--untracked-files=no', '--ignore-submodules=none', capture=True)
    if prefix.as_posix() == 'KryptonRS':
        status = b'\n'.join(line for line in status.splitlines()
                            if line != b' M third_party/gpui')
    if (status.strip() and not gpui) or (expected and head != expected):
        raise ValueError(f'Source checkout is dirty or differs from its pin: {prefix}')
    records.append({'directory': prefix.as_posix(), 'commit': head})
    entries = run('git', '--no-replace-objects', '-C', directory,
                  'ls-tree', '-r', '-z', head, capture=True)
    for entry in entries.decode('utf-8').split('\0'):
        if not entry:
            continue
        header, name = entry.split('\t', 1)
        mode, kind, oid = header.split()
        relative = source_path(name)
        if excluded_source(relative, root=initial):
            continue
        path = directory / relative
        if kind == 'commit':
            if upstream and relative.as_posix() == 'upstream/helium-windows':
                path = upstream
            yield from git_sources(path, prefix / relative, records, expected=oid)
        elif kind == 'blob' and mode in ('100644', '100755'):
            yield directory, prefix / relative, oid


def committed_sources(sources):
    # Read the object IDs from the committed tree in archive path order.
    ordered = sorted(sources, key=lambda item: item[1].as_posix())
    for checkout, group in groupby(ordered, key=lambda item: item[0]):
        command = ['git', '--no-replace-objects', '-C', str(checkout),
                   'cat-file', '--batch']
        with subprocess.Popen(command, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE) as reader:
            try:
                for _, name, oid in group:
                    reader.stdin.write(oid.encode('ascii') + b'\n')
                    reader.stdin.flush()
                    header = reader.stdout.readline().split()
                    if len(header) != 3 or header[:2] != [oid.encode('ascii'), b'blob']:
                        raise ValueError(f'Missing committed source blob: {name}')
                    size = int(header[2])
                    data = reader.stdout.read(size)
                    if len(data) != size or reader.stdout.read(1) != b'\n':
                        raise ValueError(f'Incomplete committed source blob: {name}')
                    yield name.as_posix(), data
            finally:
                reader.stdin.close()
            if reader.wait():
                raise subprocess.CalledProcessError(reader.returncode, command)


def snapshot(output, browser, ui, rs, updater, version, inputs, upstream=None, windows=None):
    records = []
    sources = list(git_sources(browser, Path('Krypton'), records, initial=True, upstream=upstream))
    sources += list(git_sources(ui, Path('KryptonUI'), records, initial=True))
    sources += list(git_sources(rs, Path('KryptonRS'), records, initial=True))
    sources += list(git_sources(windows or ROOT, Path('KryptonWindows'), records, initial=True))
    sources += list(git_sources(updater, Path('KryptonUpdater'), records, initial=True))
    if not sources:
        raise ValueError('No release sources were found')
    inventory = []
    with zipfile.ZipFile(output, 'x', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        used = set()
        for relative, data in committed_sources(sources):
            if relative in used:
                raise ValueError(f'Duplicate source path: {relative}')
            used.add(relative)
            check_public_content(relative, data)
            inventory.append({'path': relative, 'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)})
            archive.writestr(relative, data)
        archive.writestr('SOURCE_BUILD.md', (
            f'# Krypton {version} source snapshot\n\n'
            'This snapshot includes the Krypton browser, its pinned upstream layers,\n'
            'KryptonRS, KryptonUI, KryptonUpdater and Windows release tooling.\n'
            'See SOURCE_MANIFEST.json for Git revisions and file hashes.\n\n'
            'Extract the project directories side by side. Follow Krypton/README.md\n'
            'and Krypton/build.py for build preparation and dependency retrieval. The pinned\n'
            'upstream configuration records the engine version and download hashes.\n\n'
            'Build KryptonRS and KryptonUI as described in their READMEs, then build the\n'
            'Krypton browser and supply that output directory to KryptonUpdater/tools/build-offline.ps1.\n'
            'The snapshot contains the pinned GPUI source and separate patches under\n'
            'KryptonRS/patches/gpui. The patch checker uses Git metadata. Use the reviewed\n'
            'KryptonRS Git commit in SOURCE_MANIFEST.json, initialize its pinned GPUI\n'
            'submodule, then run `cargo xtask gpui apply` from KryptonRS before building.\n'
            'The updater uses static Poco from vcpkg, and Windows signing uses CNG/DPAPI.\n'
            'Public trust keys are included. Private release keys, installed dependencies,\n'
            'compiled binaries, unrelated reference trees, and browser profiles are excluded.\n\n'
            'Krypton browser licensing is in Krypton/LICENSE and its third-party notices.\n'
            'Interface attributions are in KryptonRS/THIRD_PARTY_NOTICES.md and\n'
            'KryptonUI/THIRD_PARTY_NOTICES.md. Preserve all\n'
            'source-file and upstream copyright/license notices.\n'
        ))
        manifest = {'version': version, 'repositories': records, 'release_inputs': inputs,
                    'files': inventory}
        archive.writestr('SOURCE_MANIFEST.json', json.dumps(manifest, indent=2) + '\n')
    with zipfile.ZipFile(output) as archive:
        check_source_archive_paths(archive.namelist())
        if archive.testzip() is not None:
            raise ValueError('The source archive failed its CRC integrity check')
    return len(inventory)


def signed_dist(dist, processor, ui_dir, protocol):
    """Check one processor's installers and signed update files, ready to copy."""
    plan = json.loads((dist / 'github/release-assets.json').read_text(encoding='utf-8'))
    record = Path(plan['source_package'])
    package = json.loads(record.read_text(encoding='utf-8'))
    version = package['browser_version']
    tag = 'v' + version
    if (plan['repository'] != 'perpetus/krypton-windows' or plan['tag'] != tag or
            re.fullmatch(r'\d+\.\d+\.\d+\.\d+', version) is None):
        raise ValueError('Unexpected release repository, tag, or browser version')
    signed, metadata_files, updates = protocol.read_update_set(dist / 'github', verify, processor)
    if (signed['tag'] != tag or signed['repository'] != plan['repository'] or
            signed['version'] != version or signed['channel'] != 'stable'):
        raise ValueError('Signed metadata does not describe this release')
    if datetime.fromtimestamp(signed['expires'], timezone.utc) <= datetime.now(timezone.utc):
        raise ValueError('The signed update metadata has expired')
    if signed['full']['size'] != package['archive_bytes'] or signed['full']['sha256'] != package['archive_sha256']:
        raise ValueError('The signed update manifest does not match the prepared package')
    update_archive = dist / 'github' / signed['full']['name']
    if update_archive.stat().st_size != signed['full']['size'] or digest(update_archive) != signed['full']['sha256']:
        raise ValueError('Update archive size/hash verification failed')
    runtime = json.loads((record.parent / 'chromium-files.manifest.json').read_text(encoding='utf-8'))
    packaged = {item['path']: item['sha256'] for item in runtime['files']}
    interfaces = {name: packaged[f'{version}/{name}'] for name in INTERFACES[processor]}
    for name, expected in interfaces.items():
        if digest(ui_dir / name) != expected:
            raise ValueError(f'The release package does not contain the current Release {name}')
    marker = record.parent / 'payload/KryptonPackage.manifest'
    verify(marker)
    native_package = configparser.ConfigParser()
    native_package.read(marker, encoding='ascii')
    engine_version = native_package['Package']['EngineVersion']
    if (native_package['Package']['Version'] != version or
            re.fullmatch(r'\d+\.\d+\.\d+\.\d+', engine_version) is None):
        raise ValueError('The native package marker does not match the release version')
    sources = []
    setup_hashes = {}
    for kind in ('offline', 'web'):
        setup = dist / f'KryptonSetup-{version}-{kind}-{processor}.exe'
        verify(setup)
        setup_hashes[kind] = digest(setup)
        checksum = Path(str(setup) + '.sha256')
        if checksum.read_text(encoding='ascii').split()[0] != setup_hashes[kind]:
            raise ValueError(f'The {kind} setup checksum sidecar does not match')
        sources += [setup, Path(str(setup) + '.sig'), checksum]
    expected = list(metadata_files)
    for item in updates:
        name = item['name']
        if Path(name).name != name or Path(name).drive:
            raise ValueError('Release asset names must be plain filenames')
        file = dist / 'github' / name
        if file.stat().st_size != item['size'] or digest(file) != item['sha256']:
            raise ValueError(f'Signed update asset differs from its metadata: {name}')
        expected.append(name)
    if len(set(expected)) != len(expected) or sorted(plan['assets']) != sorted(expected):
        raise ValueError('Update asset list differs from signed metadata')
    sources.extend(dist / 'github' / name for name in expected)
    return {'version': version, 'engine_version': engine_version, 'signed': signed,
            'sources': sources, 'interfaces': interfaces, 'setup_sha256': setup_hashes['offline']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--updater-root', type=Path, default=ROOT.parent / 'KryptonUpdater')
    parser.add_argument('--browser-root', type=Path, default=ROOT.parent / 'Krypton')
    parser.add_argument('--ui-root', type=Path, default=ROOT.parent / 'KryptonUI')
    parser.add_argument('--rs-root', type=Path, default=ROOT.parent / 'KryptonRS')
    parser.add_argument('--ui-dir', type=Path, required=True,
                        help='Runtime directory with both Release interface modules')
    parser.add_argument('--upstream-root', type=Path,
                        help='Pinned upstream checkout when the browser submodule is not populated')
    parser.add_argument('--browser-stage-record', type=Path)
    parser.add_argument('--windows-root', type=Path, help='Reviewed Windows release source checkout')
    parser.add_argument('--updater-source', type=Path, help='Reviewed updater source checkout')
    parser.add_argument('--output-dir', type=Path, help='New directory for all upload assets')
    parser.add_argument('--notes-file', type=Path, help='Reviewed release notes to copy beside upload files')
    key = parser.add_mutually_exclusive_group()
    key.add_argument('--key-path', type=Path)
    key.add_argument('--signing-key-stdin', action='store_true')
    parser.add_argument('--dist-dir', type=Path)
    parser.add_argument('--arm-output', type=Path,
                        help='Output of prepare-arm-assets.py to upload with this release')
    parser.add_argument('--release-type', choices=('prerelease', 'stable'), default='prerelease',
                        help='GitHub release classification; stable is visible to the automatic updater')
    parser.add_argument('--updates-tool', type=Path,
                        help='Local krypton-updates executable for the signed stable channel heads')
    parser.add_argument('--urgency', choices=('security',), help='Mark the signed heads as a security update')
    args = parser.parse_args()
    if args.urgency and not args.updates_tool:
        parser.error('--urgency requires --updates-tool')
    if args.updates_tool and args.release_type != 'stable':
        parser.error('Channel heads are only produced for stable releases')
    hosted_key = None
    if args.signing_key_stdin:
        hosted_key = sys.stdin.buffer.readline(1025)
        if not hosted_key.endswith(b'\n') or len(hosted_key) > 1024 or not hosted_key.strip():
            raise ValueError('Hosted signing key input is missing or invalid')
    updater = args.updater_root.resolve(strict=True)
    dist = args.dist_dir.resolve(strict=True) if args.dist_dir else updater / 'out/dist'
    spec = importlib.util.spec_from_file_location('update_protocol', ROOT / 'tools/update-protocol.py')
    protocol = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(protocol)
    main_set = signed_dist(dist, 'x64', args.ui_dir, protocol)
    version, engine_version, signed, interfaces, setup_hash = (
        main_set[key] for key in ('version', 'engine_version', 'signed', 'interfaces', 'setup_sha256'))
    others = {}
    if args.arm_output:
        arm = args.arm_output.resolve(strict=True)
        others['arm64'] = signed_dist(arm / 'dist', 'arm64', arm / 'work/browser/out/Default', protocol)
    for name, item in others.items():
        if (item['version'], item['engine_version']) != (version, engine_version):
            raise ValueError(f'The {name} files are for another version')
    processors = {name: {'setup_sha256': item['setup_sha256'],
                         'update_sha256': item['signed']['full']['sha256'],
                         'interface_sha256': item['interfaces']} for name, item in others.items()}
    tag = 'v' + version
    directory = args.output_dir or ROOT / 'release-assets' / tag
    directory.mkdir(parents=True, exist_ok=False)
    sources = [path for item in (main_set, *others.values()) for path in item['sources']]
    assets = []
    for source in sources:
        destination = directory / source.name
        shutil.copy2(source, destination)
        if digest(destination) != digest(source):
            raise ValueError('Staged asset copy failed verification')
        assets.append(destination.name)
    if args.updates_tool:
        assets.extend(prepare_heads(
            directory, ('x64', *others), args.updates_tool.resolve(strict=True),
            lambda path: sign(path, updater, args.key_path, hosted_key), args.urgency))
    source = directory / f'KryptonSource-{version}.zip'
    inputs = {'setup_sha256': setup_hash,
              'update_sha256': signed['full']['sha256'],
              'interface_sha256': interfaces}
    if processors:
        inputs['processors'] = processors
    if args.browser_stage_record:
        staging = json.loads(args.browser_stage_record.read_text(encoding='utf-8'))
        if (staging['version'] != version or staging['engine_version'] != engine_version or
                staging['interface_sha256'] != interfaces):
            raise ValueError('The browser staging record does not match this release')
        inputs['browser_staging'] = {
            key: staging[key] for key in ('version', 'base_version', 'engine_version',
                                          'interface_sha256', 'restamped') if key in staging
        }
    source_count = snapshot(source, args.browser_root, args.ui_root, args.rs_root,
                            args.updater_source or updater, version, inputs,
                            args.upstream_root, args.windows_root)
    sign(source, updater, args.key_path, hosted_key)
    assets += [source.name, source.name + '.sig']
    sums = directory / 'SHA256SUMS'
    sums.write_bytes(('\n'.join(f'{digest(directory / name)}  {name}' for name in sorted(assets)) + '\n').encode('ascii'))
    sign(sums, updater, args.key_path, hosted_key)
    assets += [sums.name, sums.name + '.sig']
    notes = f'releases/{tag}.md'
    if args.notes_file:
        note_bytes = args.notes_file.read_bytes()
        check_public_content('release notes', note_bytes)
        notes = 'RELEASE_NOTES.md'
        (directory / notes).write_bytes(note_bytes)
    (directory / 'UPLOAD-ASSETS.txt').write_text('\n'.join(assets) + '\n', encoding='utf-8')
    record = {'repository': signed['repository'], 'tag': tag,
              'prerelease': args.release_type == 'prerelease',
              'version': version, 'engine_version': engine_version, 'assets': assets,
              'notes': notes, 'source_file_count': source_count,
              'interface_sha256': interfaces, 'setup_sha256': setup_hash,
              'update_metadata_expires': datetime.fromtimestamp(signed['expires'], timezone.utc).isoformat()}
    if processors:
        record['processors'] = processors
    (directory / 'release-assets.json').write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(record, indent=2))


if __name__ == '__main__':
    main()
