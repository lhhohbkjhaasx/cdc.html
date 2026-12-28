#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""weather_api.py  v1
天气抓取引擎（跨平台 Python 版，本地服务与 GitHub Actions 共用同一实现）。
  数据来源：中国天气网 weather.com.cn（中国气象局公共气象服务）
    · 7 日预报        http://www.weather.com.cn/weather/{code}.shtml
    · 今日高低温/预警  http://d1.weather.com.cn/dingzhi/{code}.html
    · 实时湿度/AQI     http://d1.weather.com.cn/sk_2d/{code}.html
  产出：
    · <root>/.weather_cache.json —— 本地服务 /api/weather 直接返回
    · 最新 JSON 回注 index.html 的 /*__WEATHER__*/ 区（静态托管/直接打开也能看到）
    · 只对"页面字库尚未覆盖"的新字符下载字体子集，避免字形回退错乱
用法：
    python weather_api.py [--root 目录] [--html 路径] [--skip-inject]
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TZ_CN = timezone(timedelta(hours=8))   # 云端 runner 是 UTC，统一按东八区记录

CITIES = [
    ("北京", "101010100", "华北"), ("天津", "101030100", "华北"),
    ("石家庄", "101090101", "华北"), ("太原", "101100101", "华北"),
    ("哈尔滨", "101050101", "东北"), ("沈阳", "101070101", "东北"),
    ("西安", "101110101", "西北"), ("兰州", "101160101", "西北"),
    ("乌鲁木齐", "101130101", "西北"), ("成都", "101270101", "西南"),
    ("重庆", "101040100", "西南"), ("昆明", "101290101", "西南"),
    ("武汉", "101200101", "华中"), ("长沙", "101250101", "华中"),
    ("郑州", "101180101", "华中"), ("上海", "101020100", "华东"),
    ("南京", "101190101", "华东"), ("杭州", "101210101", "华东"),
    ("广州", "101280101", "华南"), ("深圳", "101280601", "华南"),
    ("南宁", "101300101", "华南"),
]

# Open-Meteo 全球可达备用源（GitHub Actions 海外 runner 访问 weather.com.cn 可能失败时回退）
CITY_COORDS = {
    "北京": (39.9042, 116.4074), "天津": (39.0842, 117.2009),
    "石家庄": (38.0428, 114.5149), "太原": (37.8706, 112.5489),
    "哈尔滨": (45.8038, 126.5350), "沈阳": (41.8057, 123.4315),
    "西安": (34.3416, 108.9398), "兰州": (36.0611, 103.8343),
    "乌鲁木齐": (43.8256, 87.6168), "成都": (30.5728, 104.0668),
    "重庆": (29.5630, 106.5516), "昆明": (25.0389, 102.7183),
    "武汉": (30.5928, 114.3055), "长沙": (28.2282, 112.9388),
    "郑州": (34.7466, 113.6253), "上海": (31.2304, 121.4737),
    "南京": (32.0603, 118.7969), "杭州": (30.2741, 120.1551),
    "广州": (23.1291, 113.2644), "深圳": (22.5431, 114.0579),
    "南宁": (22.8170, 108.3665),
}

# 中国气象局 weather.cma.cn 站点号（WMO 站号），逐城按经纬度校验误差 ≤ 65km：
# 天津=西青站、石家庄=鹿泉站、太原=榆次站、西安=鄠邑站、成都=双流站、
# 重庆=沙坪坝站、上海=徐家汇站、长沙=长沙市站，均为该市官方代表站。
CMA_STATIONS = {
    "北京": "54511", "天津": "54527", "石家庄": "53698", "太原": "53776",
    "哈尔滨": "50953", "沈阳": "54342", "西安": "57132", "兰州": "52889",
    "乌鲁木齐": "51463", "成都": "56288", "重庆": "57516", "昆明": "56778",
    "武汉": "57494", "长沙": "57679", "郑州": "57083", "上海": "58367",
    "南京": "58238", "杭州": "58457", "广州": "59287", "深圳": "59493",
    "南宁": "59431",
}

# WMO 天气代码 → 中文天气现象（与中国天气网口径尽量对齐，供感冒指数估算）
WMO_WEATHER = {
    0: "晴", 1: "晴", 2: "多云", 3: "阴",
    45: "雾", 48: "雾",
    51: "小雨", 53: "小雨", 55: "中雨", 56: "冻雨", 57: "冻雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "小雪",
    80: "小雨", 81: "中雨", 82: "大雨", 85: "小雪", 86: "中雪",
    95: "雷阵雨", 96: "雷阵雨", 99: "雷阵雨",
}
_WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
_WIND_DIRS = ["北", "东北", "东", "东南", "南", "西南", "西", "西北"]


