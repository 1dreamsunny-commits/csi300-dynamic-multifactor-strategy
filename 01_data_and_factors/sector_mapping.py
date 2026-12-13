"""中证/GICS 一级行业映射（91子行业至11大类）与单行业上限选股模块。"""

from __future__ import annotations


import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

from collections import Counter
from pathlib import Path

from run_t04c_net_backtest import read_csv

STOCK_BASIC_PATH = Path("D:/spyder/data/csi300_live/meta/stock_basic.csv")

SECTOR_GROUPS: dict[str, set[str]] = {
    "金融": {"银行", "保险", "证券", "多元金融"},
    "能源": {"煤炭开采", "焦炭加工", "石油开采", "石油加工"},
    "原材料": {
        "化工原料", "农药化肥", "化纤", "塑料", "橡胶", "染料涂料", "矿物制品",
        "水泥", "玻璃", "其他建材", "普钢", "特种钢", "钢加工", "小金属", "铅锌", "铜", "铝", "黄金",
    },
    "工业": {
        "专用机械", "化工机械", "工程机械", "运输设备", "电气设备", "电器仪表",
        "建筑工程", "装修装饰", "仓储物流", "水运", "港口", "空运", "机场",
        "路桥", "铁路", "航空", "船舶", "环境保护", "综合类", "广告包装",
    },
    "可选消费": {
        "汽车整车", "汽车配件", "家用电器", "家居用品", "服饰", "百货",
        "超市连锁", "电器连锁", "其他商业", "商品城", "旅游景点", "旅游服务", "酒店餐饮", "文教休闲",
    },
    "主要消费": {"白酒", "啤酒", "红黄酒", "软饮料", "乳制品", "食品", "农业综合", "饲料", "日用化工"},
    "医药卫生": {"化学制药", "生物制药", "中成药", "医疗保健", "医药商业"},
    "信息技术": {"半导体", "元器件", "IT设备", "软件服务", "通信设备"},
    "通信服务": {"电信运营", "互联网", "影视音像", "出版业"},
    "公用事业": {"火力发电", "水力发电", "新型电力", "水务", "供气供热"},
    "房地产": {"全国地产", "区域地产", "园区开发"},
}
SUB_TO_SECTOR: dict[str, str] = {sub: sec for sec, subs in SECTOR_GROUPS.items() for sub in subs}


def load_sector_map(path: Path = STOCK_BASIC_PATH) -> dict[str, str]:
    out: dict[str, str] = {}
    for r in read_csv(path):
        ind = r.get("industry", "").strip()
        if ind:
            out[r["ts_code"]] = SUB_TO_SECTOR.get(ind, f"OTHER_{ind}")
    return out


def select_top_n_with_sector_cap(
    rows: list[dict],
    sec_map: dict[str, str],
    top_n: int = 20,
    max_per_sector: int = 4,
) -> list[dict]:
    ordered = sorted(rows, key=lambda r: (-float(r["score"]), r["ts_code"]))
    picked: list[dict] = []
    sec_cnt: Counter[str] = Counter()
    for r in ordered:
        c = r["ts_code"]
        sec = sec_map.get(c, f"MISSING_{c}")
        if sec_cnt[sec] >= max_per_sector:
            continue
        picked.append(r)
        sec_cnt[sec] += 1
        if len(picked) == top_n:
            break
    if len(picked) < top_n:
        seen = {r["ts_code"] for r in picked}
        for r in ordered:
            if r["ts_code"] not in seen:
                picked.append(r)
                if len(picked) == top_n:
                    break
    return picked
