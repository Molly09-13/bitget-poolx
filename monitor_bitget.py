#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import asyncio
import json
import os
import random
import re
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from dotenv import load_dotenv
import requests
from playwright.async_api import async_playwright, TimeoutError as PWTimeout

load_dotenv()  # 加载 .env

LIST_URL = "https://www.bitget.com/zh-CN/events/poolx"
DETAIL_PATH_RE = re.compile(r"/events/poolx/(\d+)(?:\?[^#]*?productSubId=(\d+))?", re.I)

# 尽量从详情页文本中稳健提取
RE_STAKE_TOKEN = re.compile(
    r"(?:质押[币幣]?种|质押币种|Staking\s*Token|Stake\s*Token|Staked\s*Token)[:：]\s*([A-Z0-9 ,./\-+|]+)",
    re.I,
)
RE_START_TIME = re.compile(r"(?:开始时间|开始|Start\s*Time|Start)[:：]\s*([^\n]+)", re.I)
RE_END_TIME = re.compile(r"(?:结束时间|结束|End\s*Time|End)[:：]\s*([^\n]+)", re.I)

def getenv_str(name: str, default: Optional[str] = None) -> Optional[str]:
    v = os.getenv(name)
    return v if v is not None and v.strip() != "" else default

def getenv_bool(name: str, default: bool = True) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in ("1","true","yes","y","on")

@dataclass
class Config:
    bot_token: str
    chat_id: str
    interval_sec: int = 60
    ua: str = "Mozilla/5.0 (X11; Mac OS X) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0 Safari/537.36"
    locale: str = "zh-CN"
    timezone: str = getenv_str("TZ", "Asia/Shanghai") or "Asia/Shanghai"
    proxy: Optional[str] = None
    headless: bool = True
    store_path: Path = Path("poolx_seen.json")
    warmup_on_start: bool = True
    startup_ping: bool = True

    @staticmethod
    def from_env() -> "Config":
        token = getenv_str("TELEGRAM_BOT_TOKEN")
        chat_id = getenv_str("TELEGRAM_CHAT_ID")
        if not token or not chat_id:
            print("ERROR: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID 未配置（.env 或环境变量）", file=sys.stderr)
            sys.exit(1)
        interval = int(getenv_str("CHECK_INTERVAL", "60"))
        proxy = getenv_str("PROXY", None)
        warmup = getenv_bool("WARMUP_ON_START", True)
        startup_ping = getenv_bool("STARTUP_PING", True)
        headless = getenv_bool("HEADLESS", True)
        return Config(
            bot_token=token,
            chat_id=chat_id,
            interval_sec=interval,
            proxy=proxy,
            warmup_on_start=warmup,
            startup_ping=startup_ping,
            headless=headless,
        )

class SeenStore:
    def __init__(self, path: Path):
        self.path = path
        self._data: Dict[str, float] = {}
        self._load()
    def _load(self):
        if self.path.exists():
            try:
                self._data = json.loads(self.path.read_text("utf-8"))
            except Exception:
                self._data = {}
        else:
            self._data = {}
    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(self.path)
    def seen(self, key: str) -> bool:
        return key in self._data
    def mark(self, key: str):
        self._data[key] = time.time()
        self.save()

