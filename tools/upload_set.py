# Copyright 2026 The Krypton Authors
# Use of this source code is governed by the GPL-3.0 license in LICENSE.
"""Check a complete folder of signed release files."""

import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile

from release_common import REPOSITORY, ROOT, capture, load_module, read_json, require
from channel_heads import head_name, verify_head

stage = load_module('stage_release', ROOT / 'tools/stage-release.py')
stamp = load_module('prepare_ui_release', ROOT / 'tools/prepare-ui-release.py')
protocol = load_module('update_protocol', ROOT / 'tools/update-protocol.py')
digest = stage.digest


def installer_names(release, processor):
    return [f'KryptonSetup-{release}-{kind}-{processor}.exe' for kind in ('offline', 'web')]


def asset_names(release, sets):
    """All uploads of a release, from the metadata and update files of each processor."""
    names = ['SHA256SUMS', 'SHA256SUMS.sig',
             f'KryptonSource-{release}.zip', f'KryptonSource-{release}.zip.sig']
    for processor, (metadata, updates) in sets.items():
        names.extend((*metadata, *(item['name'] for item in updates)))
        for name in installer_names(release, processor):
            names.extend((name, name + '.sha256', name + '.sig'))
    require(all(Path(name).name == name and not Path(name).drive and name not in ('.', '..')
                for name in names) and len(set(names)) == len(names), 'Unsafe or duplicate release filenames')
    return set(names)


def verify_payload_setup(archive, release):
    with tempfile.TemporaryDirectory(prefix='krypton-setup-version-') as folder:
        subprocess.run(['7z', 'e', str(archive), 'setup.exe', f'-o{folder}', '-y'],
                       check=True, stdout=subprocess.DEVNULL)
        setup = Path(folder) / 'setup.exe'
        require(stamp.file_versions(setup)[0] == release,
                f'Packaged setup.exe must carry file version {release}')


def read_update_sets(directory):
    """The signed update of every processor in a folder of release files."""
    names = {path.name for path in directory.iterdir()}
    return {processor: protocol.read_update_set(directory, stage.verify, processor)
            for processor in protocol.processors(names)}


def verify_upload_set(directory):
    """Return the signed update of every processor after checking the whole folder."""
    sets = read_update_sets(directory)
    signed = {processor: update for processor, (update, _, _) in sets.items()}
    update = signed['x64']
    release = update['version']
    require(all(item['version'] == release for item in signed.values()),
            'Every processor must get the same version')
    updates = [item for _, _, assets in sets.values() for item in assets]
    expected = asset_names(release, {name: files for name, (_, *files) in sets.items()})
    plan = read_json(directory / 'release-assets.json')
    heads = {processor for processor in signed if head_name(processor) in plan['assets']}
    require(not heads or heads == signed.keys(), 'Signed heads must cover every processor')
    for processor in heads:
        verify_head(directory, processor, stage.verify)
        expected.add(head_name(processor))
    upload = (directory / 'UPLOAD-ASSETS.txt').read_text(encoding='utf-8-sig').splitlines()
    require(len(upload) == len(expected) and set(upload) == expected and upload == plan['assets'],
            'Release plan and upload list must match the complete signed asset set')
    require((plan['tag'], plan['version'], plan['repository'], plan['prerelease']) ==
            (update['tag'], release, REPOSITORY, False), 'Release plan does not describe the signed stable update')
    sums = directory / 'SHA256SUMS'
    stage.verify(sums)
    checksums = {}
    for line in sums.read_text(encoding='ascii').splitlines():
        hash_value, name = line.split('  ', 1)
        require(name not in checksums and re.fullmatch('[0-9a-f]{64}', hash_value),
                'Invalid or duplicate checksum entry')
        checksums[name] = hash_value
    require(set(checksums) == expected - {'SHA256SUMS', 'SHA256SUMS.sig'},
            'Signed checksums must cover every other upload')
    for name, hash_value in checksums.items():
        require(digest(directory / name) == hash_value, f'Checksum mismatch: {name}')
    for item in updates:
        require(checksums[item['name']] == item['sha256']
                and (directory / item['name']).stat().st_size == item['size'],
                f"Update differs from its signed metadata: {item['name']}")
    for item in updates:
        if item['name'].endswith('.7z'):
            verify_payload_setup(directory / item['name'], release)
    for name in (name for processor in sets for name in installer_names(release, processor)):
        stage.verify(directory / name)
        require((directory / (name + '.sha256')).read_text(encoding='ascii').split() ==
                [checksums[name], name], f'Bad installer checksum sidecar: {name}')
        require(stamp.file_versions(directory / name)[0] == release, f'Wrong installer version: {name}')

    source = directory / f'KryptonSource-{release}.zip'
    stage.verify(source)
    with zipfile.ZipFile(source) as archive:
        manifest = json.loads(archive.read('SOURCE_MANIFEST.json'))
        require(manifest['version'] == release and
                manifest['release_inputs']['update_sha256'] == update['full']['sha256'] and
                {name: item['update_sha256']
                 for name, item in manifest['release_inputs'].get('processors', {}).items()} ==
                {name: item['full']['sha256'] for name, item in signed.items() if name != 'x64'},
                'Source snapshot does not correspond to the update')
        files = manifest['files']
        names = {item['path'] for item in files}
        entries = archive.namelist()
        stage.check_source_archive_paths(entries)
        require(len(names) == len(files) and len(entries) == len(set(entries))
                and set(entries) == names | {'SOURCE_MANIFEST.json', 'SOURCE_BUILD.md'},
                'Source archive differs from its inventory')
        for item in files:
            path = item['path']
            data = archive.read(path)
            require(len(data) == item['size'] and hashlib.sha256(data).hexdigest() == item['sha256'],
                    f'Source inventory mismatch: {path}')
            stage.check_public_content(path, data)
        for name in ('SOURCE_MANIFEST.json', 'SOURCE_BUILD.md'):
            stage.check_public_content(name, archive.read(name))
    notes = directory / 'RELEASE_NOTES.md'
    if notes.is_file():
        stage.check_public_content('release notes', notes.read_bytes())
    print(f'Verified {len(expected)} upload files for {release}; GitHub adds two source archives.')
    return signed


def verify_public_revisions(directory, release, windows_head):
    source = directory / f'KryptonSource-{release}.zip'
    with zipfile.ZipFile(source) as archive:
        manifest = json.loads(archive.read('SOURCE_MANIFEST.json'))
    revisions = manifest['release_inputs'].get('public_source_commits')
    if revisions is None:
        revisions = {item['directory']: item['commit'] for item in manifest['repositories']}
    for repository in ('Krypton', 'KryptonUI', 'KryptonUpdater', 'KryptonWindows', 'KryptonRS'):
        sha = revisions[repository]
        require(re.fullmatch(r'[0-9a-f]{40}', sha), f'Invalid source pin for {repository}')
        if repository == 'KryptonWindows':
            require(sha == windows_head, 'The source archive Windows revision differs from the tag target')
        else:
            result = json.loads(capture('gh', 'api', f'repos/perpetus/{repository}/compare/{sha}...main'))
            require(result['status'] in ('ahead', 'identical'),
                    f'{repository} source revision is outside the reviewed public main history')
