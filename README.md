# 沪深 300 动态三因子股债金绝对收益策略（`dyn3 + sector_max4`）

本仓库收录《量化交易技术理论与实践》课程项目的策略源码和回测摘要。我们从私募量化多头绝对收益定位出发，以沪深 300 历史时点（Point-in-Time）成分股为股票池，设计并实现了包含选股、配权与跨资产仓位控制的三层量化架构。

---

## 一、策略架构

我们将策略拆解为三个单向串联、职责分离的模块，全部采用纯月频调仓（月末收盘形成信号，次月首个交易日开盘按真实停牌与涨跌停规则执行差额交易）：

1. **第一层（动态三因子选股 + 一级行业上限）**：
   - **EP（价值）**：TTM 归母净利润 / 总市值（仅保留 `PE_TTM > 0` 的有效盈利股）。
   - **低应计（质量）**：$-(\text{NetProfit\_TTM} - \text{OCF\_TTM}) / \text{AvgTotalAssets}$，分母采用本期与上年同期总资产均值，并按财务报表类型 `comp_type`（`1=一般工商业、2=银行、3=保险、4=证券`）分四类独立组内排名。
   - **风险调整动量（趋势）**：$M_{126-21} / (\sigma_{60d}\sqrt{252})$，剔除最近 21 个交易日短期反转并以 60 日年化波动率缩放。
   - **三阶段因子配权**：早期具备完整动量数据的候选股不足 20 只时（`201505–201507`）采用 `50% EP / 50% 低应计 / 0% 动量`；动量满足要求但已完成历史 IC 不足 6 个月时（`201508–201601`）采用 `40% / 40% / 20%` 先验权重；满 6 个月后（`201602` 起），取最近至多 12 个已完成月份的横截面 Rank IC 均值，先设置 `0.05` 截断下限再归一化得到各因子权重。
   - **行业分散约束**：将 91 个子行业映射至 11 个标准中证/GICS 一级行业，按综合得分由高到低选出 20 只股票，任一一级行业最多入选 4 只。
2. **第二层（个股配权）**：
   - 按过去 60 个交易日实现波动率倒数分配 20 只股票的内部权重，并迭代封顶单股上限 `10%`。
3. **第三层（仓位缩放与股债金配置）**：
   - 后台维护始终满仓的前两层影子净值，每月底按近 20 个交易日年化实现波动率计算下月股票总仓位 $C_t = \min(1.0, \max(0.25, 0.15 / \hat{\sigma}_t))$；
   - 降仓腾出的 $1 - C_t$ 资金在同一 22 资产自融资账户中等权配置国债 ETF（`511010.SH`）与黄金 ETF（`518880.SH`）。

---

## 二、目录结构

```text
csi300_dyn3_strategy/
├── run_strategy_pipeline.py          # 全链路顺序复现主入口
├── rebuild_controls.py               # 对照基准持仓离线复算脚本（EP基准与静态对照）
├── project_paths.py                  # 统一模块路径注册
├── requirements.txt                  # Python 依赖清单
│
├── 01_data_and_factors/              # 数据治理与第一层：PIT财报、三因子计算、行业映射与下载工具
├── 02_portfolio_and_backtest/        # 第二/三层与主回测：逆波配权、影子波控、22资产自融资回测引擎
├── 03_evaluation_and_product/        # 横截面OLS归因、配对稳健性检验、产品费率/容量估算与出图
├── 04_live_2026_and_order/           # 2026 年连续影子续算与 2026-12-04 首次模拟建仓核验
├── tests/                            # 7 个核心模块单元测试（42 用例）
│
├── experiments/                      # 应计因子核心模块
└── 项目管理/                         # 数据使用和合成配置
```

---

## 三、环境配置与数据准备

### 1. 安装依赖
```bash
pip install -r requirements.txt
```

### 2. 数据目录说明
公开版仅提供代码与配置。行情、财报、派生面板、历史持仓和图表需自行准备，克隆仓库后无法直接重跑完整回测。请使用有权访问的数据，勿提交个人 Token。

