"""长期记忆 AI 伙伴：本地记忆核心 + 可替换的模型与身体。"""

import os
from importlib.metadata import PackageNotFoundError, version

# 避免 Windows 下 numpy 自带的 OpenBLAS 按逻辑核数预提交 ~700MB 私有内存
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

try:
    __version__ = version("companion")
except PackageNotFoundError:
    __version__ = "0.0.0"
