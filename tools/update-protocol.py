"""Verify the update assets and permanent bridge pointer for a release."""

import hashlib
import json
from pathlib import Path
import re
import tempfile
import time


# Every processor has its own signed update file, full archive and deltas. The
# legacy file belongs to x64 installations from before the per-file updates.
PROCESSORS = ('x64', 'arm64')
LEGACY_METADATA = 'KryptonUpdate-win-x64.json'
REPOSITORY = 'perpetus/krypton-windows'
BRIDGE_VERSION = '0.22.6.3'


def content_metadata(processor):
    return f'KryptonUpdate-v2-win-{processor}.json'


CONTENT_METADATA = content_metadata('x64')


def processors(names):
    """The processors that a list of release files has updates for."""
    return [name for name in PROCESSORS if name == 'x64' or content_metadata(name) in names]


def inputs(directory, processor='x64'):
    name = content_metadata(processor)
    return name if processor != 'x64' or (directory / name).is_file() else LEGACY_METADATA


def identity(update, schema, *, check_freshness=True):
    release = update['version']
    parts = release.split('.')
    if (len(parts) != 4 or any(not re.fullmatch(r'0|[1-9][0-9]{0,4}', part)
                              or int(part) > 65535 for part in parts) or
            (update['schema'], update['repository'], update['tag'], update['channel']) !=
            (schema, REPOSITORY, 'v' + release, 'stable')):
        raise ValueError('Invalid signed update identity')
    now = int(time.time())
    if (not 0 < update['issued'] < update['expires'] or
            (check_freshness and not update['issued'] <= now < update['expires']) or
            not 0 < update['expires'] - update['issued'] <= 90 * 86400 or
            not 0 < update['sequence'] < 2**63):
        raise ValueError('Invalid signed update validity window or sequence')
    return tuple(map(int, parts))


def verify_inventory(manifest, signature, verify):
    if not re.fullmatch('[0-9a-f]{128}', signature):
        raise ValueError('Invalid detached package inventory signature')
    with tempfile.TemporaryDirectory(prefix='krypton-signed-inventory-') as temporary:
        path = Path(temporary) / 'package.manifest.json'
        path.write_bytes(manifest.encode('utf-8'))
        path.with_suffix('.json.sig').write_bytes(bytes.fromhex(signature))
        verify(path)


def read_bridge(directory, primary, version, verify):
    """The refreshed pointer for x64 installations from before the per-file updates."""
    verify(directory / LEGACY_METADATA)
    bridge = json.loads((directory / LEGACY_METADATA).read_bytes())
    verify_inventory(bridge['package_manifest'], bridge['package_signature'], verify)
    if (identity(bridge, 1) > version or bridge['sequence'] >= primary['sequence'] or
            bridge['version'] != BRIDGE_VERSION or
            bridge['full']['name'] != f'KryptonUpdate-bridge-{BRIDGE_VERSION}-win-x64.7z' or
            any(delta['algorithm'] not in ('zucchini', 'msdelta') for delta in bridge['deltas'])):
        raise ValueError('The legacy pointer must reference the original bridge release')
    return bridge