- **沪深 300 历史行情与财报库**：`01_data_and_factors/fundamental_factors.py` 中的 `DEFAULT_DATA_ROOT`（默认 `D:/spyder/data/csi300`）。可使用个人 Tushare Token 运行 `01_data_and_factors/` 下的 `download_csi300_data.py`、`download_t02_data.py` 与 `extend_csi300_history.py` 下载；另需在 `DEFAULT_DATA_ROOT` 上级目录放置 `trade_calendar.csv` 及 2015–2018 退出股桥接行情文件（`open_sh.csv`、`close_sh.csv`、`vol_sh.csv`、`adj_factor_sh.csv`、`is_st_sh.csv`）。
- **国债与黄金 ETF 行情库**：`02_portfolio_and_backtest/run_dyn3_unified.py` 中的 `ETF_ROOT`（默认 `D:/spyder/data/etf_safe_haven`），存放 `511010.SH` 与 `518880.SH` 的 `fund_daily` / `fund_adj` 数据。
- **行业基础信息表**：`01_data_and_factors/sector_mapping.py` 中的 `STOCK_BASIC_PATH`（默认 `D:/spyder/data/csi300_live/meta/stock_basic.csv`），来自 Tushare `stock_basic` 接口。
- **需另行准备的前置与对照数据**：
  - `data_audit/t04b_targets_2015_2025/all_period_eligibility_scores.csv`（历史月度资格与 EP 面板，可由 `01_data_and_factors/run_t04b_targets.py` 生成）；
  - `experiments/momentum_alpha_20261202/targets.csv` 与 `data_audit/planD_unified_20261203/`（独立 EP 基准与静态固定权重对照数据，可通过 `rebuild_controls.py` 核验持仓重建）；
  - `data_live/planD_2026/` 与 `data_live/dyn3_asof_20261204/`（2026 连续续算本地缓存；如需更新增量数据，可运行 `prepare_planD_live_2026.py --download --prompt-token` 与 `run_dyn3_asof_20261204.py`，程序仅在缺失文件时交互式提示输入 Token 且不写入磁盘）。

---

## 四、运行与复现

### 1. 运行流程（准备好上述数据后）
```bash
# 运行完整流程：统一22资产回测 -> 横截面归因 -> 配对稳健性 -> 费率容量 -> 2026建仓核验 -> 出图
python run_strategy_pipeline.py

# 跳过耗时约 3 分钟的 Step 1 全量回测，重跑下游归因、稳健性、费率容量、建仓核验与出图
# （注：归因、容量测算与部分出图仍需读取外部行情目录）
python run_strategy_pipeline.py --skip-backtest
```

### 2. 分项复核命令（前三项需另备相应输入和历史结果）
```bash
# 复算并核验 2026-12-04 首次模拟建仓清单与 12 月逐日净值（误差 4.44e-16）
python 04_live_2026_and_order/verify_dyn3_asof_20261204.py

# 复算绩效指标表、40组504日配对子区间检验与头部赢家集中度诊断
python 03_evaluation_and_product/evaluate_dyn3_lecture09.py

# 离线核验 EP 基准与静态对照持仓重建
python rebuild_controls.py

# 运行单元测试（合成数据用例无需外部目录；RealData 用例需外部行情目录）
python -m unittest discover -s tests
```

---

## 五、核心回测结果（5bp 股票滑点 / 6bp ETF 单边成本）

| 区间 | 策略 | 累计净收益 | 年化收益 (5/10bp) | 日频夏普 (5/10bp) | Sortino | 最大回撤 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| `201505–202512` | `dyn3_bond50_gold50` | `+285.47%` | `13.48% / 12.99%` | `0.876 / 0.849` | `1.254` | `-24.30%` |
| `201601–202512` | `dyn3_bond50_gold50` | `+293.93%` | `14.69% / 14.18%` | `1.001 / 0.971` | `1.450` | `-24.30%` |
| `201901–202512` | `dyn3_bond50_gold50` | **`+229.41%`** | **`18.57% / 18.02%`** | **`1.205 / 1.175`** | **`1.781`** | **`-13.53%`** |
| `201901–202512` | `ep_only`（单因子基准） | `+98.71%` | `10.31% / 10.15%` | `0.670 / 0.662` | `1.015` | `-24.97%` |
| `201901–202512` | 沪深300价格指数 | `+53.50%` | `6.31%` | `0.428` | `0.619` | `-45.60%` |
