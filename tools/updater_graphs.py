# Copyright 2026 The Krypton Authors
# Use of this source code is governed by the GPL-3.0 license in LICENSE.
"""Configure and build KryptonUpdater's Release graphs with native Ninja."""

from pathlib import Path
import re
import shutil

from release_common import capture, require, run_logged


def ninja_preflight(graph, *, fresh=False):
    cache = dict(line.split('=', 1) for line in (graph / 'CMakeCache.txt').read_text(
        encoding='utf-8').splitlines() if re.match(r'^[A-Za-z_][^=:]*:[A-Z]+=', line))
    ninja = Path(cache.get('CMAKE_MAKE_PROGRAM:FILEPATH') or
                 cache['CMAKE_MAKE_PROGRAM:UNINITIALIZED']).resolve(strict=True)
    cmake = Path(cache['CMAKE_COMMAND:INTERNAL']).resolve(strict=True)
    require(capture(ninja, '--version') == '1.13.2', 'Expected native Ninja 1.13.2')
    if fresh:
        require(not any((graph / name).exists() for name in ('.ninja_log', '.ninja_deps')),
                f'Unexpected Ninja tracking in newly configured graph {graph}')
    else:
        with (graph / '.ninja_log').open('rb') as log:
            require(log.readline().strip() == b'# ninja log v7', f'Incompatible Ninja tracking in {graph}')
        require((graph / '.ninja_deps').is_file(), f'Missing Ninja dependencies in {graph}')
    require((graph / 'build-Release.ninja').is_file(), f'Missing Release graph in {graph}')
    require(cache.get('KR_BUILD_TESTS:BOOL') == cache.get('KR_ALLOW_UNSIGNED:BOOL') == 'OFF',
            f'Expected tests and unsigned packaging disabled in {graph}')
    return ninja, cmake


def build_installer_targets(updater, graph, release, logs, label, targets, patcher,
                            package=None, *, initialize=False, fresh_settings=()):
    """A new graph is configured from the preset with its folder's name."""
    fresh = not graph.exists()
    if fresh:
        require(initialize, f'Missing updater Release graph: {graph}')
        ninja = Path(shutil.which('ninja') or '').resolve(strict=True)
        cmake = Path(shutil.which('cmake') or '').resolve(strict=True)
        require(capture(ninja, '--version') == '1.13.2', 'Expected native Ninja 1.13.2')
    else:
        ninja, cmake = ninja_preflight(graph)
        shutil.copy2(graph / 'CMakeCache.txt', logs / f'{label}-cache-before.txt')
    settings = [f'-DKR_PRODUCT_VERSION={release}', f'-DKR_ZUCCHINI_EXECUTABLE:FILEPATH={patcher}',
                f'-DKR_REQUIRE_OFFLINE:BOOL={"ON" if package else "OFF"}']
    for option, field in (('PAYLOAD', 'archive'), ('MANIFEST', 'manifest'),
                          ('SIGNATURE', 'manifest_signature')):
        settings.append(f'-DKR_OFFLINE_{option}:FILEPATH={package[field] if package else ""}')
    preset = ()
    if fresh:
        preset = ('--preset', graph.name)
        settings.extend((f'-DCMAKE_MAKE_PROGRAM:FILEPATH={ninja.as_posix()}',
                         '-DKR_BUILD_TESTS:BOOL=OFF', '-DKR_ALLOW_UNSIGNED:BOOL=OFF', *fresh_settings))
    run_logged(logs, f'{label}-configure', cmake, *preset, '-S', updater, '-B', graph, *settings)
    require(ninja_preflight(graph, fresh=fresh)[0] == ninja, 'Ninja changed during configuration')
    command = (ninja, '-C', graph, '-f', 'build-Release.ninja')
    run_logged(logs, f'{label}-plan', *command, '-n', *targets)
    require(ninja_preflight(graph, fresh=fresh)[0] == ninja, 'Ninja changed after the plan')
    log = run_logged(logs, f'{label}-build', *command, *targets)
    require(ninja_preflight(graph)[0] == ninja, 'Ninja changed during the Release build')
    require(not re.search(r'\bwarning(?:\s+[A-Z]+\d+)?:', log.read_text(errors='replace'), re.I),
            f'Review the diagnostics in {log} before packaging')
