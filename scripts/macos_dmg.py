"""Prepare the pinned Finder layout tools for the macOS packagers."""
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import sys

import fetch as F


def prepare_dmg_tools(root, browser, python_variable):
    scripts = browser / 'Scripts/macos'
    check = ['bash', str(scripts / 'mac-dmg.sh'), 'check']
    if os.environ.get(python_variable):
        F.run(check, browser)
        return

    requirements = scripts / 'mac-dmg-requirements.txt'
    cache_key = f'py310plus-{sha256(requirements.read_bytes()).hexdigest()}'
    cache = root / '.tools/macos/dmg-tools' / cache_key
    legacy = root / '.tools/panda/dmg-tools' / cache_key
    for python in (browser / 'dist/macos/dmg-tools/bin/python3', cache / 'bin/python3', legacy / 'bin/python3'):
        if not python.is_file():
            continue
        env = {**os.environ, python_variable: str(python)}
        if subprocess.run(check, cwd=browser, env=env, capture_output=True).returncode == 0:
            os.environ[python_variable] = str(python)
            return

    candidates = [sys.executable]
    for version in ('3.12', '3.13', '3.11', '3.10', '3.14'):
        name = f'python{version}'
        candidates.append(shutil.which(name) or str(Path.home() / '.local/bin' / name))
    for executable in candidates:
        if Path(executable).is_file() and subprocess.run([executable, '-c',
                'import sys; sys.exit(sys.version_info < (3, 10))']).returncode == 0:
            F.run([executable, '-m', 'venv', cache])
            python = cache / 'bin/python3'
            F.run([python, '-m', 'pip', 'install', '--disable-pip-version-check', '-r', requirements])
            os.environ[python_variable] = str(python)
            F.run(check, browser)
            return
    F.err(f'DMG 工具需要 Python 3.10+，也可通过 {python_variable} 选择已准备的环境')
