#!/usr/bin/env python3
# Copyright 2026 The Krypton Authors
# Use of this source code is governed by the GPL-3.0 license in LICENSE.
"""Check a release's interface, and collect the finished build for its installer.

  check            before compiling: the interface runtime is complete and comes
                   from the expected revision
  collect          after compiling: copy the distribution, with a record of its
                   sources
  collect-browser  the same for a browser that gets its interface from another
                   build, as on ARM

The build itself is Krypton's .github/actions/build-stage. KRYPTON_SOURCE_ROOT
names the Krypton checkout it ran in.
"""

import argparse
import configparser
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(os.environ['KRYPTON_SOURCE_ROOT']).resolve()
sys.path.insert(0, str(ROOT / 'tools'))
from krypton import layout, ui_runtime

BROWSER_PROGRAMS = ('krypton.exe', 'krypton.dll', 'setup.exe', 'KryptonPatch.exe')
PROGRAMS = ('krypton.exe', 'krypton.dll', 'chromedriver.exe', 'setup.exe', 'mini_installer.exe',
            'zucchini.exe', 'KryptonPatch.exe', 'KryptonDeltaGenerator.exe')


def check_runtime(runtime, ui_commit):
    """Return the revision of the default interface."""
    ui_runtime.verify_manifest(runtime, layout.KRYPTON_UI_ABI)
    info = json.loads((runtime / 'build-info.json').read_text(encoding='utf-8'))
    if info.get('repository') != 'perpetus/KryptonUI' or info.get('commit') != ui_commit:
        raise ValueError('UI runtime source revision differs from the upstream job output')
    rs_commit = info.get('rs_commit', '')
    if not re.fullmatch(r'[0-9a-f]{40}', rs_commit):
        raise ValueError('The default interface runtime must record its source revision')
    return rs_commit


def collect_files(output, destination, programs, runtime_files, report):
    """Keep Chromium's distribution layout for downstream installer packaging."""
    destination.mkdir(parents=True, exist_ok=False)
    rules_file = layout.SOURCE_TREE / 'chrome/installer/mini_installer/chrome.release'
    rules = configparser.ConfigParser(interpolation=None, strict=False)
    rules.optionxform = str
    rules.read(rules_file, encoding='utf-8')
    if not rules.sections():
        raise ValueError('Missing Chromium distribution manifest')
    selected = set()
    for section in rules.sections():
        for pattern in rules[section]:
            if pattern.lower().endswith(('.pdb', '.lib', '.exp', '.obj')):
                continue
            selected.update(path for path in output.glob(pattern.replace('\\', '/')) if path.is_file())
    # Local dependency closure, native setup, driver, and the static patch helper.
    selected.update(output.glob('*.dll'))
    selected.update(output / name for name in programs)
    selected.update(output / relative for relative in runtime_files)
    for component in ('krypton_bergamot', 'krypton_moonshine', 'krypton_onnxruntime'):
        notices = layout.SOURCE_TREE / 'third_party' / component
        for pattern in ('LICENSE', 'README.chromium', 'ThirdPartyNotices.txt',
                        'Privacy.md', 'notices/*/LICENSE', 'notices/*/README.chromium'):
            selected.update(path for path in notices.glob(pattern) if path.is_file())
    # The installer adds these when the distribution has no extensions of its own.
    extensions = layout.SOURCE_TREE / (
        'chrome/browser/extensions/default_extensions/external_extensions.json')
    if extensions.is_file():
        selected.add(extensions)
    selected.add(rules_file)
    selected.add(layout.SOURCE_TREE / 'LICENSE')
    files = {}
    for path in sorted(selected):
        relative = path.relative_to(layout.SOURCE_TREE)
        if not path.is_file() or path.is_symlink():
            raise ValueError(f'Missing or linked distribution input: {relative}')
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        files[relative.as_posix()] = hashlib.sha256(target.read_bytes()).hexdigest()
    report['files'] = files
    (destination / 'browser-build.json').write_text(
        json.dumps(report, indent=2) + '\n', encoding='utf-8')


def finished_output(programs):
    output = layout.SOURCE_TREE / 'out/Default'
    for name in programs:
        path = output / name
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f'Missing production output: {path}')
    return output


def source_record():
    return {
        'repository': 'perpetus/Krypton',
        'commit': subprocess.run(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'],
                                 check=True, capture_output=True, text=True).stdout.strip(),
        'chromium_version': layout.chromium_version(),
        'product_version': layout.KRYPTON_VERSION.read_text(encoding='utf-8').strip(),
        'ninja': '1.13.2',
        'run_id': os.environ['GITHUB_RUN_ID'],
        'run_repository': os.environ['GITHUB_REPOSITORY'],
    }


def collect_browser(payload):
    collect_files(finished_output(BROWSER_PROGRAMS), payload, BROWSER_PROGRAMS, (), source_record())


def collect(runtime, payload, ui_commit):
    rs_commit = check_runtime(runtime, ui_commit)
    output = finished_output(PROGRAMS)
    for relative, digest in ui_runtime.verify_runtime(runtime).items():
        if hashlib.sha256((output / relative).read_bytes()).hexdigest() != digest:
            raise ValueError(f'Output runtime differs from the UI build: {relative}')
    collect_files(output, payload, PROGRAMS, ui_runtime.RUNTIME_FILES, {
        **source_record(),
        'ui_commit': ui_commit,
        'rs_commit': rs_commit,
        'runtime': ui_runtime.verify_runtime(output),
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('check', 'collect', 'collect-browser'))
    parser.add_argument('--runtime', type=Path)
    parser.add_argument('--ui-commit')
    parser.add_argument('--payload', type=Path, help='new folder for the collected files')
    args = parser.parse_args()
    if args.command != 'check' and not args.payload:
        parser.error(f'{args.command} needs --payload')
    if args.command != 'collect-browser' and not (args.runtime and args.ui_commit):
        parser.error(f'{args.command} needs --runtime and --ui-commit')
    if args.command == 'check':
        check_runtime(args.runtime.resolve(), args.ui_commit)
    elif args.command == 'collect-browser':
        collect_browser(args.payload.resolve())
    else:
        collect(args.runtime.resolve(), args.payload.resolve(), args.ui_commit)


if __name__ == '__main__':
    sys.exit(main())
