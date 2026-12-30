# Copyright 2026 The Krypton Authors
# Use of this source code is governed by the GPL-3.0 license in LICENSE.
"""Small helpers that the release tools share."""

import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = 'perpetus/krypton-windows'


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.pop(0)
    return module


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def save_json(path, data):
    path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def capture(*args):
    return subprocess.check_output([str(arg) for arg in args], encoding='utf-8').strip()


def run_logged(logs, name, *args, cwd=None):
    path = logs / f'{name}.log'
    print(f'{name}: {path}', flush=True)
    with path.open('wb') as log:
        subprocess.run([str(arg) for arg in args], cwd=cwd, stdout=log,
                       stderr=subprocess.STDOUT, check=True)
    return path


def version(text):
    parts = text.split('.')
    require(len(parts) == 4 and all(re.fullmatch(r'0|[1-9][0-9]{0,4}', p)
                                   and int(p) <= 65535 for p in parts),
            'Expected a canonical four-part version')
    return tuple(map(int, parts))
