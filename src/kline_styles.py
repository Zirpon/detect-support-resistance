"""单品种 K 线图样式方案库。

一份定义同时服务三方：
  1. 设计对比页 /design-gallery/kline2 —— 渲染 20 种方案缩略图
  2. 主页单品种图表 —— 读取当前选中的方案并套用
  3. 指标工作台 K 线图 —— 同上

方案标识用 'k<编号>'（如 k15），与设计页编号一一对应。
"""
from __future__ import annotations

# 每个方案的关键视觉参数：
#   bars        : 默认显示的 K 线根数（越小越稀疏、越易定位）
#   bar         : K 线形态 candle|thin|line|heikin|bar
#   spike       : 十字线粗细（0=无 0.4=极细 0.8=细 1.4=标准 2.4=粗）
#   spikeColor  : 十字线颜色
#   panel       : 浮动数据面板位置 left-top|right-top|bottom-left|bottom-right
#   hl          : 是否高亮当前 K 线竖带
#   grid        : 是否显示网格线
#   ma          : 是否叠加 MA20/MA60
#   theme       : light|ink|dark
#   sub         : 是否显示副图（成交量 / KDJ）
#   desc        : 方案说明
STYLES: dict[str, dict] = {
    "k1":  dict(n=1,  t="默认基准 · 标准十字线", bars=250, bar="candle", spike=1.4,
                spikeColor="rgba(72,95,130,.75)", panel="left-top", hl=False,
                grid=True, ma=True, theme="light", sub=True,
                desc="对照组：250 根标准十字线，作为其余方案的比较基准。"),
    "k2":  dict(n=2,  t="稀疏优先 · 120 根", bars=120, bar="candle", spike=0.8,
                spikeColor="rgba(72,95,130,.6)", panel="left-top", hl=True,
                grid=True, ma=True, theme="light", sub=True,
                desc="只显示 120 根，单根 K 线宽度翻倍，鼠标最容易命中。"),
    "k3":  dict(n=3,  t="极稀疏 · 60 根", bars=60, bar="candle", spike=0.8,
                spikeColor="rgba(72,95,130,.6)", panel="left-top", hl=True,
                grid=True, ma=False, theme="light", sub=True,
                desc="只看 60 根，适合判断中期结构，几乎不会拥挤。"),
    "k4":  dict(n=4,  t="超稀疏 · 40 根", bars=40, bar="candle", spike=0.6,
                spikeColor="rgba(72,95,130,.55)", panel="left-top", hl=True,
                grid=True, ma=False, theme="light", sub=True,
                desc="40 根的极简视图，每根 K 线都清晰可辨。"),
    "k5":  dict(n=5,  t="极细十字线 · 无残影", bars=180, bar="candle", spike=0.4,
                spikeColor="rgba(72,95,130,.5)", panel="left-top", hl=True,
                grid=True, ma=True, theme="light", sub=True,
                desc="0.4px 十字线 + 竖向高亮带，密集区也完全不遮挡 K 线。"),
    "k6":  dict(n=6,  t="细线 + 高亮带", bars=180, bar="candle", spike=0.6,
                spikeColor="rgba(72,95,130,.55)", panel="left-top", hl=True,
                grid=True, ma=True, theme="light", sub=True,
                desc="0.6px 十字线配合当前 K 线竖带高亮，定位当天最直观。"),
    "k7":  dict(n=7,  t="细线 · 无高亮带", bars=180, bar="candle", spike=0.6,
                spikeColor="rgba(72,95,130,.55)", panel="left-top", hl=False,
                grid=True, ma=True, theme="light", sub=True,
                desc="只保留极细十字线，不画高亮带，视觉最干净。"),
    "k8":  dict(n=8,  t="无网格 · 极简线条", bars=180, bar="thin", spike=0.6,
                spikeColor="rgba(72,95,130,.55)", panel="left-top", hl=True,
                grid=False, ma=True, theme="light", sub=True,
                desc="去掉网格线并改用细边框 K 线，画面纯净度最高。"),
    "k9":  dict(n=9,  t="收盘价折线", bars=180, bar="line", spike=0.6,
                spikeColor="rgba(72,95,130,.55)", panel="left-top", hl=True,
                grid=True, ma=True, theme="light", sub=True,
                desc="用收盘价折线替代蜡烛，去掉影线噪音，趋势结构最清楚。"),
    "k10": dict(n=10, t="Heikin-Ashi 均值 K 线", bars=180, bar="heikin", spike=0.6,
                spikeColor="rgba(72,95,130,.55)", panel="left-top", hl=True,
                grid=True, ma=False, theme="light", sub=True,
                desc="均值 K 线实体平滑连续，转折点突出，适合找买卖点。"),
    "k11": dict(n=11, t="墨白研报 · 细十字线", bars=180, bar="candle", spike=0.6,
                spikeColor="rgba(107,103,90,.55)", panel="left-top", hl=True,
                grid=True, ma=True, theme="ink", sub=True,
                desc="米白暖调研报配色 + 极细十字线，长时间阅读不刺眼。"),
    "k12": dict(n=12, t="暗夜交易台 · 细十字线", bars=180, bar="candle", spike=0.6,
                spikeColor="rgba(235,238,245,.4)", panel="left-top", hl=True,
                grid=True, ma=True, theme="dark", sub=True,
                desc="深色配色 + 极细十字线，盯盘时降低眩光与视觉干扰。"),
    "k13": dict(n=13, t="面板右置 · 不遮 K 线", bars=180, bar="candle", spike=0.6,
                spikeColor="rgba(72,95,130,.55)", panel="right-top", hl=True,
                grid=True, ma=True, theme="light", sub=True,
                desc="读数面板移到右上，不遮挡左侧最新一根 K 线。"),
    "k14": dict(n=14, t="面板底部 · 横条式", bars=180, bar="candle", spike=0.6,
                spikeColor="rgba(72,95,130,.55)", panel="bottom-left", hl=True,
                grid=True, ma=True, theme="light", sub=True,
                desc="面板贴底横排，任何 K 线都不被遮挡，适合宽屏。"),
    "k15": dict(n=15, t="极细十字线 · 精准定位", bars=180, bar="candle", spike=0.6,
                spikeColor="rgba(72,95,130,.55)", panel="left-top", hl=True,
                grid=True, ma=True, theme="light", sub=True,
                desc="1px 级极细十字线 + 高亮带 + 精确二分定位，密集区也能锁定当天。"),
    "k16": dict(n=16, t="自适应密度 · 智能根数", bars="auto", bar="candle", spike=0.6,
                spikeColor="rgba(72,95,130,.55)", panel="left-top", hl=True,
                grid=True, ma=True, theme="light", sub=True,
                desc="按图表宽度自动决定显示根数：越宽显示越少，保证单根宽度恒定。"),
    "k17": dict(n=17, t="加粗十字线 · 强定位", bars=180, bar="candle", spike=2.4,
                spikeColor="rgba(37,99,235,.5)", panel="left-top", hl=True,
                grid=True, ma=True, theme="light", sub=True,
                desc="2.4px 粗十字线 + 半透明色块，适合投影或远距离看屏。"),
    "k18": dict(n=18, t="无副图 · 纯价格", bars=180, bar="candle", spike=0.6,
                spikeColor="rgba(72,95,130,.55)", panel="left-top", hl=True,
                grid=True, ma=True, theme="light", sub=False,
                desc="去掉成交量与指标副图，纵向空间全给价格，K 线最大最清楚。"),
    "k19": dict(n=19, t="悬停压暗 · 聚焦单根", bars=180, bar="candle", spike=0.8,
                spikeColor="rgba(72,95,130,.6)", panel="left-top", hl=True,
                grid=True, ma=True, theme="dark", sub=True,
                desc="悬停时其余 K 线整体压暗，视觉焦点唯一，密集区极易分辨。"),
    "k20": dict(n=20, t="综合最优 · 研报终端", bars="auto", bar="candle", spike=0.6,
                spikeColor="rgba(72,95,130,.55)", panel="left-top", hl=True,
                grid=True, ma=True, theme="light", sub=True,
                desc="自适应密度 + 极细十字线 + 高亮带 + MA20/60 + KDJ 副图 + 左侧完整读数。"),
}

DEFAULT_STYLE = "k20"


def get_style(sid: str | None) -> dict:
    """取样式定义；未知标识回落到默认方案。"""
    sid = (sid or "").strip()
    st = STYLES.get(sid)
    if st is None:
        st = STYLES[DEFAULT_STYLE]
    out = dict(st)
    out["id"] = sid if sid in STYLES else DEFAULT_STYLE
    return out


def list_styles() -> list[dict]:
    return [dict(v, id=k) for k, v in sorted(STYLES.items(), key=lambda kv: kv[1]["n"])]
