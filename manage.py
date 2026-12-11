#!/usr/bin/env python3
"""接单管理小工具（在自己电脑上运行，客户资料只存在本地 customers.json，不进仓库）。

  python manage.py add              按问卷一步步录入新客户
  python manage.py list             查看所有客户
  python manage.py pause C001       暂停（客户已订到 / 退款）
  python manage.py resume C001      恢复
  python manage.py remove C001      删除
  python manage.py push             把 customers.json 上传到 GitHub Secret CUSTOMERS_JSON
                                    （需要已安装并登录 GitHub CLI：gh auth login）

改完记得 push，云端监控才会生效。
"""
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILE = HERE / "customers.json"
sys.path.insert(0, str(HERE))
from monitor import PORTS as _PORTS  # noqa: E402


def _plain(name):
    t = name.strip().lower()
    for a, b in (("ø", "o"), ("oe", "o"), ("æ", "ae"), ("å", "a"), ("aa", "a")):
        t = t.replace(a, b)
    return t


# 港口名（挪威语、去掉特殊字母的写法、中文）→ 代码
PORTS = {}
for _code, (_no, _zh) in _PORTS.items():
    PORTS[_plain(_no)] = _code
    PORTS[_zh.split("（")[0]] = _code
    PORTS[_code.lower()] = _code
PORTS["北角"] = "HVG"
CATS = {"1": "PolarInside", "2": "PolarOutside", "3": "ArcticSuperior", "4": "ExpeditionSuite", "5": "DECK"}


def load():
    return json.loads(FILE.read_text(encoding="utf-8")) if FILE.exists() else {"customers": []}


def save(data):
    FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已保存到 {FILE.name}。记得运行 python manage.py push 同步到云端。")


def ask(q, default=""):
    a = input(f"{q}{f' [{default}]' if default else ''}：").strip()
    return a or default


def port(name):
    code = PORTS.get(_plain(name)) or PORTS.get(name.strip())
    if not code:
        sys.exit(f"不认识的港口：{name}。可用港口：" + "、".join(f"{v[1].split('（')[0]}({k})" for k, v in _PORTS.items()))
    return code


def add():
    data = load()
    n = len(data["customers"]) + 1
    cid = ask("客户编号", f"C{n:03d}")
    note = ask("备注（小红书昵称、订单号、金额，只你自己看）")
    routes = []
    print("航线：每行一段，起点和终点用空格隔开，中文/挪威语/代码都行，如 “特罗姆瑟 斯沃尔维尔”、“Tromso Svolvaer”、“TOS SVJ”，空行结束")
    while True:
        line = input("  航线：").strip()
        if not line:
            break
        a, b = line.split()[:2]
        routes.append({"from": port(a), "to": port(b)})
    print("盯哪家：1 海达路德 Hurtigruten  2 哈维拉 Havila  3 两家都盯")
    operators = {"1": ["hurtigruten"], "2": ["havila"], "3": ["hurtigruten", "havila"]}.get(ask("选择", "1"))
    if not operators:
        sys.exit("只能填 1、2 或 3")
    dates = [d.strip() for d in ask("出发日期（挪威当地，多个用逗号，如 2027-02-07,2027-02-08）").split(",") if d.strip()]
    for d in dates:
        dt.date.fromisoformat(d)
    adults = int(ask("人数（同住一间）", "2"))
    print("舱型：1 内舱无窗  2 外舱有窗  3 高级外舱  4 套房  5 大厅座位")
    print("  （Havila：1=Interior 内舱，2=Seaview 海景舱，4=套房，5=甲板位/躺椅；3 对 Havila 无效）")
    cats = [CATS[x] for x in ask("要盯哪些（如 1235）", "1235") if x in CATS]
    notify = {
        "email": [e.strip() for e in ask("提醒邮箱（多个用逗号，可空）").split(",") if e.strip()],
        "serverchan": ask("Server酱 SendKey（可空）"),
        "pushplus": ask("PushPlus token（可空）"),
        "wecom": ask("企业微信群机器人 key（可空）"),
    }
    notify = {k: v for k, v in notify.items() if v}
    if not notify:
        sys.exit("至少要填一个提醒渠道")
    data["customers"].append({
        "id": cid, "note": note, "operators": operators, "routes": routes, "dates": sorted(dates), "adults": adults,
        "categories": cats, "accessible": ask("Havila 无障碍舱也提醒吗（y/n）", "n").lower() == "y",
        "notify": notify, "expires": ask("服务截止日期", max(dates)),
        "max_alerts": int(ask("最多提醒几次（0=不限）", "0")), "paused": False,
    })
    save(data)
    print(f"建议上传后在 GitHub Actions 里手动运行一次 test-notify {cid}，确认客户能收到。")


def set_paused(cid, paused):
    data = load()
    for c in data["customers"]:
        if c["id"] == cid:
            c["paused"] = paused
            save(data)
            return
    sys.exit(f"找不到 {cid}")


def remove(cid):
    data = load()
    before = len(data["customers"])
    data["customers"] = [c for c in data["customers"] if c["id"] != cid]
    if len(data["customers"]) == before:
        sys.exit(f"找不到 {cid}")
    save(data)


def push():
    raw = json.dumps(load(), ensure_ascii=False)
    subprocess.run(["gh", "secret", "set", "CUSTOMERS_JSON", "--body", raw], check=True, cwd=HERE)
    print("已更新 GitHub Secret CUSTOMERS_JSON，下一轮监控生效。")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    arg = sys.argv[2] if len(sys.argv) > 2 else None
    if cmd == "add":
        add()
    elif cmd == "list":
        subprocess.run([sys.executable, str(HERE / "monitor.py"), "list"], check=False)
    elif cmd in ("pause", "resume") and arg:
        set_paused(arg, cmd == "pause")
    elif cmd == "remove" and arg:
        remove(arg)
    elif cmd == "push":
        push()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
