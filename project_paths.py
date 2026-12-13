"""项目路径注册模块：将各阶段子目录加入模块搜索路径。"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODULE_DIRS = [
    ROOT,
    ROOT / "01_data_and_factors",
    ROOT / "02_portfolio_and_backtest",
    ROOT / "03_evaluation_and_product",
    ROOT / "04_live_2026_and_order",
    ROOT / "experiments" / "ep50_acc50_full_chain_20261202",
]
for _d in MODULE_DIRS:
    _s = str(_d)
    if _s not in sys.path:
        sys.path.insert(0, _s)
