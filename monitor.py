#!/usr/bin/env python3
"""Hurtigruten 港到港（havn til havn）余票监控，多客户版。

只查询、只发提醒，不会自动下单。
接口：POST https://www.hurtigruten.com/nellie-coastal-v2/api/availability
（官网 /nb-no/havn-til-havn 搜索页自己用的接口）

客户配置不放进仓库：
  - GitHub Actions 里从 Secret `CUSTOMERS_JSON` 读取（JSON 原文或 base64 均可）
  - 本地运行时读取 customers.json（已加入 .gitignore）
格式见 customers.example.json。

用法：
  python monitor.py check              正常查询一次
  python monitor.py test-notify C001   给某个客户的所有渠道发一条测试提醒
  python monitor.py test-notify admin  给管理员渠道发一条测试提醒
  python monitor.py list               列出客户（只打印编号和行程，不打印联系方式）
  python monitor.py selftest [日期]    用一个内置示例行程查一次官网，确认接口还能用（不发任何提醒）
"""
import base64
import datetime as dt
import json
import os
import random
import smtplib
import ssl
import sys
import time
from email.mime.text import MIMEText
from email.utils import formatdate
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
STATE_FILE = Path(os.environ.get("STATE_FILE") or HERE / "state" / "state.json")
IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"

API = "https://www.hurtigruten.com/nellie-coastal-v2/api/availability"
SEARCH_PAGE = "https://www.hurtigruten.com/nb-no/havn-til-havn"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")

# 舱型代码 -> (中文说明, 优先级，越小越想要)
CATEGORY_INFO = {
    "PolarInside": ("内舱 Polar（无窗，最便宜，常见上下铺/两张单人床）", 1),
    "PolarOutside": ("外舱 Polar（有窗）", 2),
    "ArcticSuperior": ("高级外舱 Arctic Superior（有窗，较贵）", 3),
    "ExpeditionSuite": ("套房 Expedition Suite（很贵）", 5),
    "DECK": ("无舱位 / 大厅座位（deck space）", 4),
}
DEFAULT_CATEGORIES = ["PolarInside", "PolarOutside", "ArcticSuperior", "DECK"]

# 海达路德沿海航线全部 35 个港口，按南→北顺序（代码取自官网港到港页面自己的港口列表，2026-12-10）
# 代码: (挪威语名, 中文名)
PORTS = {
    "BGO": ("Bergen", "卑尔根"), "FRO": ("Florø", "弗洛勒"), "MAL": ("Måløy", "莫洛伊"),
    "TVK": ("Torvik", "托尔维克"), "GEI": ("Geiranger", "盖朗厄尔（仅夏季）"), "AES": ("Ålesund", "奥勒松"),
    "MOL": ("Molde", "莫尔德"), "KSU": ("Kristiansund", "克里斯蒂安松"), "TRD": ("Trondheim", "特隆赫姆"),
    "RVK": ("Rørvik", "勒维克"), "BNN": ("Brønnøysund", "布伦讷于松"), "SSJ": ("Sandnessjøen", "桑德内斯舍恩"),
    "NES": ("Nesna", "内斯纳"), "ORS": ("Ørnes", "厄尔内斯"), "BOO": ("Bodø", "博德"),
    "STU": ("Stamsund", "斯坦松德（罗弗敦）"), "SVJ": ("Svolvær", "斯沃尔维尔（罗弗敦）"),
    "SKN": ("Stokmarknes", "斯托克马克内斯"), "SRD": ("Sortland", "索特兰"), "RIN": ("Risøyhamn", "里索伊哈姆"),
    "HRD": ("Harstad", "哈尔斯塔"), "FNS": ("Finnsnes", "芬斯内斯"), "TOS": ("Tromsø", "特罗姆瑟"),
    "SRY": ("Skjervøy", "谢尔沃于"), "OKD": ("Øksfjord", "厄克斯峡湾"), "HFT": ("Hammerfest", "哈默菲斯特"),
    "HVS": ("Havøysund", "哈沃于松"), "HVG": ("Honningsvåg", "霍宁斯沃格（北角）"), "KJD": ("Kjøllefjord", "谢勒峡湾"),
    "MEH": ("Mehamn", "梅哈姆"), "BVG": ("Berlevåg", "贝勒沃格"), "BJF": ("Båtsfjord", "博茨峡湾"),
    "VRD": ("Vardø", "瓦尔德"), "VDS": ("Vadsø", "瓦德瑟"), "KKN": ("Kirkenes", "希尔克内斯"),
}
PORT_NAMES = {k: v[0] for k, v in PORTS.items()}