def wind_dir_cn(deg):
    return _WIND_DIRS[int((deg + 22.5) // 45) % 8]


def wind_level_kmh(kmh):
    for lv, b in enumerate([1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118]):
        if kmh < b:
            return lv
    return 12


def cn_day_label(dt, offset):
    special = "今天" if offset == 0 else "明天" if offset == 1 else \
        "后天" if offset == 2 else _WEEKDAY_CN[dt.weekday()]
    return f"{dt.day}日（{special}）"


def fetch_all_openmeteo():
    """Open-Meteo 备用源：海外 runner 访问 weather.com.cn 失败时兜底，输出结构与主源一致。"""
    results = []
    for name, _code, region in CITIES:
        lat, lon = CITY_COORDS[name]
        url = (f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
               f"&daily=weathercode,temperature_2m_max,temperature_2m_min,"
               f"relative_humidity_2m_max,windspeed_10m_max,winddirection_10m_dominant"
               f"&timezone=Asia%2FShanghai&forecast_days=7")
        try:
            obj = json.loads(get_utf8(url, timeout=30))
        except Exception as e:
            print(f"Open-Meteo 跳过 {name}：{e}", file=sys.stderr)
            continue
        daily = obj.get("daily") or {}
        times = daily.get("time") or []
        if not times:
            continue
        day_list = []
        for i, ds in enumerate(times):
            try:
                dt = datetime.strptime(ds, "%Y-%m-%d")
                wc = daily["weathercode"][i]
                weather = WMO_WEATHER.get(wc, "晴")
                high = float(daily["temperature_2m_max"][i])
                low = float(daily["temperature_2m_min"][i])
                hum = float(daily["relative_humidity_2m_max"][i])
                wl = wind_level_kmh(float(daily["windspeed_10m_max"][i]))
                wind_str = f"{wind_dir_cn(float(daily['winddirection_10m_dominant'][i]))} {wl}级"
            except (KeyError, TypeError, ValueError):
                continue
            calc = score_index(low, high, weather, wl, hum, False)
            day_list.append({
                "label": cn_day_label(dt, i), "weather": weather,
                "high": round(high), "low": round(low),
                "humidity": round(hum), "wind": wind_str,
                "index": calc["index"], "level": calc["level"],
                "label2": calc["label"], "color": calc["color"],
            })
        if day_list:
            results.append({"name": name, "region": region, "days": day_list})
        time.sleep(0.05)
    if not results:
        raise RuntimeError("Open-Meteo 备用源也全部抓取失败")
    return results


def get_utf8(url, referer=None, timeout=15, binary=False):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    if referer:
        req.add_header("Referer", referer)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    return data if binary else data.decode("utf-8", "ignore")


def extract_json(text):
    i = text.find("=")
    if i < 0:
        return None
    start = text.find("{", i)
    if start < 0:
        return None
    depth, end = 0, -1
    for k in range(start, len(text)):
        if text[k] == "{":
            depth += 1
        elif text[k] == "}":
            depth -= 1
            if depth == 0:
                end = k
                break
    return None if end < 0 else text[start:end + 1]


def get_field(json_text, key):
    m = re.search(r'"' + re.escape(key) + r'"\s*:\s*"([^"]*)"', json_text or "")
    return m.group(1) if m else ""


def parse_wind_level(ws):
    nums = [int(x) for x in re.findall(r"\d+", ws or "")]
    return max(nums) if nums else 0


def parse_weather_factor(wc):
    if re.search(r"雪", wc):
        return 12
    if re.search(r"雨夹雪|冻雨", wc):
        return 12
    if re.search(r"雨", wc):
        return 6
    if re.search(r"霾|沙尘|浮尘|扬沙", wc):
        return 4
    if re.search(r"雾", wc):
        return 3
    return 0


def estimate_humidity(weather):
    for pat, val in [(r"雾", 90), (r"雪|雨夹雪|冻雨", 85), (r"雨", 80),
                     (r"阴|多云", 65), (r"霾|沙尘|浮尘|扬沙", 55), (r"晴", 40)]:
        if re.search(pat, weather):
            return val
    return 55


def score_index(low, high, weather, wind, humidity, has_alarm):
    t = 0 if low >= 20 else 8 if low >= 15 else 16 if low >= 10 else \
        24 if low >= 5 else 32 if low >= 0 else 40 if low >= -5 else 48
    swing = high - low
    s = 10 if swing >= 12 else 6 if swing >= 8 else 3 if swing >= 5 else 0
    h = 12 if humidity < 30 else 8 if humidity < 40 else 4 if humidity < 50 else 0
    w = 10 if wind >= 5 else 7 if wind >= 4 else 4 if wind >= 3 else 0
    raw = t + s + h + w + parse_weather_factor(weather) + (8 if has_alarm else 0)
    idx = max(0, min(100, int(round(raw))))
    if idx <= 25:
        level, label, color = 1, "不易", "#2f9e6b"
    elif idx <= 45:
        level, label, color = 2, "较不易", "#6aa84f"
    elif idx <= 60:
        level, label, color = 3, "中等", "#c58b2b"
    elif idx <= 78:
        level, label, color = 4, "较易", "#c0562b"
    else:
        level, label, color = 5, "极易", "#b8362b"
    return {"index": idx, "level": level, "label": label, "color": color}


def get_7day(html):
    ul = re.search(r'(?s)<ul class="t clearfix">(.*?)</ul>', html)
    if not ul:
        return []
    days = []
    for li in re.finditer(r'(?s)<li class="sky[^"]*">(.*?)</li>', ul.group(1)):
        seg = li.group(1)

        def grab(pat, s=seg):
            m = re.search(pat, s)
            return m.group(1) if m else ""

        tem = grab(r'(?s)<p class="tem">(.*?)</p>')
        win_i = grab(r'(?s)<p class="win">.*?<i>(.*?)</i>').strip()
        win_dir = grab(r'(?s)<p class="win">.*?<span title="([^"]+)"')
        win = f"{win_dir} {win_i}" if win_dir else win_i
        days.append({
            "label": grab(r"<h1>([^<]*)</h1>"),
            "weather": grab(r'class="wea"[^>]*>([^<]*)<'),
            "high": grab(r"<span>([^<]*)</span>", tem),
            "low": grab(r"<i>([^<]*)</i>", tem),
            "wind": win or "微风",
        })
    return days


def fetch_cma_all():
    """中国气象局 weather.cma.cn 官方 7 日预报（首选主源）。"""
    results = []
    for name, _code, region in CITIES:
        sid = CMA_STATIONS.get(name)
        if not sid:
            continue
        try:
            obj = json.loads(get_utf8(
                f"https://weather.cma.cn/api/weather/view?stationid={sid}",
                "https://weather.cma.cn/", timeout=25))
            pack = obj.get("data") or {}
            daily = pack.get("daily") or []
            has_alarm = bool(pack.get("alarm"))
            # 个别站点数据会长期不更新，首日偏离今天超过 1 天即视为陈旧，交给备用源
            if not daily:
                continue
            first_day = datetime.strptime(daily[0]["date"], "%Y/%m/%d").date()
            if abs((first_day - datetime.now(TZ_CN).date()).days) > 1:
                continue
        except Exception:
            continue
        day_list = []
        for i, d in enumerate(daily[:7]):
            try:
                dt = datetime.strptime(d["date"], "%Y/%m/%d")
                high = float(d["high"])
                low = float(d["low"])
                weather = (d.get("dayText") or "晴").strip()
                wind_dir = (d.get("dayWindDirection") or "").strip()
                wind_scale = (d.get("dayWindScale") or "").strip()
                wl = parse_wind_level(wind_scale)
                wind_str = " ".join(x for x in (wind_dir, wind_scale) if x) or "微风"
                hum = estimate_humidity(weather)
            except (KeyError, TypeError, ValueError):
                continue
            calc = score_index(low, high, weather, wl, hum, i == 0 and has_alarm)
            day_list.append({
                "label": cn_day_label(dt, i), "weather": weather,
                "high": round(high), "low": round(low),
                "humidity": round(hum), "wind": wind_str,
                "index": calc["index"], "level": calc["level"],
                "label2": calc["label"], "color": calc["color"],
            })
        if day_list:
            results.append({"name": name, "region": region, "days": day_list})
        time.sleep(0.05)
    if not results:
        raise RuntimeError("气象局源全部抓取失败")
    return results


def fetch_cn_all():
    results = []
    skipped = []
    for name, code, region in CITIES:
        days7, dz, dz_raw, today_hum = None, None, None, None
        try:
            days7 = get_7day(get_utf8(f"http://www.weather.com.cn/weather/{code}.shtml",
                                      "http://www.weather.com.cn/"))
        except Exception:
            pass
        try:
            dz_raw = get_utf8(f"http://d1.weather.com.cn/dingzhi/{code}.html",
                              "http://www.weather.com.cn/")
            dz = json.loads(extract_json(dz_raw)).get("weatherinfo", {})
        except Exception:
            dz, dz_raw = None, None
        try:
            sk_json = extract_json(get_utf8(f"http://d1.weather.com.cn/sk_2d/{code}.html",
                                            "http://www.weather.com.cn/"))
            sd = get_field(sk_json, "SD")
            if sd:
                today_hum = float(re.sub(r"[^0-9.]", "", sd))
        except Exception:
            pass
        time.sleep(0.12)
        if not days7:
            skipped.append(name)
            continue

        today_high = dz.get("temp", "") if dz else ""
        today_low = dz.get("tempn", "") if dz else ""
        has_alarm = bool(dz_raw and re.search(r"大风|寒潮|降温|暴雪|冰冻", dz_raw))

        day_list = []
        for d, day in enumerate(days7):
            low_raw = today_low if (d == 0 and today_low) else day["low"]
            high_raw = today_high if (d == 0 and today_high) else day["high"]
            low = float(re.sub(r"[^0-9.\-]", "", low_raw))
            high = float(re.sub(r"[^0-9.\-]", "", high_raw))
            wind = parse_wind_level(day["wind"])
            hum = today_hum if (d == 0 and today_hum is not None) else estimate_humidity(day["weather"])
            calc = score_index(low, high, day["weather"], wind, hum, d == 0 and has_alarm)
            day_list.append({
                "label": day["label"], "weather": day["weather"],
                "high": round(high), "low": round(low),
                "humidity": round(hum), "wind": day["wind"],
                "index": calc["index"], "level": calc["level"],
                "label2": calc["label"], "color": calc["color"],
            })
        results.append({"name": name, "region": region, "days": day_list})
    if skipped:
        print("中国天气网不可用 %d/%d 城（首例：%s），由备用源补齐"
              % (len(skipped), len(CITIES), skipped[0]), file=sys.stderr)
    return results


def fetch_all():
    """按 气象局 → 中国天气网 → Open-Meteo 的顺序按城市补齐，并返回真实数据来源。"""
    merged, sources = [], []
    for label, fn in (("中国气象局 weather.cma.cn", fetch_cma_all),
                      ("中国天气网 weather.com.cn", fetch_cn_all)):
        have = {r["name"] for r in merged}
        if len(have) >= len(CITIES):
            break
        try:
            rows = [r for r in fn() if r["name"] not in have]
        except Exception:
            rows = []
        if rows:
            merged += rows
            sources.append(label)
    if len(merged) < len(CITIES):
        have = {r["name"] for r in merged}
        try:
            rows = [r for r in fetch_all_openmeteo() if r["name"] not in have]
        except Exception:
            rows = []
        if rows:
            merged += rows
            sources.append("Open-Meteo 全球源")
    order = {c[0]: i for i, c in enumerate(CITIES)}
    merged.sort(key=lambda r: order.get(r["name"], 999))
    if not merged:
        raise RuntimeError("所有天气数据源均抓取失败")
    src = " + ".join(sources)
    if len(sources) > 1:
        src += "（按城市混合回退）"
    return merged, src


def dumps_js(payload):
    # 与历史内嵌数据保持一致：中文不转义，但转义 HTML 敏感字符
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            .replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e"))


def inject_html(html_path, json_text):
    anchor = "/* ======================= 数据区结束 ======================= */"
    html = html_path.read_text(encoding="utf-8")
    if anchor not in html:
        return False
    block = f"/*__WEATHER__*/\nwindow.WEATHER_DATA = {json_text};\n"
    if "/*__WEATHER__*/" in html:
        html = re.sub(r"(?s)/\*__WEATHER__\*/.*?(?=" + re.escape(anchor) + ")",
                      lambda _: block, html, count=1)
    else:
        html = html.replace(anchor, block + "\n" + anchor, 1)
    html_path.write_text(html, encoding="utf-8", newline="")
    return True


def covered_codes(html, family):
    cov = set()
    pat = r"@font-face\{font-family:'" + re.escape(family) + r"';[^}]*unicode-range:([^;}]+)"
    for m in re.finditer(pat, html):
        for rng in m.group(1).split(","):
            rng = rng.strip()
            mm = re.match(r"^U\+([0-9A-Fa-f]+)-([0-9A-Fa-f]+)$", rng)
            if mm:
                cov.update(range(int(mm.group(1), 16), int(mm.group(2), 16) + 1))
            else:
                mm = re.match(r"^U\+([0-9A-Fa-f]+)$", rng)
                if mm:
                    cov.add(int(mm.group(1), 16))
    return cov


def add_glyph_faces(html, family, codes):
    """返回 (新 html, 实际补齐字数)。网络失败仅告警，不阻断。"""
    if not codes:
        return html, 0
    added = 0
    fam = family.replace(" ", "+")
    # Noto Serif SC 不支持 100..900 区间（会 400），只取 900
    weight = "100..900" if family == "Noto Sans SC" else "900"
    weight_css = "100 900" if family == "Noto Sans SC" else "900"
    for i in range(0, len(codes), 150):
        chunk = codes[i:i + 150]
        chars = "".join(chr(c) for c in chunk)
        enc = urllib.parse.quote(chars)
        try:
            css = get_utf8(f"https://fonts.googleapis.com/css2?family={fam}:wght@{weight}&text={enc}",
                           timeout=45)
            m = re.search(r"url\((https://[^)]+)\)", css)
            if not m:
                break
            data = get_utf8(m.group(1), timeout=45, binary=True)
        except Exception as e:
            print(f"补字失败（{family}，仅告警）：{e}", file=sys.stderr)
            break
        import base64
        b64 = base64.b64encode(data).decode("ascii")
        rng = ",".join("U+%X" % c for c in chunk)
        face = ("@font-face{font-family:'%s';font-style:normal;font-weight:%s;font-display:swap;"
                "src:url(data:font/woff2;base64,%s) format('woff2');unicode-range:%s;}\n"
                % (family, weight_css, b64, rng))
        idx = html.find("@font-face{font-family:'Noto Sans SC'")
        if idx < 0:
            break
        html = html[:idx] + face + html[idx:]
        added += len(chunk)
    return html, added


def ensure_glyphs(html_path, json_text):
    html = html_path.read_text(encoding="utf-8")
    orig = html
    sans = covered_codes(html, "Noto Sans SC")
    serif = covered_codes(html, "Noto Serif SC")
    need = sorted({ord(c) for c in json_text if ord(c) >= 128})
    html, a1 = add_glyph_faces(html, "Noto Sans SC", [c for c in need if c not in sans])
    html, a2 = add_glyph_faces(html, "Noto Serif SC", [c for c in need if c not in serif])
    if html != orig:
        html_path.write_text(html, encoding="utf-8", newline="")
    return a1, a2


def main():
    ap = argparse.ArgumentParser(description="天气爬虫：抓取 → 缓存 → 回注 index.html → 补字形")
    ap.add_argument("--root", default=str(BASE_DIR))
    ap.add_argument("--html", default="")
    ap.add_argument("--skip-inject", action="store_true")
    args = ap.parse_args()
    root = Path(args.root)
    html_path = Path(args.html) if args.html else root / "index.html"

    cities, source = fetch_all()
    payload = {
        "source": source,
        "fetched": datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M"),
        "note": "指数依据每日最低气温、昼夜温差、空气湿度、风力与天气现象综合估算；未来日期湿度按天气现象估算，仅供生活参考，不构成医学建议。",
        "defaultCity": "北京",
        "cities": cities,
    }
    json_text = dumps_js(payload)

    cache = root / ".weather_cache.json"
    tmp = root / ".weather_cache.json.tmp"
    try:
        tmp.write_text(json_text, encoding="utf-8")
        os.replace(tmp, cache)
    except OSError:
        cache.write_text(json_text, encoding="utf-8")

    injected = False
    if not args.skip_inject and html_path.exists():
        injected = inject_html(html_path, json_text)

    a1 = a2 = 0
    if injected:
        a1, a2 = ensure_glyphs(html_path, json_text)

    print(f"weather_api: 已更新 {len(payload['cities'])} 城 × 7 日，回注 {injected}，补字 sans {a1} / serif {a2}")


if __name__ == "__main__":
    main()