def tg_escape_html(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def send_telegram(bot_token: str, chat_id: str, text: str) -> bool:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    try:
        r = requests.post(url, json=payload, timeout=20)
        if r.status_code == 429:
            retry = int(r.headers.get("Retry-After", "3"))
            time.sleep(retry)
            r = requests.post(url, json=payload, timeout=20)
        r.raise_for_status()
        return True
    except Exception as e:
        print(f"[TG] send error: {e}")
        return False

async def extract_links_from_list(page) -> List[str]:
    # 打开列表页并尝试点击同意按钮
    try:
        await page.goto(LIST_URL, wait_until="domcontentloaded", timeout=60000)
    except PWTimeout:
        await page.goto(LIST_URL, wait_until="commit")
    for label in ["接受", "同意", "我知道了", "接受全部", "Accept", "Agree", "Got it", "OK"]:
        try:
            await page.get_by_role("button", name=re.compile(label, re.I)).click(timeout=1500)
        except Exception:
            pass
    hrefs = await page.eval_on_selector_all(
        'a[href*="/events/poolx/"]',
        "els => els.map(e => e.href)"
    )
    uniq = []
    seen = set()
    for h in hrefs:
        m = DETAIL_PATH_RE.search(h)
        if not m:
            continue
        pool_id = m.group(1)
        sub_id = m.group(2) or ""
        key = f"{sub_id or pool_id}"
        if key in seen:
            continue
        seen.add(key)
        if h.startswith("/"):
            h = "https://www.bitget.com" + h
        uniq.append(h)
    return uniq

async def extract_text_candidates(page) -> str:
    try:
        return await page.evaluate("() => document.body ? document.body.innerText : ''")
    except Exception:
        return ""

async def get_meta_title(page) -> str:
    try:
        meta = await page.evaluate(
            "() => {const el = document.querySelector('meta[property=\"og:title\"]'); return el ? el.content : ''}"
        )
        if meta and meta.strip():
            return meta.strip()
    except Exception:
        pass
    try:
        for sel in ["h1", "h2", "header h1", "[data-title]"]:
            el = page.locator(sel)
            if await el.count():
                t = (await el.first.inner_text()).strip()
                if t:
                    return t
    except Exception:
        pass
    try:
        t = await page.title()
        return t.strip()
    except Exception:
        return ""

async def find_by_label_near(page, label_texts: List[str]) -> Optional[str]:
    # 寻找包含“标签”字样的元素，读取其后面兄弟节点文本
    for lb in label_texts:
        try:
            loc = page.locator(f"xpath=//*[contains(normalize-space(.), '{lb}')]")
            if await loc.count():
                el = loc.first
                try:
                    v = await el.evaluate(
                        """(n) => (n.nextElementSibling && n.nextElementSibling.innerText) ||
                                (n.parentElement && n.parentElement.querySelector(':scope > *:not(:empty):not(:has(*)) + *') && n.parentElement.querySelector(':scope > *:not(:empty):not(:has(*)) + *').innerText) || ''"""
                    )
                    if v and v.strip():
                        return v.strip()
                except Exception:
                    pass
        except Exception:
            continue
    return None

async def extract_details_from_page(page) -> Dict[str, str]:
    title = (await get_meta_title(page)) or ""
    all_text = await extract_text_candidates(page)
    def rx_first(rx: re.Pattern) -> str:
        m = rx.search(all_text)
        return m.group(1).strip() if m else ""
    stake = rx_first(RE_STAKE_TOKEN)
    start_t = rx_first(RE_START_TIME)
    end_t = rx_first(RE_END_TIME)
    if not stake:
        s = await find_by_label_near(page, ["质押币种", "质押", "Staking Token", "Stake Token"])
        if s: stake = s
    if not start_t:
        s = await find_by_label_near(page, ["开始时间", "开始", "Start Time", "Start"])
        if s: start_t = s
    if not end_t:
        s = await find_by_label_near(page, ["结束时间", "结束", "End Time", "End"])
        if s: end_t = s
    return {"title": title, "stake_token": stake, "start_time": start_t, "end_time": end_t}

def build_message(d: Dict[str, str], link: str) -> str:
    title = tg_escape_html(d.get("title") or "新池子")
    stake = tg_escape_html(d.get("stake_token") or "-")
    start_t = tg_escape_html(d.get("start_time") or "-")
    end_t = tg_escape_html(d.get("end_time") or "-")
    link_html = f'<a href="{tg_escape_html(link)}">点击查看</a>'
    lines = [
        "🆕 <b>Bitget PoolX 新池子</b>",
        f"📌 标题：{title}",
        f"🪙 质押币种：{stake}",
        f"⏰ 开始：{start_t}",
        f"🏁 结束：{end_t}",
        f"🔗 {link_html}",
    ]
    return "\n".join(lines)

def unique_key_from_link(link: str) -> str:
    m = DETAIL_PATH_RE.search(link)
    if not m:
        return link
    pool_id = m.group(1)
    sub_id = m.group(2) or ""
    return sub_id or pool_id

async def monitor_loop(cfg: Config):
    seen = SeenStore(cfg.store_path)
    stop = False
    def _sig_handler(*_):
        nonlocal stop
        stop = True
        print("Shutting down...")
    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    pw = await async_playwright().start()
    launch_args = {"headless": cfg.headless, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
    if cfg.proxy:
        launch_args["proxy"] = {"server": cfg.proxy}
    browser = await pw.chromium.launch(**launch_args)
    context = await browser.new_context(user_agent=cfg.ua, locale=cfg.locale, timezone_id=cfg.timezone)
    page = await context.new_page()

    if cfg.startup_ping:
        send_telegram(cfg.bot_token, cfg.chat_id, "✅ Bitget PoolX 监控已启动")

    print(f"Started monitor. Interval={cfg.interval_sec}s Locale={cfg.locale} TZ={cfg.timezone}")
    first_iter = True

    try:
        while not stop:
            try:
                links = await extract_links_from_list(page)
                if links:
                    print(f"[{time.strftime('%H:%M:%S')}] Found {len(links)} pool links on list page")

                if first_iter and cfg.warmup_on_start:
                    # 首次预热：把当前池子全部标记为已见，避免第一次推送历史池子
                    for link in links:
                        key = unique_key_from_link(link)
                        if not seen.seen(key):
                            seen.mark(key)
                    first_iter = False
                    print("Warmup done. Current pools marked as seen.")
                else:
                    first_iter = False
                    new_links: List[str] = []
                    for link in links:
                        key = unique_key_from_link(link)
                        if not seen.seen(key):
                            new_links.append(link)

                    for link in new_links:
                        key = unique_key_from_link(link)
                        print(f"New pool detected: {key} -> {link}")
                        try:
                            await page.goto(link, wait_until="domcontentloaded", timeout=60000)
                        except PWTimeout:
                            await page.goto(link, wait_until="commit")
                        details = await extract_details_from_page(page)
                        msg = build_message(details, link)
                        ok = send_telegram(cfg.bot_token, cfg.chat_id, msg)
                        if ok:
                            seen.mark(key)
                            await asyncio.sleep(1.2)
                        else:
                            print("[WARN] Telegram send failed; will retry next loop (not marking seen).")

                sleep_for = cfg.interval_sec + random.randint(-5, 5)
                await asyncio.sleep(max(5, sleep_for))
            except Exception as e:
                print(f"[Loop] error: {e}")
                await asyncio.sleep(10)
    finally:
        await context.close()
        await browser.close()
        await pw.stop()

def main():
    cfg = Config.from_env()
    try:
        asyncio.run(monitor_loop(cfg))
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