FAIL_ALERT_AFTER = int(os.environ.get("FAIL_ALERT_AFTER") or 3)   # 连续失败几次后告警
FAIL_ALERT_EVERY = int(os.environ.get("FAIL_ALERT_EVERY") or 18)  # 之后每隔几次再提醒一次


def oslo_offset(day: dt.date) -> dt.timedelta:
    """挪威时区偏移：3 月最后一个周日到 10 月最后一个周日为夏令时 UTC+2，其余 UTC+1。"""
    def last_sunday(month):
        d = dt.date(day.year, month, 31)
        return d - dt.timedelta(days=(d.weekday() + 1) % 7)
    summer = last_sunday(3) <= day < last_sunday(10)
    return dt.timedelta(hours=2 if summer else 1)


def log(msg):
    print(msg, flush=True)


def mask(value):
    """在 GitHub Actions 日志里隐藏敏感值（公开仓库的运行日志所有人可见）。"""
    if IN_ACTIONS and value:
        print(f"::add-mask::{value}", flush=True)


# ---------------------------------------------------------------- 客户配置

def load_customers():
    raw = os.environ.get("CUSTOMERS_JSON", "").strip()
    if not raw:
        local = HERE / "customers.json"
        if not local.exists():
            return []
        raw = local.read_text(encoding="utf-8")
    if not raw.lstrip().startswith(("[", "{")):
        raw = base64.b64decode(raw).decode("utf-8")
    data = json.loads(raw)
    customers = data["customers"] if isinstance(data, dict) else data
    for c in customers:
        for v in _sensitive_values(c.get("notify", {})):
            mask(v)
        c.setdefault("adults", 2)
        c.setdefault("categories", DEFAULT_CATEGORIES)
        c["dates"] = sorted(c["dates"])
        c.setdefault("expires", c["dates"][-1])
    return customers


def _sensitive_values(notify):
    for k, v in notify.items():
        for item in (v if isinstance(v, list) else [v]):
            if isinstance(item, str) and item:
                yield item


def is_active(c, today):
    if c.get("paused"):
        return False
    if today.isoformat() > c["expires"]:
        return False
    if all(d < today.isoformat() for d in c["dates"]):
        return False
    return True


def route_name(r):
    return r.get("name") or f"{PORT_NAMES.get(r['from'], r['from'])}→{PORT_NAMES.get(r['to'], r['to'])}"


# ---------------------------------------------------------------- 查询

def pax(n):
    return {"adults": n, "children": 0, "infants": 0, "companions": 0,
            "students": 0, "seniors": 0, "militaryServicePersons": 0,
            "wheelchairs": 0, "pets": 0}