def read_update_set(directory, verify, processor='x64'):
    filename = inputs(directory, processor)
    verify(directory / filename)
    primary = json.loads((directory / filename).read_bytes())
    version = identity(primary, 1 if filename == LEGACY_METADATA else 2)
    # Updates that don't name their processor are for x64, like all from before ARM.
    if primary.get('processor', 'x64') != processor:
        raise ValueError(f'The signed update is not for {processor}: {filename}')
    verify_inventory(primary['package_manifest'], primary['package_signature'], verify)
    metadata = [filename, filename + '.sig']
    release = primary['version']
    if primary['full']['name'] != f'KryptonUpdate-{release}-win-{processor}.7z':
        raise ValueError('Unexpected full update filename')
    assets = [primary['full'], *primary['deltas']]
    if filename == CONTENT_METADATA:
        bridge = read_bridge(directory, primary, version, verify)
        metadata.extend((LEGACY_METADATA, LEGACY_METADATA + '.sig'))
        if release == BRIDGE_VERSION:
            assets.extend((bridge['full'], *bridge['deltas']))
        if release == BRIDGE_VERSION and primary['deltas']:
            raise ValueError('The initial v2 release has no public content delta')
    if filename != LEGACY_METADATA:
        if not re.fullmatch('[0-9a-f]{64}', primary['installed_inventory_sha256']):
            raise ValueError('Missing signed installed inventory identity')
        if bool(primary['deltas']) != ('stored_payload' in primary):
            raise ValueError('The stored inventory must accompany public content deltas')
        if 'stored_payload' in primary:
            stored = primary['stored_payload']
            verify_inventory(stored['manifest'], stored['signature'], verify)
            full_inventory = json.loads(primary['package_manifest'])
            stored_inventory = json.loads(stored['manifest'])
            by_path = lambda inventory: {item['path']: item for item in inventory['files']}
            full_files = by_path(full_inventory)
            stored_files = by_path(stored_inventory)
            if (full_files.keys() != stored_files.keys() or
                    len(full_files) != len(full_inventory['files']) or
                    len(stored_files) != len(stored_inventory['files']) or
                    full_inventory['version'] != stored_inventory['version'] or
                    not re.fullmatch('[0-9a-f]{128}', stored['signature']) or
                    any(full_files[name] != stored_files[name] for name in full_files if name != 'krypton.7z')):
                raise ValueError('The full and stored inventories do not describe the same loose files')
        for delta in primary['deltas']:
            key = delta['base_manifest_sha256']
            if (delta['algorithm'] != 'zucchini-files-v1' or not re.fullmatch('[0-9a-f]{64}', key)
                    or not 0 < delta['unpacked_size'] <= 256 * 1024**2 or
                    not delta['base_files'] or len(delta['base_files']) > 8192 or
                    delta['name'] != f"KryptonUpdate-payload-{delta['base_version']}-{key[:12]}-to-{release}-win-{processor}.delta"):
                raise ValueError('Invalid content delta identity')
    else:
        for delta in primary['deltas']:
            key = delta['base_sha256']
            if (delta['algorithm'] != 'zucchini' or not re.fullmatch('[0-9a-f]{64}', key) or
                    delta['name'] != f"KryptonUpdate-{delta['base_version']}-{key[:12]}-to-{release}-win-x64.delta"):
                raise ValueError('Invalid legacy delta identity')
    names = metadata + [item['name'] for item in assets]
    if len(names) != len(set(names)) or any(not re.fullmatch(r'[A-Za-z0-9_.-]+', name)
                                          or '..' in name for name in names):
        raise ValueError('Unexpected or duplicate signed update asset name')
    return primary, metadata, assets


def check_delta_base(base, update):
    if not update['deltas']:
        return
    key = 'base_manifest_sha256' if update['schema'] == 2 else 'base_sha256'
    expected = (hashlib.sha256(base['package_manifest'].encode('utf-8')).hexdigest()
                if update['schema'] == 2 else base['full']['sha256'])
    if (not any(delta['base_version'] == base['version'] and delta[key] == expected
                for delta in update['deltas']) or
            any(delta['base_version'] == base['version'] and delta[key] != expected
                for delta in update['deltas'])):
        raise ValueError('The update provides no delta for the current published stable package')


def plan_updates(base_dir, release, without_delta, verify, digest, parse_version):
    base, base_metadata, _ = read_update_set(base_dir, verify)
    if parse_version(release) <= parse_version(base['version']):
        raise ValueError('Target must be newer than the signed base')
    old = base_dir / base['full']['name']
    if old.stat().st_size != base['full']['size'] or digest(old) != base['full']['sha256']:
        raise ValueError('Local package does not match the signed base')
    assets = [{'name': f'KryptonUpdate-{release}-win-x64.7z'}]
    bridge_release = release == BRIDGE_VERSION
    if bridge_release:
        assets.append({'name': f'KryptonUpdate-bridge-{release}-win-x64.7z'})
    if not without_delta:
        if not bridge_release:
            key = hashlib.sha256(base['package_manifest'].encode('utf-8')).hexdigest()[:12]
            assets.append({'name': f"KryptonUpdate-payload-{base['version']}-{key}-to-{release}-win-x64.delta"})
        if bridge_release:
            key = base['full']['sha256'][:12]
            assets.append({'name': f"KryptonUpdate-bridge-{base['version']}-{key}-to-{release}-win-x64.delta"})
    metadata = [CONTENT_METADATA, CONTENT_METADATA + '.sig', LEGACY_METADATA, LEGACY_METADATA + '.sig']
    record = {'version': release, 'base_version': base['version'],
              'base_archive_sha256': base['full']['sha256'], 'base_metadata': base_metadata,
              'bridge_release': bridge_release, 'automatic_downloads': 2}
    return record, metadata, assets


def check_bridge_continuity(previous, current):
    if current['sequence'] <= previous['sequence']:
        raise ValueError('The permanent bridge sequence did not advance')
    freshness = {'issued', 'expires', 'sequence'}
    if ({key: value for key, value in current.items() if key not in freshness} !=
            {key: value for key, value in previous.items() if key not in freshness}):
        raise ValueError('The refreshed pointer changed the original bridge payload or signature')
