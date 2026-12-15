"""``app.plugins.embymissingsubscribe`` 垫片：把仓库里的插件包按**包**导入。"""

import importlib.util
import sys
from pathlib import Path

# 仓库根 = tests/stub/app/plugins/embymissingsubscribe.py → 上溯五级
_REPO_ROOT = Path(__file__).resolve().parents[4]
_PLUGIN_DIR = _REPO_ROOT / "plugins.v3" / "embymissingsubscribe"

if not _PLUGIN_DIR.is_dir():
    raise RuntimeError(f"找不到插件源码目录：{_PLUGIN_DIR}")

_spec = importlib.util.spec_from_file_location(
    __name__,
    _PLUGIN_DIR / "__init__.py",
    submodule_search_locations=[str(_PLUGIN_DIR)],
)
_module = importlib.util.module_from_spec(_spec)
sys.modules[__name__] = _module
_spec.loader.exec_module(_module)
