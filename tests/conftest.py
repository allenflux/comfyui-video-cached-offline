import importlib.util
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

@pytest.fixture
def node_module(tmp_path, monkeypatch):
    paths = types.ModuleType('folder_paths')
    for name in ('input', 'output', 'temp'):
        p = tmp_path / name
        p.mkdir()
        setattr(paths, 'get_' + name + '_directory', lambda p=p: str(p))
    monkeypatch.setitem(sys.modules, 'folder_paths', paths)
    package = types.ModuleType('cached_video_test')
    package.__path__ = [str(REPO)]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    spec = importlib.util.spec_from_file_location('cached_video_test.nodes', REPO / 'nodes.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
