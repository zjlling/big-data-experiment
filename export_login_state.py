#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
扫码登录并导出 Playwright storage_state 登录态文件（供唯品会 / 淘宝使用）
==========================================================================
原理：启动一个**独立专用 profile** 的有头 Edge 浏览器（不影响你日常使用的浏览器），
你在窗口里用手机扫码登录，脚本每 2 秒自动检测登录 Cookie 是否出现，检测到后再稳定等待 5 秒，
自动调用 context.storage_state() 保存为标准 JSON，无需手动按 F12 复制 Cookie。

用法：
  # 唯品会（必须登录，产出 vip_login_state.json 供 vip_crawler.py --state 使用）
  python export_login_state.py --platform vip --out vip_login_state.json

  # 淘宝（可选；淘宝默认更推荐 README 中的 --attach-cdp 方式，本方式供独立浏览器模式 --state 使用）
  python export_login_state.py --platform taobao --out taobao_login_state.json

安全提示：
- 生成的 *_login_state.json 等同于你的账号登录凭证（含 Session Cookie）：
  ① 只在本机保存使用，不要发给他人，不要传到公开群或 GitHub（.gitignore 已默认屏蔽 *_state.json / state*.json）。
  ② 不要在你自己日常 Edge 正在运行时指定同一个 user_data_dir；本脚本默认使用仓库目录下独立的 .browser_profile 目录。