def utc_midnight(day: dt.date):
    return (dt.datetime.combine(day, dt.time()) - oslo_offset(day)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def build_body(frm, to, adults, deck, first: dt.date, last: dt.date):
    # 和官网一样：起止都是挪威本地午夜，换成 UTC；前后各多查一天保险
    p = pax(adults)
    return {
        "searchInterval": "day", "locale": "nb-no",
        "automaticPromotionCode": None, "promotionCode": None,
        "fromDate": utc_midnight(first - dt.timedelta(days=1)),
        "toDate": utc_midnight(last + dt.timedelta(days=2)),
        "isReturnTrip": False, "isViaKirkenes": False,
        "fromPort": frm, "toPort": to,
        "deckspaces": p if deck else None,
        "cabins": [] if deck else [p],
        "vehicles": {"cars": 0, "motorcycles": 0},
        "requestType": "voyage",
    }


class Fetcher:
    """先用普通 HTTP 请求；被拦了就改用无头浏览器在官网页面里调用同一个接口。"""

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA, "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": "https://www.hurtigruten.com",
            "Referer": SEARCH_PAGE + "/bestilling",
            "Accept-Language": "nb-NO,nb;q=0.9,en;q=0.8",
        })
        self.browser_page = None
        self._pw = None
        self.requests_made = 0

    def post(self, body):
        if self.requests_made:
            time.sleep(random.uniform(1.5, 4.0))  # 请求之间留间隔，别像机器一样连发
        self.requests_made += 1
        if self.browser_page is None:
            try:
                r = self.s.post(API, json=body, timeout=30)
                if r.status_code == 200:
                    return r.json()
                if r.status_code == 429:
                    raise RuntimeError("被官网限流（HTTP 429），本轮停止")
                log(f"[http] status {r.status_code}")
            except requests.RequestException as e:
                log(f"[http] {type(e).__name__}")
            except ValueError:
                log("[http] 返回的不是 JSON")
            if os.environ.get("USE_BROWSER") != "true":
                raise RuntimeError("普通请求失败；如持续出现，在仓库 Variables 里加 USE_BROWSER=true")
            self._open_browser()
        return self.browser_page.evaluate(
            """async (b) => {
                const r = await fetch('/nellie-coastal-v2/api/availability', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(b)});
                if (!r.ok) throw new Error('HTTP ' + r.status);
                return await r.json();
            }""", body)

    def _open_browser(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        browser = self._pw.chromium.launch()
        page = browser.new_page(user_agent=UA, locale="nb-NO")
        page.goto(SEARCH_PAGE, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        self.browser_page = page

    def close(self):
        if self._pw:
            self._pw.stop()


def local_time(iso):
    t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    t = t + oslo_offset(t.date())
    return t.strftime("%Y-%m-%d"), t.strftime("%H:%M")


def fetch_all(fetcher, customers):
    """把所有客户的需求合并：同一航线+人数+舱/大厅只查一次，日期取并集。"""
    groups = {}
    for c in customers:
        deck_wanted = "DECK" in c["categories"]
        cabin_wanted = any(cat != "DECK" for cat in c["categories"])
        for r in c["routes"]:
            for deck, wanted in ((False, cabin_wanted), (True, deck_wanted)):
                if wanted:
                    groups.setdefault((r["from"], r["to"], c["adults"], deck), set()).update(c["dates"])

    voyages = {}  # (from, to, adults, deck) -> list of voyages
    for (frm, to, adults, deck), dates in groups.items():
        ds = sorted(dt.date.fromisoformat(d) for d in dates)
        # 日期跨度太大就分段查，单次请求不超过 31 天
        result, start = [], ds[0]
        while start <= ds[-1]:
            end = min(ds[-1], start + dt.timedelta(days=30))
            if any(start <= d <= end for d in ds):
                result.extend(fetcher.post(build_body(frm, to, adults, deck, start, end)))
            start = end + dt.timedelta(days=1)
        voyages[(frm, to, adults, deck)] = result
    return voyages


def hits_for(c, voyages):
    wanted_dates = set(c["dates"])
    wanted_cats = set(c["categories"])
    hits = []
    for r in c["routes"]:
        for deck in (False, True):
            for v in voyages.get((r["from"], r["to"], c["adults"], deck), []):
                day, hhmm = local_time(v["departureDateTime"])
                if day not in wanted_dates:
                    continue
                base = {"route": route_name(r), "date": day, "time": hhmm,
                        "ship": v.get("shipName", ""), "arrive": " ".join(local_time(v["arrivalDateTime"]))}
                if deck:
                    if "DECK" in wanted_cats and v.get("price") is not None:
                        hits.append({**base, "cat": "DECK", "price": v.get("price")})
                else:
                    for cp in v.get("categoryPrices", []):
                        if cp.get("isAvailable") and cp["cabinCategory"] in wanted_cats:
                            hits.append({**base, "cat": cp["cabinCategory"], "price": cp.get("price")})
    hits.sort(key=lambda h: (CATEGORY_INFO.get(h["cat"], ("", 9))[1], h["price"] or 0, h["route"], h["date"]))
    return hits


def hit_key(h):
    return f"{h['route']}|{h['date']}|{h['time']}|{h['cat']}"


# ---------------------------------------------------------------- 通知渠道

def send_mail(to, subject, body):
    host = os.environ.get("SMTP_HOST") or "smtp.gmail.com"
    port = int(os.environ.get("SMTP_PORT") or "465")
    user = os.environ["SMTP_USER"]
    pwd = os.environ["SMTP_PASS"].replace(" ", "")
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = ", ".join(to)
    msg["Date"] = formatdate(localtime=True)
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as s:
            s.login(user, pwd)
            s.sendmail(user, to, msg.as_string())
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls(context=ctx)
            s.login(user, pwd)
            s.sendmail(user, to, msg.as_string())


def send_serverchan(sendkey, title, body):
    # Server酱 Turbo：https://sct.ftqq.com ，推送到微信“方糖”服务号
    if sendkey.startswith("sctp"):  # Server酱³ 的 key
        uid = sendkey[4:].split("t")[0]
        url = f"https://{uid}.push.ft07.com/send/{sendkey}.send"
    else:
        url = f"https://sctapi.ftqq.com/{sendkey}.send"
    r = requests.post(url, data={"title": title[:32], "desp": body.replace("\n", "\n\n")}, timeout=20)
    r.raise_for_status()
    if r.json().get("code") not in (0, None):
        raise RuntimeError(f"Server酱返回 code={r.json().get('code')}")


def send_pushplus(token, title, body):
    # PushPlus：https://www.pushplus.plus ，推送到微信公众号消息
    r = requests.post("https://www.pushplus.plus/send",
                      json={"token": token, "title": title, "content": body, "template": "txt"}, timeout=20)
    r.raise_for_status()
    if r.json().get("code") != 200:
        raise RuntimeError(f"PushPlus返回 code={r.json().get('code')}")


def send_wecom(key_or_url, title, body):
    # 企业微信群机器人 webhook
    url = key_or_url if key_or_url.startswith("http") else \
        f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={key_or_url}"
    r = requests.post(url, json={"msgtype": "text", "text": {"content": f"{title}\n\n{body}"[:2000]}}, timeout=20)
    r.raise_for_status()
    if r.json().get("errcode") != 0:
        raise RuntimeError(f"企业微信返回 errcode={r.json().get('errcode')}")


def notify(who, channels, title, body):
    """发到所有配置的渠道。某个渠道失败不影响其他渠道；至少一个成功才算送达。"""
    ok, errors = 0, []
    senders = {
        "email": lambda v: send_mail(v if isinstance(v, list) else [v], title, body),
        "serverchan": lambda v: send_serverchan(v, title, body),
        "pushplus": lambda v: send_pushplus(v, title, body),
        "wecom": lambda v: send_wecom(v, title, body),
    }
    for name, value in channels.items():
        if not value or name not in senders:
            continue
        if name == "email" and not os.environ.get("SMTP_PASS"):
            errors.append("email: 未配置 SMTP_USER/SMTP_PASS")
            log(f"  [{who}] email 跳过：未配置 SMTP_USER/SMTP_PASS")
            continue
        try:
            senders[name](value)
            ok += 1
            log(f"  [{who}] {name} 已发送")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {type(e).__name__}")
            log(f"  [{who}] {name} 发送失败：{type(e).__name__}")
    return ok > 0, errors


def admin_channels():
    raw = os.environ.get("ADMIN_NOTIFY", "").strip()
    if raw:
        ch = json.loads(raw)
        for v in _sensitive_values(ch):
            mask(v)
        return ch
    return {"email": [os.environ["SMTP_USER"]]} if os.environ.get("SMTP_USER") else {}


def describe(hits, adults):
    lines = []
    for h in hits:
        name = CATEGORY_INFO.get(h["cat"], (h["cat"],))[0]
        lines.append(f"• 【{h['route']}】{name}\n  {h['date']} {h['time']} 出发 → {h['arrive']} 到达"
                     f"（{h['ship']}）\n  价格：{h['price']} NOK / 人（{adults} 人）")
    return "\n\n".join(lines)


def alert_text(c, new):
    best = new[0]
    short = CATEGORY_INFO.get(best["cat"], (best["cat"],))[0].split("（")[0]
    title = f"【有票】{best['route']} {best['date'][5:]} {short} {best['price']}NOK"
    body = (f"监控到可订舱位（{c['adults']} 人）：\n\n" + describe(new, c["adults"]) +
            "\n\n请尽快到官网下单（余票可能很快被订走）：\n" + SEARCH_PAGE +
            "\n\n提示：选好航次后，下一步选舱时可以看床型（上下铺 / 双床）。"
            "\n\n—— 本提醒由余票监控自动发送，只提醒不下单，不保证一定能订到。")
    return title, body


# ---------------------------------------------------------------- 状态

def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except ValueError:
            log("state.json 损坏，重新开始")
    return {}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- 主流程

def check(customers):
    today = dt.date.today()
    state = load_state()
    cstate = state.setdefault("customers", {})
    active = [c for c in customers if is_active(c, today)]
    log(f"客户 {len(customers)} 个，监控中 {len(active)} 个")
    if not active:
        save_state(state)
        return

    # 定时任务大家都在整点附近跑，随机推迟一点，避免固定节奏
    jitter = float(os.environ.get("JITTER_MAX_SECONDS") or 0)
    if jitter:
        time.sleep(random.uniform(0, jitter))

    f = Fetcher()
    try:
        voyages = fetch_all(f, active)
    except Exception as e:  # noqa: BLE001
        state["fail_streak"] = state.get("fail_streak", 0) + 1
        n = state["fail_streak"]
        log(f"查询失败（连续第 {n} 次）：{e}")
        if n == FAIL_ALERT_AFTER or (n > FAIL_ALERT_AFTER and (n - FAIL_ALERT_AFTER) % FAIL_ALERT_EVERY == 0):
            notify("admin", admin_channels(), f"【监控异常】连续 {n} 次查询失败",
                   f"最近一次错误：{e}\n\n可能是官网改版或限流。检查 GitHub Actions 日志。")
        save_state(state)
        sys.exit(1)
    finally:
        f.close()
    log(f"本轮请求官网 {f.requests_made} 次")

    if state.get("fail_streak", 0) >= FAIL_ALERT_AFTER:
        notify("admin", admin_channels(), "【监控恢复】查询已恢复正常",
               f"之前连续失败 {state['fail_streak']} 次，现已恢复。")
    state["fail_streak"] = 0
    state["last_ok"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

    for c in active:
        cid = c["id"]
        st = cstate.setdefault(cid, {"seen": {}, "alerts": 0})
        hits = hits_for(c, voyages)
        prev = st["seen"]
        new = [h for h in hits if hit_key(h) not in prev or (h["price"] or 0) < (prev[hit_key(h)] or 0)]
        log(f"[{cid}] 可订 {len(hits)} 项，新出现 {len(new)} 项")
        delivered = True
        if new:
            max_alerts = c.get("max_alerts") or 0
            if max_alerts and st["alerts"] >= max_alerts:
                log(f"[{cid}] 已达提醒上限 {max_alerts} 次，不再发送")
            else:
                title, body = alert_text(c, new)
                delivered, errors = notify(cid, c.get("notify", {}), title, body)
                if delivered:
                    st["alerts"] += 1
                    st["last_alert"] = state["last_ok"]
                else:
                    notify("admin", admin_channels(), f"【发送失败】客户 {cid} 有票但提醒没发出去",
                           "失败渠道：" + "; ".join(errors) + "\n\n" + body)
        # 没送达就不记为“已提醒”，下一轮重试
        if delivered:
            st["seen"] = {hit_key(h): h["price"] for h in hits}

    # 清理已删除客户的状态
    ids = {c["id"] for c in customers}
    for cid in list(cstate):
        if cid not in ids:
            del cstate[cid]
    save_state(state)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    customers = load_customers()

    if mode == "list":
        today = dt.date.today()
        for c in customers:
            routes = "、".join(route_name(r) for r in c["routes"])
            status = "监控中" if is_active(c, today) else "已停"
            log(f"{c['id']}  {status}  {routes}  {','.join(c['dates'])}  {c['adults']}人  "
                f"{'/'.join(c['categories'])}  渠道：{','.join(k for k, v in c.get('notify', {}).items() if v)}")
        return

    if mode == "test-notify":
        target = sys.argv[2] if len(sys.argv) > 2 else "admin"
        if target == "admin":
            channels = admin_channels()
        else:
            match = [c for c in customers if c["id"] == target]
            if not match:
                sys.exit(f"找不到客户 {target}")
            channels = match[0].get("notify", {})
        ok, errors = notify(target, channels, "【测试】余票监控提醒已连通",
                            "这是一条测试消息。收到说明提醒渠道没问题，有票时会通过这里通知你。")
        log("测试消息已发送" if ok else f"测试失败：{errors}")
        sys.exit(0 if ok else 1)

    if mode == "selftest":
        # 参数可写：日期、航线（如 BGO-TRD）、或 航线@日期（如 BGO-TRD@2027-01-15）
        arg = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] != "admin" else ""
        route, _, day = arg.rpartition("@") if "@" in arg else (("", "", arg) if arg[:2] == "20" else (arg, "", ""))
        day = day or (dt.date.today() + dt.timedelta(days=60)).isoformat()
        frm, _, to = (route or "TOS-SVJ").upper().partition("-")
        sample = {"id": "SELFTEST", "routes": [{"from": frm, "to": to}], "dates": [day],
                  "adults": 2, "categories": DEFAULT_CATEGORIES}
        f = Fetcher()
        try:
            voyages = fetch_all(f, [sample])
            hits = hits_for(sample, voyages)
        finally:
            f.close()
        log(f"接口正常：{route_name(sample['routes'][0])} {day} 请求 {f.requests_made} 次，"
            f"返回航次 {sum(len(v) for v in voyages.values())} 个，可订 {len(hits)} 项")
        for h in hits:
            log(f"  {h['cat']} {h['time']} {h['price']} NOK")
        return

    check(customers)


if __name__ == "__main__":
    main()
