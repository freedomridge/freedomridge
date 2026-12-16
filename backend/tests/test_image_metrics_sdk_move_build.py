"""The image metrics job's per-image code is the SDK's (fridge.image_metrics_compute, contract g14b, 5.6), so that a
compute worker installed with pip, which has no `backend`, can compute as the server does. The backend's module
(backend/image_metrics_compute.py) keeps its surface, uses the SDK's code and adds the tests' fault.

What the move keeps: the SDK's module imports and computes with only the SDK's base install (requests, numpy, Pillow,
tqdm) and no `backend`; its functions are process targets under fork, forkserver and spawn; it names no test seam; the
backend's functions answer as the SDK's; and importing the job's module still does not load the SDK."""

import ast
import inspect
import io
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import fridge.image_metrics_compute as sdk
from PIL import Image

import backend.image_metrics_compute as server

ROOT = Path(__file__).resolve().parents[2]

# Run by a Python started with -I (no current folder, no PYTHONPATH on its path), so `backend` cannot be imported.
# Every import that is not the standard library's, the SDK's own or of a package the SDK's base install brings
# (its four dependencies and theirs, no extra) fails as a missing module would.
BASE_INSTALL_ONLY = r"""
import importlib.abc
import importlib.metadata
import importlib.util
import io
import multiprocessing
import pickle
import re
import sys

assert importlib.util.find_spec('backend') is None, 'backend can be imported here'


def distribution(requirement):
    return re.sub(r'[-_.]+', '-', re.match(r'[A-Za-z0-9._-]+', requirement).group()).lower()


installed, todo = set(), ['requests', 'numpy', 'pillow', 'tqdm']
while todo:
    name = todo.pop()
    if name not in installed:
        installed.add(name)
        try:
            todo += [distribution(r) for r in importlib.metadata.requires(name) or [] if 'extra ==' not in r]
        except importlib.metadata.PackageNotFoundError:
            pass
allowed = {'fridge', *sys.stdlib_module_names} | {
    top
    for top, names in importlib.metadata.packages_distributions().items()
    if any(distribution(name) in installed for name in names)
}


class BaseInstallOnly(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.partition('.')[0] in allowed:
            return None
        raise ModuleNotFoundError(f'No module named {name!r} in the base install', name=name)


sys.meta_path.insert(0, BaseInstallOnly())
import fridge.image_metrics_compute as sdk
from PIL import Image

buffer = io.BytesIO()
Image.new('RGB', (8, 6), (200, 40, 90)).save(buffer, 'PNG')
png = buffer.getvalue()
assert sdk.header(png) == ('ok', (8, 6))
status, values = sdk.compute(png)
assert status == 'ok' and len(values) == 8, (status, values)
assert sdk.compute(b'not an image') == ('error', sdk.UNIDENTIFIED)
for function in (sdk.start, sdk.header, sdk.compute, sdk.alone):
    assert pickle.loads(pickle.dumps(function)) is function
for method in ('fork', 'forkserver', 'spawn'):
    context = multiprocessing.get_context(method)
    receiving, sending = context.Pipe(duplex=False)
    process = context.Process(target=sdk.alone, args=(sending, 'compute', png), daemon=True)
    process.start()
    sending.close()
    assert receiving.poll(120), method
    assert receiving.recv() == ('ok', values), method
    process.join(120)
    assert process.exitcode == 0, (method, process.exitcode)
assert 'backend' not in sys.modules
print('computed alone under fork, forkserver and spawn')
"""


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new('RGB', (40, 30), (10, 120, 220)).save(buffer, 'PNG')
    return buffer.getvalue()


def _body(function) -> str:
    """The function's statements without its docstring, as source."""
    definition = ast.parse(textwrap.dedent(inspect.getsource(function))).body[0]
    assert isinstance(definition, ast.FunctionDef)
    statements = definition.body[1:] if ast.get_docstring(definition) is not None else definition.body
    return '\n'.join(ast.unparse(statement) for statement in statements)


def test_the_sdk_module_imports_and_computes_with_its_base_install_alone(tmp_path):
    # One BLAS thread: no computing threads in the process that forks.
    environment = {**os.environ, 'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1'}
    ran = subprocess.run(
        [sys.executable, '-I', '-c', BASE_INSTALL_ONLY],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert ran.returncode == 0, ran.stderr
    assert 'computed alone under fork, forkserver and spawn' in ran.stdout


def test_the_sdk_module_names_no_test_seam():
    assert re.findall(r'(?i)fault|_act_out', Path(sdk.__file__).read_text()) == []


def test_the_backend_answers_as_the_sdk_and_adds_only_the_fault(tmp_path):
    names = ('UNIDENTIFIED', 'UNDECODABLE', 'MISSING', 'REFUSED')
    assert [getattr(server, name) for name in names] == [getattr(sdk, name) for name in names]

    png = _png()
    on_disk = tmp_path / 'image.png'
    on_disk.write_bytes(png)
    for source in (png, png[: len(png) // 2], b'not an image', str(on_disk), str(tmp_path / 'gone.png')):
        assert server.header(source) == sdk.header(source)
        assert server.compute(source) == sdk.compute(source)

    for function in ('compute', 'alone'):
        backend_parameters = list(inspect.signature(getattr(server, function)).parameters)
        assert backend_parameters == [*inspect.signature(getattr(sdk, function)).parameters, 'fault']
    assert _body(server.alone).replace('compute(source, fault)', 'compute(source)') == _body(sdk.alone)


def test_importing_the_job_does_not_load_the_sdk():
    script = "import sys, backend.image_metrics; print(sorted(m for m in sys.modules if m.split('.')[0] == 'fridge'))"
    ran = subprocess.run([sys.executable, '-c', script], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.strip() == '[]'
