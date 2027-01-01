#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""中国流感监测周报爬虫

自动发现官方最新一期周报 → 下载 PDF → 解析成结构化数据 → 追加到 index.html 的 WEEKS 数组。

用法：
    python flu_report.py                       # 抓取最新一期，有新内容则写入 index.html
    python flu_report.py --check               # 只检查是否有新一期（不下载、不写入）
    python flu_report.py --pdf x.pdf --dry-run # 解析本地 PDF 并打印 JSON（不写文件）

任何关键字段取不到都会中止写入，绝不编造数据。
"""

import argparse
import base64
import datetime
import json
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML = BASE_DIR / "index.html"
REPORTS_DIR = BASE_DIR / "reports"

LIST_URL = "https://ivdc.chinacdc.cn/cnic/zyzx/lgzb/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TIMEOUT = 60

REGION_ORDER = ["西南地区", "西北地区", "华东地区", "东北地区", "华北地区", "华南地区", "华中地区"]


class ParseError(Exception):
    pass


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------

def despace(s):
    return re.sub(r"\s+", "", s or "")


def http_get(url, referer=None, retries=3, timeout=TIMEOUT):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Referer": referer or url,
                "Accept": "*/*",
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001 - 网络层统一重试
            last = exc
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("下载失败：%s（%s）" % (url, last))


def parse_int(cell):
    m = re.search(r"\d+", despace(cell or ""))
    if not m:
        raise ParseError("表格单元格无数值：%r" % (cell,))
    return int(m.group(0))


def jsnum(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    return json.dumps(str(v), ensure_ascii=False)


def jstr(s):
    return json.dumps(s, ensure_ascii=False)


def range_label(d1, d2, keep_year_always=False):
    head = "%d年%d月%d日 — " % (d1.year, d1.month, d1.day)
    if keep_year_always or d2.year != d1.year:
        return head + "%d年%d月%d日" % (d2.year, d2.month, d2.day)
    return head + "%d月%d日" % (d2.month, d2.day)


def week_label(d):
    return "第%d周" % d.isocalendar()[1]


# --------------------------------------------------------------------------
# 发现最新一期
# --------------------------------------------------------------------------

def discover_latest():
    """返回最新一期周报的元信息（不下载 PDF）。"""
    listing = http_get(LIST_URL).decode("utf-8", "replace")
    items = re.findall(r'href="(\./\d{6}/t\d{8,}_\d+\.htm)"[^>]*>\s*([^<]*?)\s*</a>', listing)
    if not items:
        raise ParseError("列表页未找到周报详情链接：%s" % LIST_URL)
    href, label = items[0]
    detail_url = urllib.parse.urljoin(LIST_URL, href)

    detail = http_get(detail_url, LIST_URL).decode("utf-8", "replace")
    m = re.search(r'<h[23][^>]*>\s*(\d{4})\s*第\s*(\d{1,2})\s*周\s*</h[23]>', detail)
    if m:
        year, week = int(m.group(1)), int(m.group(2))
    else:
        m = re.search(r"(\d{4})\s*第\s*(\d{1,2})\s*周", label or "")
        if not m:
            raise ParseError("详情页未找到周次标题（%s）" % detail_url)
        year, week = int(m.group(1)), int(m.group(2))

    pub = re.search(r"发布时间[：:]\s*(\d{4})-(\d{2})-(\d{2})", detail)
    web_published = (datetime.date(int(pub.group(1)), int(pub.group(2)), int(pub.group(3)))
                     if pub else None)

    pdf = re.search(r'href="([^"]*P\d+\.pdf)"[^>]*>([^<]*)</a>', detail)
    if not pdf:
        pdf = re.search(r'href="([^"]*\.pdf)"', detail)
        if not pdf:
            raise ParseError("详情页未找到 PDF 链接（%s）" % detail_url)
        pdf_href, pdf_name = pdf.group(1), ""
    else:
        pdf_href, pdf_name = pdf.group(1), (pdf.group(2) or "").strip()

    issue = None
    mi = re.search(r"第\s*(\d+)\s*期", pdf_name)
    if mi:
        issue = int(mi.group(1))

    return {
        "year": year,
        "week": week,
        "issue": issue,
        "pdf_name": pdf_name,
        "pdf_url": urllib.parse.urljoin(detail_url, pdf_href),
        "detail_url": detail_url,
        "web_published": web_published,
    }


# --------------------------------------------------------------------------
# PDF 解析
# --------------------------------------------------------------------------

def page_index(flat_pages, needle, prefer):
    if 0 <= prefer < len(flat_pages) and needle in flat_pages[prefer]:
        return prefer
    for i, text in enumerate(flat_pages):
        if needle in text:
            return i
    raise ParseError("PDF 中未找到含「%s」的页面" % needle)


def split_ili_sentence(sent, which):
    m = re.search(r"(%s省份哨点医院报告的ILI%%为[\d.]+%%.*?。)" % which, sent)
    if not m:
        raise ParseError("未解析到%s省份 ILI%% 句子" % which)
    return m.group(1)


def parse_ili_sentence(sent):
    m = re.search(r"ILI%为([\d.]+)%", sent)
    if not m:
        raise ParseError("ILI 句子缺少 ILI%% 数值：%s" % sent[:60])
    value = float(m.group(1))

    m = re.search(r"前一周水平（([\d.]+)%）", sent)
    if not m:
        raise ParseError("ILI 句子缺少前一周水平：%s" % sent[:60])
    prev = float(m.group(1))

    refs = {}
    for clause in re.split(r"[，。；]", sent):
        if "同期水平" not in clause:
            continue
        years = [int(y) for y in re.findall(r"(20\d{2})", clause)]
        vals = []
        for paren in re.findall(r"（([^）]*)）", clause):
            vals += [float(v) for v in re.findall(r"([\d.]+)%", paren)]
        if len(years) != len(vals):
            raise ParseError("ILI 同期水平年份与数值不对应：%s" % clause)
        for year, val in zip(years, vals):
            refs["y%d" % year] = val
    if len(refs) != 3:
        raise ParseError("ILI 对比年份不足 3 个：%s" % refs)
    if set(refs) != {"y2023", "y2024", "y2025"}:
        print("提示：ILI 对比年份为 %s（页面按数据实际年份动态渲染）"
              % ",".join(sorted(refs)), file=sys.stderr)
    return value, prev, refs


def build_ili_note(south_sent, north_sent):
    def conv(text):
        t = despace(text)
        t = re.sub(r"^\d{4}年第\d{1,2}周，", "", t)
        t = t.replace("哨点医院报告的", "")
        t = re.sub(r"为[\d.]+%，", "", t)
        t = t.replace("前一周水平", "前一周")
        return t.rstrip("。")

    return conv(south_sent) + "；" + conv(north_sent) + "。"


def build_lab(table):
    label_map = {
        "检测数": "tested",
        "阳性数(%)": "positive",
        "阳性数": "positive",
        "A型": "A",
        "A(H1N1)pdm09": "H1N1",
        "A(H3N2)": "H3N2",
        "A(unsubtyped)": "unsubtyped",
        "A(未分型)": "unsubtyped",
        "B型": "B",
        "B未分系": "Buntyped",
        "B(未分系)": "Buntyped",
        "Victoria": "BVictoria",
        "Yamagata": "Yamagata",
    }
    columns = ("south", "north", "total")
    data = {c: {} for c in columns}
    for row in table:
        if not row or len(row) < 4:
            continue
        label = despace(row[0])
        key = label_map.get(label)
        if not key:
            continue
        for idx, col in enumerate(columns):
            data[col][key] = parse_int(row[idx + 1])

    for col in columns:
        for key in ("tested", "positive", "A", "H1N1", "H3N2", "B", "BVictoria"):
            if key not in data[col]:
                raise ParseError("表 1 缺少字段 %s/%s" % (col, key))
        for key in ("unsubtyped", "Yamagata"):
            data[col].setdefault(key, 0)

    south, north, total = data["south"], data["north"], data["total"]
    if total["tested"] != south["tested"] + north["tested"]:
        raise ParseError("表 1 检测数合计不符")
    if total["positive"] != south["positive"] + north["positive"]:
        raise ParseError("表 1 阳性数合计不符")
    for col, name in ((south, "南方"), (north, "北方"), (total, "合计")):
        if col["A"] != col["H1N1"] + col["H3N2"] + col["unsubtyped"]:
            raise ParseError("表 1 %s A 型不等于各亚型之和" % name)
        if col["B"] != col["BVictoria"] + col["Yamagata"]:
            raise ParseError("表 1 %s B 型不等于各系之和" % name)

    keep = ("tested", "positive", "A", "H1N1", "H3N2", "B", "BVictoria")
    return {c: {k: data[c][k] for k in keep} for c in columns}


def parse_antigen(flat_pages, tables_pages):
    # 摘要页也含「以实验日期统计」，必须挑正文页（含「对 N 株」分块）以免误取摘要
    idx = next((i for i, t in enumerate(flat_pages)
                if "以实验日期统计" in t and re.search(r"对\d+株", t)), None)
    if idx is None:
        idx = page_index(flat_pages, "以实验日期统计", 8)
    # 抗原性段落可能跨页（如第 941 期），拼接下一页避免条目被截断
    text = flat_pages[idx] + (flat_pages[idx + 1] if idx + 1 < len(flat_pages) else "")
    m = re.search(r"(\d{4}年\d{1,2}月\d{1,2}日)[-－—](\d{4}年\d{1,2}月\d{1,2}日)（以实验日期统计）", text)
    if not m:
        raise ParseError("抗原性分析未找到统计区间")
    d1 = parse_cn_date(m.group(1))
    d2 = parse_cn_date(m.group(2))
    period = range_label(d1, d2, keep_year_always=True)

    rows = []
    for block in re.split(r"(?=对\d+株)", text):
        mb = re.match(r"对(\d+)株(A\(H1N1\)pdm09|A\(H3N2\)|B\(Victoria\))", block)
        if not mb:
            continue
        total = int(mb.group(1))
        subtype = mb.group(2)
        similar, low = {}, {}
        for mm in re.finditer(r"(\d+)株（([\d.]+)%）(?:均)?为([^，。；]+?)的(类似株|低反应株)", block):
            n, rate, strain, kind = int(mm.group(1)), float(mm.group(2)), mm.group(3), mm.group(4)
            (similar if kind == "类似株" else low)[strain] = (n, rate)
        for strain, (n, rate) in similar.items():
            rows.append({"subtype": subtype, "strain": strain, "similar": n,
                         "similarRate": rate, "total": total})
            low_n = low.get(strain, (0, 0.0))[0]
            if n + low_n != total:
                raise ParseError("抗原性分析 %s 类似株+低反应株≠总数" % strain)
            expect = round(n / total * 100, 1) if total else 0.0
            if abs(expect - rate) > 0.05:
                raise ParseError("抗原性分析 %s 百分比与株数不符" % strain)

    if len(rows) < 4:
        raise ParseError("抗原性分析条目不足（%d 条）" % len(rows))
    return {"period": period, "rows": rows}


def parse_cn_date(s):
    m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", s)
    if not m:
        raise ParseError("无法解析日期：%s" % s)
    return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


def parse_month_range(text, label):
    """解析「（2026年11月29日-12月5日）」这类统计区间，返回 (d1, d2)。

    同日跨月的写法有「D日-M月D日」和「M月D日-M月D日」两种，起止的日号也未必带「日」，
    因此年/月/日都设为可选，缺省时沿用起始日期的年与月。
    """
    m = re.search(
        r"（(\d{4})年(\d{1,2})月(\d{1,2})日?\s*[-－—–~]\s*(?:(\d{4})年)?(?:(\d{1,2})月)?(\d{1,2})日）",
        text)
    if not m:
        raise ParseError("%s未找到统计区间" % label)
    d1 = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    d2 = datetime.date(int(m.group(4)) if m.group(4) else d1.year,
                       int(m.group(5)) if m.group(5) else d1.month,
                       int(m.group(6)))
    return d1, d2


def parse_resistance(flat_pages, period):
    idx = page_index(flat_pages, "神经氨酸酶抑制剂敏感性降低", 2)
    text = flat_pages[idx]

    m = re.search(r"分别有(.+?)对神经氨酸酶抑制剂敏感性降低", text)
    if not m:
        raise ParseError("耐药性分析未找到「分别有 … 对神经氨酸酶抑制剂敏感性降低」表述")
    values = re.findall(r"([\d.]+)%（(\d+)/(\d+)）", m.group(1))

    # 新格式把 A(H1N1)pdm09、A(H3N2)、B(Victoria) 三型并列在「分别有」之前，
    # 需按列出的菌株顺序与数值一一对应；旧格式只有 H3N2 与 B(Victoria) 两段。
    strains = []
    ms = re.search(r"在([^，。；]{4,120}?)流感病毒毒株中?$", text[:m.start()])
    if ms:
        strains = [s for s in re.split(r"[、和及]", ms.group(1)) if s]

    def kind(name):
        up = name.upper()
        if "H1N1" in up:
            return "h1"
        if "H3N2" in up:
            return "h3"
        if "VICTORIA" in up:
            return "bv"
        return None

    picked = {}
    if len(strains) == len(values):
        for name, (rate, num, den) in zip(strains, values):
            key = kind(name)
            if key and key not in picked:
                picked[key] = (int(num), int(den), rate + "%")
    if not picked:
        if len(values) != 2:
            raise ParseError("耐药性分析条目数与菌株数不匹配：%s / %s" % (strains, values))
        picked["h3"] = (int(values[0][1]), int(values[0][2]), values[0][0] + "%")
        picked["bv"] = (int(values[1][1]), int(values[1][2]), values[1][0] + "%")
    if "h3" not in picked or "bv" not in picked:
        raise ParseError("耐药性分析缺少 A(H3N2) 或 B(Victoria) 条目")

    if "h1" in picked:
        h1 = picked["h1"]
    elif re.search(r"所有A\(H1N1\)pdm09流感病毒毒株均对神经氨酸酶抑制剂敏感", text):
        h1 = (0, None, "全部敏感")
    else:
        m1 = re.search(r"A\(H1N1\)pdm09[^。]{0,20}?([\d.]+)%（(\d+)/(\d+)）对神经氨酸酶抑制剂敏感性降低", text)
        if not m1:
            raise ParseError("耐药性分析未找到 A(H1N1)pdm09 的敏感/降低表述")
        h1 = (int(m1.group(2)), int(m1.group(3)), m1.group(1) + "%")

    h3 = picked["h3"]
    bv = picked["bv"]

    rows = [
        {"name": "A(H1N1)pdm09 对神经氨酸酶抑制剂", "reduced": h1[0], "total": h1[1], "rate": h1[2]},
        {"name": "A(H3N2) 对神经氨酸酶抑制剂", "reduced": h3[0], "total": h3[1], "rate": h3[2]},
        {"name": "B(Victoria) 对神经氨酸酶抑制剂", "reduced": bv[0], "total": bv[1], "rate": bv[2]},
    ]
    return {"period": period, "rows": rows}


def parse_regions(words_page, text_page):
    found = {}
    rows = {}
    for w in words_page:
        rows.setdefault(round(w["top"]), []).append(w)
    for _, ws in rows.items():
        ws.sort(key=lambda w: w["x0"])
        for i, w in enumerate(ws):
            name = w["text"]
            if name.endswith("地区") and len(name) > 2 and "：" not in name:
                for nxt in ws[i + 1:]:
                    if re.fullmatch(r"\d+", nxt["text"]):
                        found[name] = int(nxt["text"])
                        break

    if len(found) < 7:
        for name, val in re.findall(r"([\u4e00-\u9fa5]{2,8}地区)(\d+)", text_page):
            found.setdefault(name, int(val))

    missing = [r for r in REGION_ORDER if r not in found]
    if missing:
        raise ParseError("表 2 地区数据缺失：%s" % "、".join(missing))
    return [{"name": r, "value": found[r]} for r in REGION_ORDER]


def parse_outbreaks(flat_pages, words_pages):
    idx = page_index(flat_pages, "本周新增报告的暴发疫情概况", 9)
    text = flat_pages[idx]

    m = re.search(r"全国共报告(\d+)起流感样病例暴发疫情", text)
    if not m:
        raise ParseError("暴发疫情未找到本周报告起数")
    week = int(m.group(1))

    m = re.search(r"经检测，(.+?)。", text)
    if not m:
        raise ParseError("暴发疫情未找到本周分型明细")
    parts = []
    for seg in m.group(1).split("，"):
        parts.append(re.sub(r"^(\d+)起为", r"\1起", seg))
    week_detail = "、".join(parts) + "。"

    cum = re.search(r"(\d{4})年第(\d{1,2})第?[-－]第?(\d{1,2})周", text)
    if not cum:
        raise ParseError("暴发疫情未找到累计周次范围")
    cy, w1, w2 = int(cum.group(1)), int(cum.group(2)), int(cum.group(3))
    cumulative_period = "%d年第%d周 — %d年第%d周" % (cy, w1, cy, w2)

    m = re.search(r"全国报告流感样病例暴发疫情（10例及以上）(\d+)起", text)
    if not m:
        m = re.search(r"全国共报告ILI暴发疫情(\d+)起", text)
    if not m:
        raise ParseError("暴发疫情未找到累计起数")
    total = int(m.group(1))

    def area(prov):
        mm = re.search(prov + r"省份共报告(\d+)起ILI暴发疫情[^（]*（(\d+)起）", text)
        if not mm:
            raise ParseError("暴发疫情未找到%s省份报告起数/去年同期" % prov)
        return int(mm.group(1)), int(mm.group(2))

    south, south_prev = area("南方")
    north, north_prev = area("北方")

    ridx = page_index(flat_pages, "表2", idx)
    regions = parse_regions(words_pages[ridx], flat_pages[ridx])

    sidx = page_index(flat_pages, "共收检到", idx - 2)

    def specimens(prov):
        mm = re.search(prov + r"省份[^。]*?共收检到(\d+)份[^，]*，其中(.+?)。", flat_pages[sidx])
        if not mm:
            raise ParseError("暴发疫情未找到%s省份标本收检数据" % prov)
        n = int(mm.group(1))
        items = re.findall(r"(\d+)份为([^，。]+)", mm.group(2))
        if not items:
            raise ParseError("%s省份暴发疫情标本分型明细为空" % prov)
        inner = "、".join("%s份%s" % (c, sub) for c, sub in items)
        return "%s省份收检%d份（%s）" % (prov, n, inner)

    specimen_text = specimens("南方") + "；" + specimens("北方") + "。"

    if sum(r["value"] for r in regions) != total:
        raise ParseError("表 2 各地区之和(%d)≠累计总起数(%d)"
                         % (sum(r["value"] for r in regions), total))
    if south + north != total:
        raise ParseError("南(%d)+北(%d)≠累计总起数(%d)" % (south, north, total))

    return {
        "week": week,
        "weekDetail": week_detail,
        "specimens": specimen_text,
        "cumulativePeriod": cumulative_period,
        "total": total,
        "south": south,
        "southPrevYear": south_prev,
        "north": north,
        "northPrevYear": north_prev,
        "regions": regions,
    }


def parse_human(flat_pages):
    idx = page_index(flat_pages, "人感染新亚型流感", 11)
    text = flat_pages[idx]

    m = re.search(r"处于(.{1,4}?)风险水平", text)
    if not m:
        raise ParseError("人感染新亚型流感未找到风险等级")
    risk = m.group(1) + "风险"

    m = re.search(r"其中(H\d+N\d+)亚型的([A-Za-z0-9/.]+)类似毒株为重点关注病毒", text)
    focus = "%s亚型的 %s 类似毒株" % (m.group(1), m.group(2)) if m else ""

    # WHO 通报句措辞每期都可能变（如「本周，WHO 发布正式报告人感染H5N1 2例、H9N2 6例」），
    # 因此只锚定「本周 + WHO/世界卫生组织」这一句，不再要求出现固定短语。
    m = re.search(r"(本周[^。]{0,80}?(?:WHO|世界卫生组织)[^。]{0,200}?。)", text)
    if not m:
        m = re.search(r"((?:WHO|世界卫生组织)[^。]{0,200}?。)", text)
    if not m:
        raise ParseError("未找到 WHO 人感染新亚型流感通报句")
    sent = m.group(1)
    if "未通报" in sent and "病例" in sent:
        who = "本周 WHO 未通报人感染新亚型流感病例"
    else:
        who = sent.rstrip("。").replace("本周，", "本周 ").replace("本周：", "本周 ")
        who = re.sub(r"(H\d+N\d+)(\d+例)", r"\1 \2", who)   # H5N12例 → H5N1 2例

    if not focus:
        raise ParseError("未找到重点关注病毒")
    return {"risk": risk, "focus": focus, "who": who}


def parse_avian(flat_pages, tables_pages):
    idx = page_index(flat_pages, "世界动物卫生组织共通报", 12)
    text = flat_pages[idx]

    # 统计区间写法每期可能不同（「12月6-12日」「12月6日-12月12日」「…-次年1月2日」），
    # 因此把「月/日」都设为可选，只要求形如「XXXX年M月D日? — [年]?[月]?D日」
    m = re.search(
        r"(\d{4})年(\d{1,2})月(\d{1,2})日?\s*[-－—–~至]\s*(?:(\d{4})年)?(?:(\d{1,2})月)?(\d{1,2})日",
        text)
    if not m:
        raise ParseError("动物禽流感未找到统计区间")
    year = int(m.group(1))
    d1 = datetime.date(year, int(m.group(2)), int(m.group(3)))
    d2 = datetime.date(int(m.group(4)) if m.group(4) else year,
                       int(m.group(5)) if m.group(5) else int(m.group(2)),
                       int(m.group(6)))
    period = range_label(d1, d2)

    m = re.search(r"世界动物卫生组织共通报(\d+)起", text)
    if not m:
        raise ParseError("动物禽流感未找到通报起数")
    events = int(m.group(1))

    # 表 4 常跨页（首页列出前半国家，续页才出现「合计」行），
    # 因此从本期页起连续向后收集，直到拿到合计行。
    subtypes = None
    countries, totals, col_sums = [], None, None
    for pi in range(idx, min(idx + 3, len(tables_pages))):
        for tbl in tables_pages[pi]:
            for row in tbl:
                cells = [despace(c or "") for c in row]
                if not any(cells):
                    continue
                if any(c.upper().startswith("H5") for c in cells):
                    if subtypes is None:
                        types = [c for c in cells[1:] if c and c != "合计"]
                        subtypes = types or None
                    continue
                name = cells[0]
                if not name or name in ("国家/地区", "感染禽流感的亚型"):
                    continue
                if not subtypes:
                    continue
                vals = []
                for cell in cells[1:1 + len(subtypes)]:
                    vals.append(int(cell) if cell.isdigit() else 0)
                vals += [0] * (len(subtypes) - len(vals))
                if name == "合计":
                    totals = vals
                else:
                    countries.append(name)
                    if col_sums is None:
                        col_sums = [0] * len(vals)
                    for i, v in enumerate(vals):
                        col_sums[i] += v
        if totals is not None and countries:
            break

    if not subtypes:
        raise ParseError("表 3 未解析到亚型列")
    if totals is None:
        raise ParseError("表 3 缺少合计行")
    if totals != col_sums:
        raise ParseError("表 3 合计行与逐国求和不一致")
    if sum(col_sums) != events:
        raise ParseError("表 3 各列之和(%d)≠通报起数(%d)" % (sum(col_sums), events))

    inner = "、".join("%s %d起" % (sub, n) for sub, n in zip(subtypes, totals) if n > 0)
    note = "WOAH 共通报%d起高致病性禽流感动物疫情事件（%s），涉及%s。" % (
        events, inner, "、".join(countries))
    return {"period": period, "events": events, "note": note}


def parse_global(flat_pages):
    idx = page_index(flat_pages, "全球（数据截至", 13)
    text = flat_pages[idx]

    m = re.search(r"（数据截至(\d{4})年(\d{1,2})月(\d{1,2})日）", text)
    if not m:
        raise ParseError("全球流感监测未找到数据截止日期")
    day = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    wm = re.search(r"第(\d{1,2})周", text)
    if not wm:
        raise ParseError("全球流感监测未找到周次")
    week = int(wm.group(1))

    body = text[m.end():]
    sents = [s for s in body.split("。") if s.strip()]
    if not sents:
        raise ParseError("全球流感监测正文为空")
    parts = [sents[0]]
    for s in sents[1:]:
        if "南半球" in s and "10%" in s:
            parts.append(s)
            break
    for s in sents:
        if "北半球" in s and ("30%" in s or "10%" in s):
            clauses = [c for c in s.split("；") if c]
            kept = [c for c in clauses if "10%" in c or "30%" in c]
            if kept:
                parts.append("；".join(kept))
            break
    text_out = "；".join(p.strip("；") for p in parts) + "。"

    return {"asOf": "第%d周 · 数据截至%s" % (week, "%d年%d月%d日" % (day.year, day.month, day.day)),
            "text": text_out}


def parse_usa(flat_pages):
    idx = page_index(flat_pages, "美国（数据截至", 14)
    text = flat_pages[idx] + (flat_pages[idx + 1] if idx + 1 < len(flat_pages) else "")

    m = re.search(r"（数据截至(\d{4})年(\d{1,2})月(\d{1,2})日）", text)
    if not m:
        raise ParseError("美国监测未找到数据截止日期")
    day = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    m = re.search(r"([\d.]+)%为流感样病例患者", text)
    mb = re.search(r"高于基线水平（([\d.]+)%）", text)
    mc = re.search(r"为连续第(\d+)周高于基线", text)
    if not (m and mb):
        raise ParseError("美国监测未找到 ILI 就诊比例")
    above = "高于往年同期" if "高于往年同期" in text else ""
    sub1 = "高于基线 %s%%" % mb.group(1)
    if mc:
        sub1 += "（连续第%s周高于基线%s）" % (mc.group(1), "，" + above if above else "")
    elif above:
        sub1 += "（%s）" % above

    m2 = re.search(r"共检测样本(\d+)份，检出(\d+)份（([\d.]+)%）流感病毒阳性：其中A型(\d+)份（([\d.]+)%），B型(\d+)份（([\d.]+)%）", text)
    if not m2:
        raise ParseError("美国监测未找到临床实验室检测数据")

    m3 = re.search(r"共检测样本(\d+)份，检出(\d+)份流感阳性样本，其中(\d+)份（([\d.]+)%）为A型，(\d+)份（([\d.]+)%）为B型", text)
    if not m3:
        raise ParseError("美国监测未找到公共卫生实验室数据")

    m4 = re.search(r"在(\d+)份A型中，(\d+)份（([\d.]+)%）进行了亚型分型，其中(.+?)。", text)
    if not m4:
        raise ParseError("美国监测未找到 A 型亚型构成")
    detail = m4.group(4)
    mh1 = re.search(r"(\d+)份（([\d.]+)%）为A\(H1N1\)pdm09", detail)
    mh3 = re.search(r"(\d+)份（([\d.]+)%）为A\(H3N2\)", detail)
    if not (mh1 or mh3):
        raise ParseError("美国监测未找到 A 型亚型构成")

    m5 = re.search(r"因流感死亡病例占总死亡病例的百分比为([\d.]+)%。本周新报告(\d+)例流感相关儿童死亡，本季累计报告(\d+)例", text)
    if not m5:
        raise ParseError("美国监测未找到流感死亡占比")

    items = [
        {"k": "ILI 就诊比例", "v": m.group(1) + "%", "sub": sub1},
        {"k": "临床实验室检测", "v": "%s 份" % format(int(m2.group(1)), ","),
         "sub": "阳性 %s 份（%s%%）· A型 %s（%s%%）· B型 %s（%s%%）" % (
             format(int(m2.group(2)), ","), m2.group(3), format(int(m2.group(4)), ","),
             m2.group(5), format(int(m2.group(6)), ","), m2.group(7))},
        {"k": "公共卫生实验室", "v": "%s / %s 阳性" % (m3.group(2), m3.group(1)),
         "sub": "A型 %s（%s%%）· B型 %s（%s%%）" % (m3.group(3), m3.group(4), m3.group(5), m3.group(6))},
        {"k": "A型亚型构成", "v": "A(H1N1)pdm09 %s%%" % (mh1.group(2) if mh1 else "—"),
         "sub": "%s/%s 份完成分型 · A(H3N2) %s 份" % (
             m4.group(2), m4.group(1), format(int(mh3.group(1)), ",") if mh3 else "0")},
        {"k": "流感死亡占比", "v": m5.group(1) + "%",
         "sub": "本周新增 %s 例儿童死亡 · 本季累计 %s 例" % (m5.group(2), m5.group(3))},
    ]
    return {"week": week_label(day), "asOf": "数据截至%d年%d月%d日" % (day.year, day.month, day.day),
            "items": items}


def parse_hk(flat_pages):
    idx = page_index(flat_pages, "中国香港（", 16)
    text = flat_pages[idx] + (flat_pages[idx + 1] if idx + 1 < len(flat_pages) else "")

    d1, d2 = parse_month_range(text, "香港监测")

    m1 = re.search(r"定点普通科诊所呈报的ILI平均比例是([\d.]+)‰，[^，。]*前一周的([\d.]+)‰", text)
    m2 = re.search(r"定点私家医生所报告的ILI平均比例为([\d.]+)‰，[^，。]*前一周的([\d.]+)‰", text)
    m3 = re.search(r"本周收集(\d+)份呼吸道样本，检出(\d+)份（([\d.]+)%）流感阳性样本，已分型的流感阳性样本包括(\d+)份（([\d.]+)%）A\(H1\)[、，](\d+)份（([\d.]+)%）A\(H3\)和(\d+)份（([\d.]+)%）B型流感", text)
    # 与基线的关系可能是「低于/高于/持平于」，不能写死为某一种
    m4 = re.search(r"主要诊断为流感的入院率为([\d.]+)[^，。]*，[^，。]*?前一周的([\d.]+)[^，。]*?，"
                   r"(?:低于|高于|持平于|处于|相当于)([\d.]+)的基线水平", text)
    m5 = re.search(r"本周收到(\d+)起在学校/院舍发生的流感样疾病暴发的报告（共影响(\d+)人），对比上周的(\d+)起[^（]*（共影响(\d+)人）", text)
    mb = re.search(r"高于([\d.]+)%的基线水平", text)
    if not (m1 and m2 and m3 and m4 and m5):
        raise ParseError("香港监测关键字段解析失败")

    sub1 = "上周 %s‰" % m1.group(2)
    if "处于流感季节" in text:
        sub1 += "（处于流感季节）"
    sub3 = "%s 份呼吸道样本 · A(H1) %s（%s%%）· A(H3) %s（%s%%）· B型 %s（%s%%）" % (
        format(int(m3.group(1)), ","), m3.group(4), m3.group(5),
        m3.group(6), m3.group(7), m3.group(8), m3.group(9))
    if mb:
        sub3 += "，高于基线 %s%%" % mb.group(1)

    items = [
        {"k": "普通科诊所 ILI", "v": m1.group(1) + "‰", "sub": sub1},
        {"k": "私家医生 ILI", "v": m2.group(1) + "‰", "sub": "上周 %s‰" % m2.group(2)},
        {"k": "阳性样本", "v": "%s 份（%s%%）" % (m3.group(2), m3.group(3)), "sub": sub3},
        {"k": "流感入院率", "v": m4.group(1),
         "sub": "上周 %s · 基线 %s（每万人口）" % (m4.group(2), m4.group(3))},
        {"k": "学校/院舍暴发", "v": "%s 起" % m5.group(1),
         "sub": "影响 %s 人 · 上周 %s 起 / %s 人" % (m5.group(2), m5.group(3), m5.group(4))},
    ]
    return {"week": week_label(d2), "asOf": range_label(d1, d2), "items": items}


def parse_tw(flat_pages):
    idx = page_index(flat_pages, "中国台湾（", 18)
    text = flat_pages[idx]

    d1, d2 = parse_month_range(text, "台湾监测")

    m1 = re.search(r"社区流感病毒以(A\(H1N1\)pdm09)为主", text)
    m2 = re.search(r"门急诊就诊合计(\d+)人次，较前一周(下降|上升|增加|减少)([\d.]+)%", text)
    m3 = re.search(r"累计(\d+)例流感并发重症，其中(\d+)例死亡", text)
    m4 = re.search(r"其中H1N1占([\d.]+)%", text)
    m5 = re.search(r"本季重症病例中([\d.]+)%未接种本季流感疫苗", text)
    # 台湾部分每期详略不同（有的期只给优势毒株与累计重症，不给门急诊/疫苗接种），
    # 因此只硬性要求这两项，其余缺什么就不显示什么，绝不补造。
    if not (m1 and m3):
        raise ParseError("台湾监测关键字段解析失败")

    items = [{"k": "社区优势毒株", "v": "%s 为主" % m1.group(1),
              "sub": ("LARS 监测 H1N1 占 %s%%" % m4.group(1)) if m4 else ""}]
    if m2:
        sub = "较前一周%s%s%%" % (m2.group(2), m2.group(3))
        if "已脱离流行期" in text:
            sub += "，已脱离流行期"
        items.append({"k": "门急诊类流感", "v": "%s 人次" % format(int(m2.group(1)), ","), "sub": sub})
    sub_severe = "其中 %s 例死亡" % m3.group(2)
    if m5:
        sub_severe += " · %s%% 未接种本季疫苗" % m5.group(1)
    items.append({"k": "本流感季重症", "v": "%s 例" % m3.group(1), "sub": sub_severe})

    return {"week": week_label(d2), "asOf": range_label(d1, d2), "items": items}


def parse_pdf(pdf_path, web_published=None):
    from pypdf import PdfReader
    import pdfplumber

    reader = PdfReader(str(pdf_path))
    pages_text = [(page.extract_text() or "") for page in reader.pages]
    flat = [despace(t) for t in pages_text]
    allflat = "".join(flat)

    with pdfplumber.open(str(pdf_path)) as pdf:
        tables_pages = [page.extract_tables() for page in pdf.pages]
        words_pages = [page.extract_words() for page in pdf.pages]

    # ---- 期号 / 周次 / 统计周期 ----
    m = re.search(r"第(\d+)期", allflat)
    if not m:
        raise ParseError("未找到期号")
    issue = int(m.group(1))

    m = re.search(r"(\d{4})年第(\d{1,2})周（(\d{4})年(\d{1,2})月(\d{1,2})日[-－](\d{4})年(\d{1,2})月(\d{1,2})日）", allflat)
    if not m:
        raise ParseError("未找到周次与统计周期")
    year, week = int(m.group(1)), int(m.group(2))
    d1 = datetime.date(int(m.group(3)), int(m.group(4)), int(m.group(5)))
    d2 = datetime.date(int(m.group(6)), int(m.group(7)), int(m.group(8)))
    period = range_label(d1, d2)

    # ---- 发布时间 ----
    published = None
    meta = reader.metadata or {}
    created = str(meta.get("/CreationDate") or "")
    mc = re.search(r"D:(\d{4})(\d{2})(\d{2})", created)
    if mc:
        published = datetime.date(int(mc.group(1)), int(mc.group(2)), int(mc.group(3)))
    elif web_published:
        published = web_published
    if not published:
        raise ParseError("未找到发布时间（PDF 元数据与详情页均缺失）")

    # ---- ILI ----
    ili_idx = page_index(flat, "南方省份哨点医院报告的ILI%", 2)
    south_sent = split_ili_sentence(flat[ili_idx], "南方")
    north_sent = split_ili_sentence(flat[ili_idx], "北方")
    s_val, s_prev, s_ref = parse_ili_sentence(south_sent)
    n_val, n_prev, n_ref = parse_ili_sentence(north_sent)
    ili_note = build_ili_note(south_sent, north_sent)

    # ---- 表 1 / 抗原 / 耐药 ----
    lab_table = None
    for tbls in tables_pages:
        for tbl in tbls:
            if any(despace(r[0] if r else "").startswith("检测数") for r in tbl):
                lab_table = tbl
                break
        if lab_table:
            break
    if not lab_table:
        raise ParseError("未找到表 1")
    lab = build_lab(lab_table)

    antigen = parse_antigen(flat, tables_pages)
    resistance = parse_resistance(flat, antigen["period"])

    outbreaks = parse_outbreaks(flat, words_pages)
    human = parse_human(flat)
    avian = parse_avian(flat, tables_pages)
    global_ = parse_global(flat)
    usa = parse_usa(flat)
    hk = parse_hk(flat)
    tw = parse_tw(flat)

    data = {
        "id": "%dW%d" % (year, week),
        "weekNo": week,
        "label": "%d年第%d周" % (year, week),
        "issue": "总第%d期" % issue,
        "period": period,
        "published": "%d年%d月%d日" % (published.year, published.month, published.day),
        "ili": {
            "south": {"value": s_val, "prev": s_prev, "ref": s_ref},
            "north": {"value": n_val, "prev": n_prev, "ref": n_ref},
        },
        "iliNote": ili_note,
        "lab": lab,
        "antigen": antigen,
        "resistance": resistance,
        "outbreaks": outbreaks,
        "human": human,
        "avian": avian,
        "others": {"global": global_, "usa": usa, "hk": hk, "tw": tw},
    }
    data["_meta"] = {"year": year, "week": week, "dateStart": str(d1), "dateEnd": str(d2)}
    validate(data)
    return data


def validate(data):
    required = ["id", "weekNo", "label", "issue", "period", "published", "iliNote"]
    for key in required:
        if not data.get(key):
            raise ParseError("关键字段为空：%s" % key)
    for side in ("south", "north"):
        ili = data["ili"][side]
        if not ili.get("value") or not ili.get("prev"):
            raise ParseError("ILI %s 数值缺失" % side)
        if len(ili.get("ref") or {}) != 3:
            raise ParseError("ILI %s 对比年份不足 3 个" % side)
    if not data["lab"]["total"]["tested"]:
        raise ParseError("表 1 检测数为空")
    if len(data["antigen"]["rows"]) < 4:
        raise ParseError("抗原性分析条目缺失")
    if len(data["resistance"]["rows"]) != 3:
        raise ParseError("耐药性分析条目缺失")
    ob = data["outbreaks"]
    for key in ("week", "weekDetail", "specimens", "cumulativePeriod", "total",
                "south", "north", "southPrevYear", "northPrevYear"):
        if not ob.get(key):
            raise ParseError("暴发疫情字段为空：%s" % key)
    if len(ob["regions"]) != 7:
        raise ParseError("暴发疫情地区分布不足 7 个")
    if sum(r["value"] for r in ob["regions"]) != ob["total"]:
        raise ParseError("地区分布求和不等于累计总起数")
    if ob["south"] + ob["north"] != ob["total"]:
        raise ParseError("南北省份之和不等于累计总起数")
    for key in ("risk", "focus", "who"):
        if not data["human"].get(key):
            raise ParseError("人感染新亚型流感字段为空：%s" % key)
    if not data["avian"]["events"] or not data["avian"]["note"]:
        raise ParseError("动物禽流感字段为空")
    for block in ("global", "usa", "hk", "tw"):
        if not data["others"][block].get("asOf"):
            raise ParseError("其它国家/地区字段为空：%s" % block)
    # 周次与统计周期自洽（周一至周日）
    start = datetime.date.fromisoformat(data["_meta"]["dateStart"])
    if start.isoweekday() != 1:
        print("提示：统计周期起始日 %s 不是周一，周次推导可能偏移" % start, file=sys.stderr)
    elif start.isocalendar()[1] != data["weekNo"]:
        print("提示：统计周期起始日 %s 的 ISO 周次(%d)与文中周次(%d)不同"
              % (start, start.isocalendar()[1], data["weekNo"]), file=sys.stderr)


# --------------------------------------------------------------------------
# 生成 JS 字面量
# --------------------------------------------------------------------------

def build_entry(d):
    refs_s = "".join("%s:%s," % (k, jsnum(v)) for k, v in sorted(d["ili"]["south"]["ref"].items()))
    refs_n = "".join("%s:%s," % (k, jsnum(v)) for k, v in sorted(d["ili"]["north"]["ref"].items()))
    lines = []
    lines.append('  { id:%s, weekNo:%d, label:%s, issue:%s, period:%s, published:%s,' % (
        jstr(d["id"]), d["weekNo"], jstr(d["label"]), jstr(d["issue"]),
        jstr(d["period"]), jstr(d["published"])))
    lines.append("    ili:{ south:{value:%s,prev:%s,ref:{%s}}, north:{value:%s,prev:%s,ref:{%s}} }," % (
        jsnum(d["ili"]["south"]["value"]), jsnum(d["ili"]["south"]["prev"]), refs_s.rstrip(","),
        jsnum(d["ili"]["north"]["value"]), jsnum(d["ili"]["north"]["prev"]), refs_n.rstrip(",")))
    lines.append("    iliNote:%s," % jstr(d["iliNote"]))

    def lab_part(name):
        v = d["lab"][name]
        return "%s:{tested:%d,positive:%d,A:%d,H1N1:%d,H3N2:%d,B:%d,BVictoria:%d}" % (
            name, v["tested"], v["positive"], v["A"], v["H1N1"], v["H3N2"], v["B"], v["BVictoria"])

    lines.append("    lab:{ %s, %s, %s }," % (lab_part("south"), lab_part("north"), lab_part("total")))

    ag_rows = ",".join(
        "{subtype:%s,strain:%s,similar:%d,similarRate:%s,total:%d}" % (
            jstr(r["subtype"]), jstr(r["strain"]), r["similar"], jsnum(r["similarRate"]), r["total"])
        for r in d["antigen"]["rows"])
    lines.append("    antigen:{ period:%s, rows:[%s] }," % (jstr(d["antigen"]["period"]), ag_rows))

    rs_rows = ",".join(
        "{name:%s,reduced:%d,total:%s,rate:%s}" % (
            jstr(r["name"]), r["reduced"], jsnum(r["total"]), jstr(r["rate"]))
        for r in d["resistance"]["rows"])
    lines.append("    resistance:{ period:%s, rows:[%s] }," % (jstr(d["resistance"]["period"]), rs_rows))

    ob = d["outbreaks"]
    regions = ",".join("{name:%s,value:%d}" % (jstr(r["name"]), r["value"]) for r in ob["regions"])
    lines.append(
        "    outbreaks:{ week:%d, weekDetail:%s, specimens:%s, cumulativePeriod:%s, total:%d, "
        "south:%d, southPrevYear:%d, north:%d, northPrevYear:%d, regions:[%s] }," % (
            ob["week"], jstr(ob["weekDetail"]), jstr(ob["specimens"]), jstr(ob["cumulativePeriod"]),
            ob["total"], ob["south"], ob["southPrevYear"], ob["north"], ob["northPrevYear"], regions))

    lines.append("    human:{risk:%s,focus:%s,who:%s}," % (
        jstr(d["human"]["risk"]), jstr(d["human"]["focus"]), jstr(d["human"]["who"])))
    lines.append("    avian:{period:%s,events:%d,note:%s}," % (
        jstr(d["avian"]["period"]), d["avian"]["events"], jstr(d["avian"]["note"])))

    def items(lst):
        return ",".join("{k:%s,v:%s,sub:%s}" % (jstr(i["k"]), jstr(i["v"]), jstr(i["sub"])) for i in lst)

    o = d["others"]
    lines.append(
        "    others:{ global:{asOf:%s,text:%s}, usa:{week:%s,asOf:%s,items:[%s]}, "
        "hk:{week:%s,asOf:%s,items:[%s]}, tw:{week:%s,asOf:%s,items:[%s]} }" % (
            jstr(o["global"]["asOf"]), jstr(o["global"]["text"]),
            jstr(o["usa"]["week"]), jstr(o["usa"]["asOf"]), items(o["usa"]["items"]),
            jstr(o["hk"]["week"]), jstr(o["hk"]["asOf"]), items(o["hk"]["items"]),
            jstr(o["tw"]["week"]), jstr(o["tw"]["asOf"]), items(o["tw"]["items"])))
    lines.append("  }")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# index.html 读写
# --------------------------------------------------------------------------

def read_html(path):
    raw = path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    return text, bom


def write_html(path, text, bom):
    data = text.encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    path.write_bytes(data)


def find_week_block(html, week_id):
    m = re.search(r'\{\s*id:"' + re.escape(week_id) + r'"', html)
    if not m:
        return None
    start, i, depth = m.start(), m.start(), 0
    while i < len(html):
        c = html[i]
        if c == '"':
            i += 1
            while i < len(html) and html[i] != '"':
                i += 1
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return html[start:i + 1]
        i += 1
    return None


def block_to_json(block):
    s = re.sub(r'([{,])\s*([A-Za-z_][A-Za-z0-9_]*)\s*:', r'\1"\2":', block)
    return json.loads(s)


def index_weeks(html):
    ids = {(int(y), int(w)) for y, w in re.findall(r'id:"(\d{4})W(\d{1,2})"', html)}
    issues = {int(n) for n in re.findall(r'issue:"总第(\d+)期"', html)}
    return ids, issues


def insert_entry(html, entry_js, newline="\n"):
    marker = "/*__WEATHER__*/"
    mi = html.find(marker)
    if mi < 0:
        raise RuntimeError("index.html 中未找到 /*__WEATHER__*/ 标记")
    ai = html.rindex("\n];", 0, mi)
    head = html[:ai]
    # 末尾若已有尾逗号（例如人工删过最后一条），先摘掉，避免插入后出现 ", ," 空元素
    if head.rstrip().endswith(","):
        head = head.rstrip()[:-1]
    block = entry_js.replace("\n", newline)
    return head + "," + newline + block + html[ai:]


def detect_newline(text):
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    return "\r\n" if crlf > lf else "\n"


# --------------------------------------------------------------------------
# 字形覆盖检查
# --------------------------------------------------------------------------

def font_covered(html, family):
    covered = set()
    pattern = r"@font-face\{font-family:'" + re.escape(family) + r"';[^}]*unicode-range:([^;}]+)"
    for m in re.finditer(pattern, html):
        for rng in m.group(1).split(","):
            rng = rng.strip()
            mm = re.match(r"U\+([0-9A-Fa-f]+)-([0-9A-Fa-f]+)$", rng)
            if mm:
                covered.update(range(int(mm.group(1), 16), int(mm.group(2), 16) + 1))
            else:
                mm = re.match(r"U\+([0-9A-Fa-f]+)$", rng)
                if mm:
                    covered.add(int(mm.group(1), 16))
    return covered


def plain_chars(html):
    text = re.sub(r"data:[a-z/+]+;base64,[A-Za-z0-9+/=]+", "", html)
    return {ord(c) for c in text if ord(c) >= 128}


def add_glyph_faces(html, family, weight_param, weight_css, codes, max_chars=150, newline="\n"):
    fam = family.replace(" ", "+")
    added = 0
    for i in range(0, len(codes), max_chars):
        chunk = codes[i:i + max_chars]
        chars = "".join(chr(c) for c in chunk)
        css_url = "https://fonts.googleapis.com/css2?family=%s:wght@%s&text=%s" % (
            fam, weight_param, urllib.parse.quote(chars))
        try:
            css = http_get(css_url, LIST_URL, retries=1).decode("utf-8", "replace")
            m = re.search(r"url\((https://[^)]+)\)", css)
            if not m:
                print("警告：字体子集 CSS 未返回字体地址（%s）" % family, file=sys.stderr)
                break
            data = http_get(m.group(1), css_url, retries=1)
        except Exception as exc:  # noqa: BLE001 - 网络失败只警告
            print("警告：字体子集下载失败（%s）：%s" % (family, exc), file=sys.stderr)
            break
        b64 = base64.b64encode(data).decode("ascii")
        rng = ",".join("U+%X" % c for c in chunk)
        face = ("@font-face{font-family:'%s';font-style:normal;font-weight:%s;font-display:swap;"
                "src:url(data:font/woff2;base64,%s) format('woff2');unicode-range:%s;}" % (
                    family, weight_css, b64, rng))
        idx = html.find("@font-face{font-family:'Noto Sans SC'")
        if idx < 0:
            print("警告：未找到 Noto Sans SC 插入锚点，跳过补字形", file=sys.stderr)
            break
        html = html[:idx] + face + newline + html[idx:]
        added += len(chunk)
    return html, added


def coverage_check(html, newline="\n"):
    chars = plain_chars(html)
    stats = []
    for family, weight_param, weight_css in (
            ("Noto Sans SC", "100..900", "100 900"),
            ("Noto Serif SC", "900", "900")):
        need = sorted(chars - font_covered(html, family))
        stats.append((family, need))

    total_missing = sum(len(n) for _, n in stats)
    print("字形覆盖检查：缺失 %d 个字符（Sans %d / Serif %d）" % (
        total_missing, len(stats[0][1]), len(stats[1][1])))
    if not total_missing:
        return html, 0, 0

    added = []
    for family, weight_param, weight_css in (
            ("Noto Sans SC", "100..900", "100 900"),
            ("Noto Serif SC", "900", "900")):
        need = sorted(chars - font_covered(html, family))
        if not need:
            added.append((family, 0))
            continue
        try:
            html, n = add_glyph_faces(html, family, weight_param, weight_css, need, newline=newline)
        except Exception as exc:  # noqa: BLE001 - 网络失败只警告
            print("警告：补字形失败（%s）：%s" % (family, exc), file=sys.stderr)
            n = 0
        added.append((family, n))
    print("已补齐字形：Sans %d / Serif %d" % (added[0][1], added[1][1]))
    return html, added[0][1], added[1][1]


# --------------------------------------------------------------------------
# 自测：与新条目对比已有条目
# --------------------------------------------------------------------------

def cn_date(s):
    m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", s or "")
    return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def diff_entries(new, old):
    diffs = []

    def walk(a, b, path):
        if isinstance(a, dict) and isinstance(b, dict):
            for key in sorted(set(a) | set(b)):
                walk(a.get(key, "<缺失>"), b.get(key, "<缺失>"), "%s.%s" % (path, key) if path else key)
        elif isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                diffs.append((path + ".长度", len(a), len(b), "不一致"))
            for i, (x, y) in enumerate(zip(a, b)):
                walk(x, y, "%s[%d]" % (path, i))
        elif a != b:
            kind = "不一致"
            if path == "published":
                d1, d2 = cn_date(str(a)), cn_date(str(b))
                if d1 and d2 and abs((d1 - d2).days) <= 1:
                    kind = "允许（±1天）"
            if re.match(r"others\.\w+\.week$", path):
                kind = "允许（周次推导，历史值可能有误）"
            diffs.append((path, a, b, kind))
        return

    walk(new, old, "")
    return diffs


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def save_pdf(data, filename):
    REPORTS_DIR.mkdir(exist_ok=True)
    name = re.sub(r'[\\/:*?"<>|]', "_", filename or "report.pdf")
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    path = REPORTS_DIR / name
    path.write_bytes(data)
    return path


def main(argv=None):
    ap = argparse.ArgumentParser(description="中国流感监测周报爬虫（追加到 index.html 的 WEEKS）")
    ap.add_argument("--pdf", help="解析本地 PDF（不联网下载）")
    ap.add_argument("--dry-run", action="store_true", help="只解析并打印 JSON，不写文件")
    ap.add_argument("--check", action="store_true", help="只检查是否有新一期，不下载不写入")
    ap.add_argument("--status-out", help="配合 --check：把结果写成 JSON 文件，供本地服务读取")
    ap.add_argument("--html", default=str(INDEX_HTML), help="index.html 路径")
    args = ap.parse_args(argv)

    html_path = Path(args.html).resolve()
    try:
        html, bom = read_html(html_path)
    except OSError as exc:
        print("无法读取 %s：%s" % (html_path, exc), file=sys.stderr)
        return 2

    ids, issues = index_weeks(html)

    # ---- 仅检查 ----
    if args.check:
        if args.pdf:
            print("--check 模式不接受 --pdf", file=sys.stderr)
            return 2
        try:
            info = discover_latest()
        except Exception as exc:  # noqa: BLE001
            print("发现最新一期失败：%s" % exc, file=sys.stderr)
            return 1
        exists = (info["year"], info["week"]) in ids or (info["issue"] and info["issue"] in issues)
        if args.status_out:
            try:
                Path(args.status_out).write_text(json.dumps({
                    "checked": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "year": info["year"], "week": info["week"], "issue": info["issue"],
                    "has_new": (not exists),
                }, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        if exists:
            print("已是最新：%d年第%d周（总第%s期）" % (info["year"], info["week"],
                                                 info["issue"] if info["issue"] else "?"))
        else:
            print("发现新一期：%d年第%d周（总第%s期），尚未写入 index.html" % (
                info["year"], info["week"], info["issue"] if info["issue"] else "?"))
            print("  详情页：%s" % info["detail_url"])
            print("  PDF：%s" % info["pdf_url"])
        return 0

    # ---- 获取 PDF ----
    web_published = None
    if args.pdf:
        pdf_path = Path(args.pdf).resolve()
        if not pdf_path.is_file():
            print("本地 PDF 不存在：%s" % pdf_path, file=sys.stderr)
            return 2
        print("解析本地 PDF：%s" % pdf_path)
    else:
        try:
            info = discover_latest()
        except Exception as exc:  # noqa: BLE001
            print("发现最新一期失败：%s" % exc, file=sys.stderr)
            return 1
        web_published = info["web_published"]
        if (info["year"], info["week"]) in ids:
            print("已是最新：%d年第%d周，index.html 无需更新" % (info["year"], info["week"]))
            return 0
        if info["issue"] and info["issue"] in issues:
            print("已是最新：总第%d期已存在于 index.html" % info["issue"])
            return 0
        print("发现新一期：%d年第%d周（总第%s期）%s" % (
            info["year"], info["week"], info["issue"] if info["issue"] else "?",
            "· " + info["pdf_name"] if info["pdf_name"] else ""))
        try:
            raw = http_get(info["pdf_url"], info["detail_url"])
        except Exception as exc:  # noqa: BLE001
            print("PDF 下载失败：%s" % exc, file=sys.stderr)
            return 1
        if not args.dry_run:
            saved = save_pdf(raw, info["pdf_name"] or Path(
                urllib.parse.urlparse(info["pdf_url"]).path).name)
            print("PDF 已保存：%s" % saved)
        tmp = Path(tempfile.gettempdir()) / ("flu_report_%d%02d.pdf" % (info["year"], info["week"]))
        tmp.write_bytes(raw)
        pdf_path = tmp

    # ---- 解析 ----
    try:
        data = parse_pdf(pdf_path, web_published)
    except ParseError as exc:
        print("解析失败，未写入 index.html：%s" % exc, file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print("解析异常，未写入 index.html：%s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1

    meta = data.pop("_meta")

    if args.dry_run:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        old = find_week_block(html, data["id"])
        if old:
            print("\n—— 与 index.html 中 %s 逐字段对比 ——" % data["id"], file=sys.stderr)
            try:
                diffs = diff_entries(data, block_to_json(old))
            except Exception as exc:  # noqa: BLE001
                print("已有条目解析失败，跳过对比：%s" % exc, file=sys.stderr)
                diffs = []
            if not diffs:
                print("全部字段一致", file=sys.stderr)
            for path, a, b, kind in diffs:
                print("[%s] %s\n    新: %s\n    旧: %s" % (kind, path, a, b), file=sys.stderr)
        else:
            print("\n提示：index.html 中尚无 %s 条目，未做对比" % data["id"], file=sys.stderr)
        return 0

    # ---- 写入 ----
    if (meta["year"], meta["week"]) in ids:
        print("已是最新：%d年第%d周，index.html 无需更新" % (meta["year"], meta["week"]))
        return 0
    if int(re.search(r"\d+", data["issue"]).group(0)) in issues:
        print("已是最新：%s 已存在于 index.html" % data["issue"])
        return 0

    entry_js = build_entry(data)
    newline = detect_newline(html)
    try:
        new_html = insert_entry(html, entry_js, newline)
    except Exception as exc:  # noqa: BLE001
        print("写入失败（未修改 index.html）：%s" % exc, file=sys.stderr)
        return 1

    try:
        new_html, sans_added, serif_added = coverage_check(new_html, newline)
    except Exception as exc:  # noqa: BLE001
        print("警告：字形覆盖检查失败（数据仍写入）：%s" % exc, file=sys.stderr)
        sans_added = serif_added = 0

    INDEX_BAK = html_path.parent / (html_path.name + ".bak")
    INDEX_BAK.write_bytes(html_path.read_bytes())
    write_html(html_path, new_html, bom)
    print("已写入 %s：%d年第%d周（总第%d期），字形补齐 Sans %d / Serif %d" % (
        html_path, meta["year"], meta["week"], int(re.search(r"\d+", data["issue"]).group(0)),
        sans_added, serif_added))
    print("备份：%s" % INDEX_BAK)
    return 0


if __name__ == "__main__":
    sys.exit(main())