"""
import argparse
import json
import os
import sys
import time

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

CONFIG = {
    "vip": {
        "url": "https://www.vip.com/",
        "cookie_names": ("PASSPORT_ACCESS_TOKEN",),
        "domain_kw": "vip.com",
        "default_out": "vip_login_state.json",
        "tip": "请在打开的唯品会页面右上角点击「登录」，用手机唯品会 App 扫码或账号密码/短信登录。",
    },
    "taobao": {
        "url": "https://www.taobao.com/",
        "cookie_names": ("unb", "cookie2"),
        "domain_kw": "taobao.com",
        "default_out": "taobao_login_state.json",
        "tip": "请在打开的淘宝页面点击「亲，请登录」，用手机淘宝 App 扫码登录（淘宝网页端仅扫码可登）。",
    },
    "xianyu": {
        "url": "https://www.goofish.com/",
        "cookie_names_any": ("unb", "cookie2"),
        "cookie_names": ("cookie2",),  # 日志提示用
        "domain_kw": ("goofish.com", "taobao.com"),
        "default_out": "xianyu_login_state.json",
        "tip": "请在打开的闲鱼页面点击「登录」，用手机淘宝 App 扫码登录闲鱼（阿里统一登录）。",
    },
}


def has_required_cookies(cookies, cfg):
    now = time.time()
    dkw = cfg["domain_kw"]
    d_list = (dkw,) if isinstance(dkw, str) else tuple(dkw)
    names_any = cfg.get("cookie_names_any")
    if names_any:
        for c in cookies:
            dom = c.get("domain") or ""
            if (c.get("name") in names_any and any(k in dom for k in d_list)
                    and c.get("value") and (c.get("expires", -1) in (-1, None) or c.get("expires", -1) > now)):
                return True
        return False
    for name in cfg["cookie_names"]:
        ok = False
        for c in cookies:
            if c.get("name") != name:
                continue
            if not any(k in (c.get("domain") or "") for k in d_list):
                continue
            if not c.get("value"):
                continue
            exp = c.get("expires", -1)
            if exp in (-1, None) or exp > now:
                ok = True
                break
        if not ok:
            return False
    return True


def main():
    ap = argparse.ArgumentParser(description="扫码登录并导出 storage_state 登录态 JSON")
    ap.add_argument("--platform", required=True, choices=["vip", "taobao", "xianyu"], help="要登录的平台")
    ap.add_argument("--out", default="", help="输出 storage_state JSON 路径（默认按平台命名）")
    ap.add_argument("--profile-dir", default="", help="独立浏览器 profile 目录（默认 .browser_profile/<platform>_login）")
    ap.add_argument("--timeout", type=int, default=600, help="最长等待登录秒数（默认 600 秒 = 10 分钟）")
    args = ap.parse_args()

    cfg = CONFIG[args.platform]
    out_path = os.path.abspath(args.out or cfg["default_out"])
    profile_dir = os.path.abspath(args.profile_dir or os.path.join(".browser_profile", f"{args.platform}_login"))
    os.makedirs(profile_dir, exist_ok=True)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)

    from playwright.sync_api import sync_playwright

    print("=" * 68, flush=True)
    print(f"[登录导出] 平台：{args.platform}，目标文件：{out_path}", flush=True)
    print(cfg["tip"], flush=True)
    print("注意：请只关闭脚本提示成功之后的窗口；等待期间不要手动关掉浏览器。", flush=True)
    print("=" * 68, flush=True)

    with sync_playwright() as pw:
        kw = dict(
            user_data_dir=profile_dir,
            headless=False,
            args=["--disable-blink-features=AutomationControlled", "--no-first-run", "--start-maximized"],
            locale="zh-CN",
            ignore_https_errors=True,
            viewport={"width": 1366, "height": 880},
        )
        for exe in EDGE_CANDIDATES:
            if os.path.exists(exe):
                kw["executable_path"] = exe
                break
        ctx = pw.chromium.launch_persistent_context(**kw)
        try:
            try:
                ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
            except Exception:
                pass
            pages = [p for p in ctx.pages if not p.is_closed()]
            page = pages[0] if pages else ctx.new_page()
            try:
                page.goto(cfg["url"], wait_until="domcontentloaded", timeout=45000)
            except Exception as e:
                print(f"[提示] 首页首次导航未完全完成（{type(e).__name__}），你可以在浏览器地址栏手动打开登录页继续扫码。", flush=True)

            t0 = time.time()
            last_msg = 0
            while time.time() - t0 < args.timeout:
                try:
                    cookies = ctx.cookies()
                except Exception as e:
                    print(f"[失败] 浏览器连接断开或窗口被关闭（{type(e).__name__}），本次未保存登录态，请重新运行本脚本。", flush=True)
                    return 1
                if has_required_cookies(cookies, cfg):
                    print("[检测] 已发现登录 Cookie，等待 5 秒让会话 Cookie 完整落盘 ...", flush=True)
                    time.sleep(5)
                    try:
                        cookies2 = ctx.cookies()
                        if not has_required_cookies(cookies2, cfg):
                            print("[警告] 5 秒后登录 Cookie 消失（可能登录被取消），继续等待你重新登录 ...", flush=True)
                            continue
                        ctx.storage_state(path=out_path)
                    except Exception as e:
                        print(f"[失败] 写入 storage_state 失败：{type(e).__name__} {e}", flush=True)
                        return 1
                    # 回读校验
                    try:
                        st = json.load(open(out_path, encoding="utf-8"))
                        saved_cookies = st.get("cookies", [])
                        if not has_required_cookies(saved_cookies, cfg):
                            print("[失败] 回读保存的文件缺少必需 Cookie，请重试。", flush=True)
                            return 1
                    except Exception as e:
                        print(f"[失败] 回读校验失败：{e}", flush=True)
                        return 1
                    size_kb = round(os.path.getsize(out_path) / 1024.0, 1)
                    print(f"[成功] 登录态已保存并校验通过：{out_path}（{size_kb} KB）", flush=True)
                    if args.platform == "vip":
                        print("下一步（唯品会按类别 2 万商品）：", flush=True)
                        print(f"  python vip_crawler.py --state {os.path.basename(out_path)} --unit product --target-products 20000 --category-profile <down_jacket|digital|home|beauty> --out vip_category_20000.csv", flush=True)
                    elif args.platform == "xianyu":
                        print("下一步（闲鱼按类别 2 万商品）：", flush=True)
                        print(f"  python xianyu_crawler.py --state {os.path.basename(out_path)} --unit product --target-products 20000 --category-profile <down_jacket|digital|home|beauty> --out xianyu_category_20000.csv", flush=True)
                    else:
                        print("提示：淘宝爬虫默认强制使用 --attach-cdp 连接已登录浏览器（独立 --state 模式已被安全禁用）。", flush=True)
                        print("请按 README 用带 --remote-debugging-port=9222 的 Edge 扫码登录后直接 --attach-cdp 采集，无需本 JSON。", flush=True)
                    print("再次提醒：该 JSON 包含登录凭证，切勿上传 GitHub 或转发他人。", flush=True)
                    return 0
                if time.time() - last_msg >= 15:
                    last_msg = time.time()
                    left = int(args.timeout - (time.time() - t0))
                    print(f"  [等待扫码登录中] 还需登录态 Cookie {cfg['cookie_names']}，剩余最长等待 {left} 秒 ...", flush=True)
                time.sleep(2)

            print(f"[超时] {args.timeout} 秒内未检测到完整登录 Cookie，未写出文件。若已扫码请在手机上确认登录后重试。", flush=True)
            return 3
        finally:
            try:
                ctx.close()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
